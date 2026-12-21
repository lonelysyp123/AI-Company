"""M5.5 回归：运行追踪、心跳、自适应阈值、卡死分类与暂停。"""

import json
import shutil
import sys
import threading
import time
import urllib.error
import urllib.request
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
import tasks  # noqa: E402


def new_db(tag="m5e"):
    d = TMP_ROOT / f"tests-tmp-{tag}-{uuid.uuid4().hex[:8]}"
    d.mkdir(parents=True, exist_ok=True)
    path = d / "groups.json"
    store.save(path, store.default_doc())
    return d, path


def synthetic(silent_s=0, seen_s=0, phase="thinking", status="running", tools=None):
    now = time.time()
    return {
        "id": "r-1", "status": status, "phase": phase,
        "startedTs": now - 600, "lastEventTs": now - silent_s,
        "lastSeenTs": now - seen_s, "step": 1,
        "recentTools": tools or [],
    }


class RunTracking(unittest.TestCase):
    def setUp(self):
        self.dir, self.path = new_db()
        self.group = store.create_group(self.path, "项目", str(self.dir / "ws"), root=str(self.dir))
        self.gid = self.group["id"]

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_start_heartbeat_finish(self):
        run = runs.start_run(self.path, self.gid, "backend", "JAI-WORK", None)
        self.assertEqual(run["id"], "r-1")
        self.assertEqual(run["status"], "running")
        runs.heartbeat(self.path, run["id"], "thinking", 2, "pytest -q", "tool_call")
        doc = store.load(self.path)
        row = runs.find_run(doc, run["id"])
        self.assertEqual(row["phase"], "thinking")
        self.assertEqual(row["step"], 2)
        self.assertEqual(row["toolCount"], 1)
        self.assertTrue(row["lastTool"].startswith("pytest"))

        runs.finish_run(self.path, run["id"], "completed", requests=3)
        row = runs.find_run(store.load(self.path), run["id"])
        self.assertEqual(row["status"], "completed")
        self.assertEqual(row["requests"], 3)

    def test_thresholds_use_percentile_and_defaults(self):
        default = runs.thresholds(None)
        self.assertEqual(default["softMs"], runs.SOFT_MIN_MS)
        custom = runs.thresholds({"step": [1000] * 20, "firstToken": [2000] * 20})
        self.assertGreaterEqual(custom["softMs"], runs.SOFT_MIN_MS)
        self.assertEqual(custom["hardMs"], int(custom["softMs"] * runs.HARD_FACTOR))

    def test_classify_states(self):
        self.assertEqual(runs.classify(synthetic(silent_s=10), None)["state"], "healthy")
        self.assertEqual(runs.classify(synthetic(silent_s=100), None)["state"], "slow")
        self.assertEqual(runs.classify(synthetic(silent_s=200), None)["state"], "suspect")
        self.assertEqual(runs.classify(synthetic(silent_s=400), None)["state"], "hung")
        self.assertEqual(runs.classify(synthetic(seen_s=150), None)["state"], "hung")
        self.assertEqual(runs.classify(synthetic(status="completed"), None)["state"], "completed")

    def test_tool_phase_gets_longer_threshold(self):
        # 工具阶段 400 秒无事件：默认阈值下会 hung，工具阶段应还只是 healthy/slow
        state = runs.classify(synthetic(silent_s=400, phase="tool"), None)["state"]
        self.assertEqual(state, "healthy")
        self.assertEqual(runs.classify(synthetic(silent_s=1000, phase="tool"), None)["state"], "suspect")

    def test_loop_detection(self):
        now_ms = int(time.time() * 1000)
        tools = [{"hash": "same", "at": now_ms - 1000, "text": "pytest -q"} for _ in range(6)]
        state = runs.classify(synthetic(tools=tools), None)["state"]
        self.assertEqual(state, "looping")

    def test_tick_and_watchdog_pause_task(self):
        task = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "跑测试",
            "owner": "backend", "files": ["src/a.ts"],
        })["task"]
        tasks.update_task(self.path, task["id"], {"status": "running"})
        run = runs.start_run(self.path, self.gid, "backend", "JAI-WORK", task["id"])
        old = time.time() - 400

        def age(doc):
            row = runs.find_run(doc, run["id"])
            row["lastEventTs"] = old
            row["lastSeenTs"] = old

        store.mutate(self.path, age)
        actions = runtime._watchdog_tick(self.path)
        self.assertEqual(len(actions), 1)
        doc = store.load(self.path)
        row = runs.find_run(doc, run["id"])
        self.assertEqual(row["status"], "interrupted")
        self.assertEqual(row["state"], "hung")
        current = tasks.find_task(doc, task["id"])
        self.assertEqual(current["status"], "paused")
        self.assertEqual(current["pause"]["code"], "RUN_HUNG")
        messages = store.find_group(doc, self.gid)["messages"]
        self.assertTrue(any(m.get("tag") == "ESCALATE" for m in messages))


class RunHttp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir, cls.path = new_db("http")
        cls.group = store.create_group(cls.path, "项目", str(cls.dir / "ws"), root=str(cls.dir))
        cls.run_row = runs.start_run(cls.path, cls.group["id"], "backend", "JAI-WORK", None)
        runs.heartbeat(cls.path, cls.run_row["id"], "thinking", 1, "pytest", "tool_call")
        cls.httpd = server.Server(("127.0.0.1", 0), cls.path, str(ROOT.parent), False)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        shutil.rmtree(cls.dir, ignore_errors=True)

    def http(self, endpoint):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{endpoint}", timeout=8) as res:
            return res.status, json.loads(res.read().decode("utf-8"))

    def test_runs_endpoints_and_state(self):
        status, data = self.http(f"/api/runs?groupId={self.group['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(len(data["runs"]), 1)
        self.assertEqual(data["runs"][0]["id"], self.run_row["id"])

        status, one = self.http(f"/api/runs/{self.run_row['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(one["run"]["phase"], "thinking")

        status, state = self.http("/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(len(state["runs"]), 1)


class RunUiContract(unittest.TestCase):
    def test_run_panel_contract(self):
        src = (APP / "app.js").read_text(encoding="utf-8")
        server_src = (APP / "server.py").read_text(encoding="utf-8")
        for text in ("latestRun", "runInfo", "最后活动", "运行"):
            self.assertIn(text, src)
        self.assertIn("/api/runs", server_src)


class StreamEvents(unittest.TestCase):
    def test_partial_lines(self):
        d, path = new_db("stream")
        try:
            out = d / "out.jsonl"
            out.write_text('{"type":"a"}\n{"type":"b"', encoding="utf-8")
            offset, buffer, events = runtime._stream_events(out, 0, "")
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["type"], "a")
            with open(out, "a", encoding="utf-8") as handle:
                handle.write('}\n')
            offset, buffer, events = runtime._stream_events(out, offset, buffer)
            self.assertEqual(events[0]["type"], "b")
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
