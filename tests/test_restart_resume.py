"""重启后点「继续」必须真的驱动员工。

回归三件事：
1. 调度线程只在入队时启动——重启后队列里还有活，但没人取；「继续」和启动都要把它拉起来。
2. 已经出队、跑一半被中断的链路要重新排队（靠成员上的链路上下文），而不是标「卡住了」等重新派活。
3. 被额度/并发挡住的链路要放回队列，不能丢。
"""

import io
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import unittest

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
TMP_ROOT = ROOT / "data"
sys.path.insert(0, str(APP))
import runs  # noqa: E402
import runtime  # noqa: E402
import server  # noqa: E402
import store  # noqa: E402


def new_db(tag="restart"):
    d = TMP_ROOT / f"tests-tmp-{tag}-{uuid.uuid4().hex[:8]}"
    d.mkdir(parents=True, exist_ok=True)
    path = d / "groups.json"
    store.save(path, store.default_doc())
    return d, path


def member_of(doc, gid, role):
    group = store.find_group(doc, gid)
    return next(m for m in group["members"] if m["role"] == role)


class StubHandler(server.Handler):
    """只测 api_queue 的逻辑，不起 socket。"""

    def __init__(self, path, body):
        self._path = path
        self._body = body
        self.status = None
        self.payload = None

    def _data(self):
        return Path(self._path)

    def _read_json(self):
        return self._body

    def _json(self, status, obj):
        self.status = status
        self.payload = obj


class RestartResume(unittest.TestCase):
    def setUp(self):
        self.dir, self.path = new_db()
        self.ws = self.dir / "ws"
        self.ws.mkdir()
        self.group = store.create_group(self.path, "项目", str(self.ws), root=str(self.dir))
        self.gid = self.group["id"]
        self._real_run = runtime._run_process
        self._real_quota = runtime._consume_quota
        self._real_scheduler = runtime.ensure_scheduler
        runtime._scheduler_started = False
        # 这个类测的是调度与恢复，不是额度；别的用例已经把本分钟额度吃掉了，别被它挡住
        self._real_limit = runtime._quota_limit
        runtime.set_quota_limit(10_000)

    def tearDown(self):
        runtime._run_process = self._real_run
        runtime._consume_quota = self._real_quota
        runtime.ensure_scheduler = self._real_scheduler
        runtime._scheduler_started = False
        runtime._stopping = False
        runtime.set_quota_limit(self._real_limit)
        with runtime._lock:
            runtime._running.clear()
        shutil.rmtree(self.dir, ignore_errors=True)

    def fake(self, text: str, seen: list | None = None):
        calls = {"n": 0}

        def fake_run(group, role, prompt, session_id, timeout=None, model=None,
                     effort="off", run_id=None, data_path=None, beat=None):
            calls["n"] += 1
            if seen is not None and data_path:
                seen.append(member_of(store.load(data_path), group["id"], role).get("chain"))
            return {
                "text": text,
                "sessionId": f"sess-{role}-{calls['n']}",
                "requests": 1,
                "log": "",
                "usage": None,
            }

        runtime._run_process = fake_run

    def assign(self, to: str, text: str):
        return store.append_message(self.path, self.gid, "cto", to, text, tag="ASSIGN")

    def wait_queue_empty(self, timeout: float = 20.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not store.load(self.path).get("queue"):
                return True
            time.sleep(0.2)
        return False

    def wait_tag(self, tag: str, timeout: float = 20.0) -> bool:
        """等某个标签的发言落库（出队 ≠ 跑完，别只看队列空了就断言）。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            group = store.find_group(store.load(self.path), self.gid)
            if any(m.get("tag") == tag for m in group["messages"]):
                return True
            time.sleep(0.2)
        return False

    # ── 1. 点「继续」要真的有人取队列 ────────────────────────────────────
    def test_resume_after_restart_drives_queue(self):
        assign = self.assign("backend", "改接口")
        store.enqueue(
            self.path, self.gid, "backend", "chain",
            {"text": "改接口", "source": assign["id"], "taskId": None}, 1,
        )
        # 模拟「服务重启」：上一进程的调度线程没了，只剩数据文件
        runtime._scheduler_started = False
        recovered = server.recover_after_restart(self.path)
        self.assertEqual(recovered["queued"], 1)
        self.assertTrue(store.load(self.path)["settings"]["schedulerPaused"])

        self.fake("RESULT: 改完了，pytest 3 passed")
        runtime.ensure_scheduler(self.path)  # server.main 启动时做的事

        # 还暂停着：什么都不该发生
        time.sleep(2.5)
        self.assertEqual(len(store.load(self.path)["queue"]), 1)

        # 点「继续」
        store.set_paused(self.path, False)
        self.assertTrue(self.wait_queue_empty(), "点继续后队列没有被取走")
        self.assertTrue(self.wait_tag("RESULT"), "点继续后员工没有产出")
        doc = store.load(self.path)
        self.assertEqual(member_of(doc, self.gid, "backend")["state"], "idle")
        self.assertTrue(any(m.get("tag") == "RESULT" for m in store.find_group(doc, self.gid)["messages"]))

    def test_resume_api_starts_scheduler(self):
        calls: list[str] = []
        runtime.ensure_scheduler = lambda path: (calls.append(str(path)), True)[1]
        store.set_paused(self.path, True)
        handler = StubHandler(self.path, {"action": "resume"})
        server.Handler.api_queue(handler)
        self.assertEqual(handler.status, 200)
        self.assertFalse(handler.payload["settings"]["schedulerPaused"])
        self.assertEqual(calls, [str(self.path)])

    # ── 2. 跑一半被中断的链路要重新排队 ──────────────────────────────────
    def test_interrupted_chain_is_requeued(self):
        assign = self.assign("backend", "改接口")
        store.set_member_state(self.path, self.gid, "backend", "working", f"{assign['id']} 第 2 步",
                               step=2, max_steps=runtime.MAX_STEPS)
        store.set_member_chain(self.path, self.gid, "backend", {
            "kind": "chain", "text": "改接口", "source": assign["id"],
            "taskId": None, "step": 2, "maxSteps": runtime.MAX_STEPS,
        })
        result = server.recover_after_restart(self.path)
        self.assertEqual(result["requeued"], 1)
        self.assertEqual(result["lost"], [])
        doc = store.load(self.path)
        items = [item for item in doc["queue"] if item["role"] == "backend"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["payload"]["source"], assign["id"])
        self.assertEqual(items[0]["payload"]["text"], "改接口")
        member = member_of(doc, self.gid, "backend")
        self.assertEqual(member["state"], "queued")
        self.assertNotIn("chain", member)
        self.assertTrue(doc["settings"]["schedulerPaused"])

        # 重新排队后点「继续」：链路真的跑起来
        seen: list = []
        self.fake("RESULT: 改完了", seen)
        runtime.ensure_scheduler(self.path)
        store.set_paused(self.path, False)
        self.assertTrue(self.wait_queue_empty(), "重新排队后点继续没有跑起来")
        self.assertTrue(self.wait_tag("RESULT"), "重新排队后员工没有产出")
        self.assertTrue(seen and seen[0] and seen[0]["source"] == assign["id"])

    def test_recovery_does_not_duplicate_queued_chain(self):
        assign = self.assign("backend", "改接口")
        store.enqueue(
            self.path, self.gid, "backend", "chain",
            {"text": "改接口", "source": assign["id"], "taskId": None}, 1,
        )
        store.set_member_state(self.path, self.gid, "backend", "queued", f"{assign['id']} 排队中")
        store.set_member_chain(self.path, self.gid, "backend", {
            "kind": "chain", "text": "改接口", "source": assign["id"], "taskId": None,
        })
        result = server.recover_after_restart(self.path)
        self.assertEqual(result["requeued"], 0)
        self.assertEqual(len(store.load(self.path)["queue"]), 1)

    def test_interrupted_member_without_context_needs_redispatch(self):
        store.set_member_state(self.path, self.gid, "backend", "working", "手动状态")
        result = server.recover_after_restart(self.path)
        self.assertEqual(result["requeued"], 0)
        self.assertEqual(result["lost"], [f"{self.gid}:backend"])
        member = member_of(store.load(self.path), self.gid, "backend")
        self.assertEqual(member["state"], "blocked")

    def test_queued_member_without_context_stays_queued(self):
        assign = self.assign("backend", "改接口")
        store.enqueue(
            self.path, self.gid, "backend", "chain",
            {"text": "改接口", "source": assign["id"], "taskId": None}, 1,
        )
        store.set_member_state(self.path, self.gid, "backend", "queued", "排队中")
        result = server.recover_after_restart(self.path)
        self.assertEqual(result["lost"], [], "队列里还有它的活，不该标成需要重新派活")
        self.assertEqual(len(store.load(self.path)["queue"]), 1)
        self.assertEqual(member_of(store.load(self.path), self.gid, "backend")["state"], "queued")

    def test_stale_running_runs_are_marked_interrupted(self):
        run = runs.start_run(self.path, self.gid, "backend", "JAI-WORK")
        server.recover_after_restart(self.path)
        doc = store.load(self.path)
        self.assertEqual(runs.find_run(doc, run["id"])["status"], "interrupted")

    # ── 3. 链路上下文：跑的时候有，结束就清 ───────────────────────────────
    def test_chain_context_lifecycle(self):
        assign = self.assign("backend", "改接口")
        seen: list = []
        self.fake("RESULT: 改完了", seen)
        runtime._chain_run(self.path, self.gid, "backend", "改接口", assign["id"],
                           f"{self.gid}:backend")
        self.assertTrue(seen and seen[0])
        self.assertEqual(seen[0]["source"], assign["id"])
        self.assertEqual(seen[0]["step"], 1)
        self.assertNotIn("chain", member_of(store.load(self.path), self.gid, "backend"))

    # ── 4. 被额度挡住：放回队列，不丢 ────────────────────────────────────
    def test_busy_chain_is_requeued(self):
        assign = self.assign("backend", "改接口")
        store.enqueue(
            self.path, self.gid, "backend", "chain",
            {"text": "改接口", "source": assign["id"], "taskId": None}, 1,
        )
        item = store.dequeue_next(self.path)
        self.assertIsNotNone(item)

        def busy(*args, **kwargs):
            raise runtime.RuntimeErrorBusy("本分钟额度已用完（27/27）")

        runtime._consume_quota = busy
        runtime._chain_run(self.path, self.gid, "backend", "改接口", assign["id"],
                           f"{self.gid}:backend", attempts=int(item["attempts"]))
        doc = store.load(self.path)
        self.assertEqual(len(doc["queue"]), 1, "被额度挡住的任务丢了")
        self.assertEqual(doc["queue"][0]["payload"]["source"], assign["id"])
        self.assertGreater(float(doc["queue"][0]["notBefore"]), time.time())
        self.assertEqual(member_of(doc, self.gid, "backend")["state"], "queued")
        self.assertNotIn("chain", member_of(doc, self.gid, "backend"))

    def test_busy_role_item_is_requeued(self):
        assign = self.assign("backend", "改接口")
        store.enqueue(
            self.path, self.gid, "backend", "role",
            {"instruction": "改接口", "taskId": assign["id"]}, 2,
        )
        item = store.dequeue_next(self.path)

        def busy(*args, **kwargs):
            raise runtime.RuntimeErrorBusy("本分钟额度已用完（27/27）")

        runtime._consume_quota = busy
        runtime._run_queue_item(str(self.path), item, f"{self.gid}:backend")
        doc = store.load(self.path)
        self.assertEqual(len(doc["queue"]), 1, "被额度挡住的 role 任务丢了")
        self.assertEqual(doc["queue"][0]["payload"]["instruction"], "改接口")


    # ── 5. Ctrl+C：角色进程脱离控制台，停服务时一并收掉 ───────────────────
    def test_shutdown_stops_live_runs_and_blocks_new_ones(self):
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        runtime._live["r-test"] = child
        try:
            stopped = runtime.shutdown()
            self.assertEqual(stopped, 1)
            self.assertIsNotNone(child.wait(timeout=15), "在跑的角色进程没有被停掉")
            # 停了之后不再起新活
            with self.assertRaises(RuntimeError):
                runtime._run_process(
                    store.find_group(store.load(self.path), self.gid), "backend",
                    "prompt", None,
                )
        finally:
            runtime._live.pop("r-test", None)
            if child.poll() is None:
                child.kill()

    def test_role_process_is_detached_from_console(self):
        captured: dict = {}

        class FakeProcess:
            pid = 4242
            returncode = 1

            def __init__(self):
                self.stdin = io.StringIO()

            def poll(self):
                return 0

        real_popen = subprocess.Popen

        def fake_popen(args, **kwargs):
            captured.update(kwargs)
            return FakeProcess()

        subprocess.Popen = fake_popen
        try:
            with self.assertRaises(RuntimeError):
                runtime._run_process(
                    store.find_group(store.load(self.path), self.gid), "backend",
                    "prompt", None,
                )
        finally:
            subprocess.Popen = real_popen
        expected = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        self.assertEqual(captured.get("creationflags"), expected)


if __name__ == "__main__":
    unittest.main()
