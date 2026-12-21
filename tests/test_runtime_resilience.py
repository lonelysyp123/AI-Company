"""编排器韧性回归：QA 结构化路由、ACCEPT 落库、ETA 自动续跑、规划任务收尾。"""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

import evidence  # noqa: E402
import projects  # noqa: E402
import runtime  # noqa: E402
import store  # noqa: E402
import tasks  # noqa: E402
import worktrees  # noqa: E402

runtime.set_quota_limit(100_000)


class Resilience(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="resilience-"))
        self.path = self.dir / "groups.json"
        self.ws = self.dir / "ws"
        self.ws.mkdir()
        (self.ws / "src").mkdir()
        (self.ws / "src" / "a.ts").write_text("export const a = 1;\n", encoding="utf-8")
        store.save(self.path, store.default_doc())
        group = store.create_group(self.path, "项目", str(self.ws), root=str(self.dir))
        self.gid = group["id"]
        self.team = projects.create_team(self.path, {
            "groupId": self.gid, "kind": "backend", "leadId": "pm",
            "members": ["backend", "qa"],
            "ownership": {"src/**": "backend"},
        })
        store.set_paused(self.path, True)
        self._real = runtime._run_process

    def tearDown(self):
        runtime._run_process = self._real
        shutil.rmtree(self.dir, ignore_errors=True)

    def fake(self, *texts):
        calls = {"n": 0}

        def fake_run(group, role, prompt, session_id, timeout=None, model=None,
                     effort="off", run_id=None, data_path=None, beat=None):
            calls["n"] += 1
            text = texts[min(calls["n"] - 1, len(texts) - 1)]
            return {
                "text": text,
                "sessionId": f"sess-{role}-{calls['n']}",
                "requests": 1,
                "log": "",
                "usage": None,
            }

        runtime._run_process = fake_run
        return calls

    def assign(self, to, text):
        return store.append_message(self.path, self.gid, "cto", to, text, tag="ASSIGN")

    # ── QA 路由不再依赖「验收」这个词 ─────────────────────────────────────
    def test_qa_protocol_detected_without_keyword(self):
        self.assertTrue(runtime._is_qa_protocol_text("接手 t-68 新包二次终验"))
        self.assertFalse(runtime._is_qa_protocol_text("补测试"))
        doc = store.load(self.path)
        prompt = runtime._prompt(
            store.find_group(doc, self.gid), "qa", "接手 t-68 新包二次终验", None, doc
        )
        self.assertIn("ACCEPT: pass", prompt)

    def test_qa_chain_continues_after_result_until_accept(self):
        task = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "改接口",
            "owner": "backend", "leadId": "pm", "teamId": self.team["id"],
            "files": ["src/a.ts"], "mergePolicy": "none",
        })["task"]
        for status in ("running", "review"):
            tasks.update_task(self.path, task["id"], {"status": status})
        tasks.review_task(self.path, task["id"], "pass", by="pm")
        evidence.add_evidence(self.path, task["id"], [{
            "type": "command", "command": "pytest -q", "exitCode": 0,
            "summary": "3 passed", "source": "machine",
        }], produced_by="backend", source="machine")
        assign = store.append_message(
            self.path, self.gid, "pm", "qa",
            f"接手 {task['id']} 新包二次终验（A6 门禁）", tag="ASSIGN", system=True,
        )
        calls = self.fake("RESULT: 先报计划，稍后复跑 A1-A6\nETA: 30m",
                          "ACCEPT: pass\n逐项复跑通过")
        runtime._chain_run(
            self.path, self.gid, "qa", f"接手 {task['id']} 新包二次终验",
            assign["id"], f"{self.gid}:qa", attempts=1, task_id=task["id"],
        )
        self.assertGreaterEqual(calls["n"], 2, "QA 不能在一个 RESULT 后就停下")
        current = tasks.find_task(store.load(self.path), task["id"])
        self.assertEqual(current["status"], "done")
        self.assertEqual(current["qa"]["decision"], "pass")

    # ── QA 自己名下的 blocked 任务也能被 ACCEPT 收尾 ───────────────────────
    def test_qa_accept_completes_blocked_owned_task(self):
        task = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "终验",
            "owner": "qa", "leadId": "pm", "teamId": self.team["id"],
            "files": ["tests/final.md"],
        })["task"]
        tasks.update_task(self.path, task["id"], {"status": "running"})
        tasks.update_task(self.path, task["id"], {"status": "blocked"})
        assign = store.append_message(
            self.path, self.gid, "pm", "qa", f"验收 {task['id']}：二次终验",
            tag="ASSIGN", system=True,
        )
        self.fake("ACCEPT: pass\nA1-A6 通过")
        runtime.run_role(self.path, self.gid, "qa", f"验收 {task['id']}：二次终验",
                         assign["id"])
        current = tasks.find_task(store.load(self.path), task["id"])
        self.assertEqual(current["status"], "done")

    # ── PM 给 QA 的验收派工把任务号带进队列 ───────────────────────────────
    def test_dispatch_to_qa_attaches_referenced_task(self):
        task = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "改接口",
            "owner": "backend", "leadId": "pm", "teamId": self.team["id"],
            "files": ["src/a.ts"],
        })["task"]
        inbound = self.assign("pm", "交给 QA 二检")
        self.fake(f"HANDOFF: @qa 接手 {task['id']} 新包二次终验")
        runtime.run_role(self.path, self.gid, "pm", "交给 QA 二检", inbound["id"])
        doc = store.load(self.path)
        qa_items = [item for item in doc["queue"] if item["role"] == "qa"]
        self.assertTrue(qa_items)
        self.assertEqual(qa_items[0]["payload"]["taskId"], task["id"])

    # ── 规划任务：用 HANDOFF/ASSIGN 派活也要收尾 ──────────────────────────
    def test_analysis_task_finishes_when_lead_dispatches(self):
        plan = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "analysis", "title": "拆任务",
            "owner": "pm", "leadId": "pm", "teamId": self.team["id"],
        })["task"]
        tasks.update_task(self.path, plan["id"], {"status": "running"})
        inbound = self.assign("pm", "拆任务并派工")
        self.fake("HANDOFF: @backend 按方案实现")
        runtime.run_role(self.path, self.gid, "pm", "拆任务并派工",
                         inbound["id"], entity_task_id=plan["id"])
        current = tasks.find_task(store.load(self.path), plan["id"])
        self.assertEqual(current["status"], "done")

    # ── ETA 真的落成队列项（可去重） ─────────────────────────────────────
    def test_eta_followup_is_scheduled_and_deduped(self):
        task = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "改接口",
            "owner": "backend", "leadId": "pm", "teamId": self.team["id"],
            "files": ["src/a.ts"],
        })["task"]
        at = runtime._schedule_followup(
            self.path, self.gid, "backend", "实现接口", "m-src", task["id"],
            [{"tag": "ETA", "text": "1m"}], resumes=0,
        )
        self.assertIsNotNone(at)
        doc = store.load(self.path)
        auto = [item for item in doc["queue"]
                if item["role"] == "backend" and (item["payload"] or {}).get("autoResume")]
        self.assertEqual(len(auto), 1)
        self.assertEqual(auto[0]["payload"]["resumes"], 1)
        self.assertGreater(auto[0].get("notBefore") or 0, 0)
        again = runtime._schedule_followup(
            self.path, self.gid, "backend", "实现接口", "m-src", task["id"],
            [{"tag": "ETA", "text": "1m"}], resumes=0,
        )
        self.assertIsNone(again)
        doc = store.load(self.path)
        auto = [item for item in doc["queue"]
                if item["role"] == "backend" and (item["payload"] or {}).get("autoResume")]
        self.assertEqual(len(auto), 1)

    # ── 普通角色把 ETA 写在 RESULT 里也能被自动续跑接住 ───────────────────
    def test_chain_premature_result_with_eta_schedules_resume(self):
        task = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "改接口",
            "owner": "backend", "leadId": "pm", "teamId": self.team["id"],
            "files": ["src/a.ts"],
        })["task"]
        assign = self.assign("backend", f"实现 {task['id']}")
        self.fake("RESULT: 已做一半，稍后继续\nETA: 1m")
        runtime._chain_run(
            self.path, self.gid, "backend", f"实现 {task['id']}",
            assign["id"], f"{self.gid}:backend", attempts=1, task_id=task["id"],
        )
        doc = store.load(self.path)
        auto = [item for item in doc["queue"]
                if item["role"] == "backend" and (item["payload"] or {}).get("autoResume")]
        self.assertEqual(len(auto), 1)
        self.assertEqual(auto[0]["payload"]["taskId"], task["id"])

    # ── 一次性角色运行（start_role 路径）的 ETA 也要接住 ───────────────────
    def test_role_run_eta_schedules_followup(self):
        doc = store.load(self.path)
        member = next(m for m in store.find_group(doc, self.gid)["members"] if m["role"] == "pm")
        inbound = self.assign("pm", "等 QA 回执")
        self.fake("RESULT: 等 QA 回执后再复核\nETA: 1m")
        runtime._thread_run(
            self.path, self.gid, "pm", "等 QA 回执", inbound["id"], member,
            f"{self.gid}:pm", 1, 0,
        )
        doc = store.load(self.path)
        auto = [item for item in doc["queue"]
                if item["role"] == "pm" and (item["payload"] or {}).get("autoResume")]
        self.assertTrue(auto)
        self.assertEqual(auto[0]["kind"], "role")
        self.assertEqual(auto[0]["payload"]["resumes"], 1)

    # ── 认领：评审通过进入 QA 后释放，不再挡下一个任务 ─────────────────────
    def test_claims_released_when_task_enters_qa(self):
        first = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "第一",
            "owner": "backend", "leadId": "pm", "teamId": self.team["id"],
            "files": ["src/a.ts"],
        })["task"]
        tasks.update_task(self.path, first["id"], {"status": "running"})
        tasks.update_task(self.path, first["id"], {"status": "review"})
        tasks.review_task(self.path, first["id"], "pass", by="pm")
        self.assertEqual(tasks.find_task(store.load(self.path), first["id"])["status"], "qa")
        second = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "第二",
            "owner": "backend", "leadId": "pm", "teamId": self.team["id"],
            "files": ["src/a.ts"],
        })
        self.assertEqual(second["task"]["status"], "queued")

    # ── TASK 落库失败 → 带原因回灌并自动重试 ──────────────────────────────
    def test_task_materialization_failure_schedules_retry_with_reason(self):
        blocker = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "占位",
            "owner": "backend", "leadId": "pm", "teamId": self.team["id"],
            "files": ["src/a.ts"],
        })["task"]
        inbound = self.assign("pm", "拆任务")
        payload = {
            "owner": "backend", "title": "冲突卡", "files": ["src/a.ts"],
            "acceptance": [{"text": "ok"}],
        }
        import json
        self.fake("TASK: " + json.dumps(payload, ensure_ascii=False))
        runtime._chain_run(
            self.path, self.gid, "pm", "拆任务", inbound["id"],
            f"{self.gid}:pm", attempts=1,
        )
        doc = store.load(self.path)
        retries = [item for item in doc["queue"]
                   if (item.get("payload") or {}).get("planRetry")]
        self.assertEqual(len(retries), 1, "TASK 落库失败后应自动安排一次重试")
        text = retries[0]["payload"]["text"]
        self.assertIn("TASK_FILE_CLAIMED", text)
        self.assertIn(blocker["id"], text)
        self.assertEqual(retries[0]["payload"]["resumes"], 1)

    def test_plan_retry_exhaustion_notifies_boss_with_reason(self):
        runtime._schedule_plan_retry(
            self.path, self.gid, "pm", "拆任务", "m-x", None,
            ["TASK_FILE_CLAIMED: src/a.ts 被 t-1 认领"], resumes=runtime.AUTO_RESUME_MAX,
        )
        doc = store.load(self.path)
        last = store.find_group(doc, self.gid)["messages"][-1]
        self.assertEqual(last["tag"], "ESCALATE")
        self.assertEqual(last["to"], "user")
        self.assertIn("TASK_FILE_CLAIMED", last["text"])
        self.assertIn("t-1", last["text"])

    # ── QA 通过后：代码任务自动合并（不需要 BOSS）─────────────────────────
    def test_auto_merge_without_boss(self):
        repo = self.dir / "repo"
        repo.mkdir()
        (repo / "src").mkdir()
        (repo / "src" / "a.ts").write_text("export const a = 1;\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "a@b.c"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "lab"], check=True)
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
        group = store.create_group(self.path, "自动合并项目", str(repo), root=str(self.dir))
        gid = group["id"]
        store.set_file_owner(self.path, gid, "src/a.ts", "backend", by="user")
        task = tasks.create_task(self.path, {
            "groupId": gid, "kind": "implementation", "title": "自动合并",
            "owner": "backend", "files": ["src/a.ts"], "mergePolicy": "auto",
        })["task"]
        tasks.update_task(self.path, task["id"], {"status": "running"})
        (repo / "src" / "a.ts").write_text("export const a = 2;\n", encoding="utf-8")
        tasks.update_task(self.path, task["id"], {"status": "review"})
        tasks.review_task(self.path, task["id"], "pass", by="pm")
        evidence.add_evidence(self.path, task["id"], [{
            "type": "command", "command": "node --test", "exitCode": 0,
            "summary": "ok", "source": "machine",
        }], produced_by="backend", source="machine")
        evidence.qa_decide(self.path, task["id"], "pass", [], by="qa")
        self.assertEqual(tasks.find_task(store.load(self.path), task["id"])["status"], "merge")
        runtime._finish_after_qa_pass(self.path, task["id"], by="qa")
        current = tasks.find_task(store.load(self.path), task["id"])
        self.assertEqual(current["status"], "done")
        self.assertEqual((current.get("merge") or {}).get("state"), "merged")
        staged = subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        self.assertEqual(staged, "", "自动合并后工作区应当干净")
        self.assertIn("a = 2", (repo / "src" / "a.ts").read_text(encoding="utf-8"))

    def test_dependent_queued_task_starts_when_dependency_done(self):
        first = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "前置",
            "owner": "backend", "leadId": "pm", "teamId": self.team["id"],
            "files": ["src/a.ts"], "mergePolicy": "none",
        })["task"]
        second = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "后续",
            "owner": "backend", "leadId": "pm", "teamId": self.team["id"],
            "files": ["tests/dep.md"], "dependsOn": [first["id"]],
        })["task"]
        for status in ("running", "review"):
            tasks.update_task(self.path, first["id"], {"status": status})
        tasks.review_task(self.path, first["id"], "pass", by="pm")
        evidence.add_evidence(self.path, first["id"], [{
            "type": "command", "command": "node --test", "exitCode": 0,
            "summary": "ok", "source": "machine",
        }], produced_by="backend", source="machine")
        evidence.qa_decide(self.path, first["id"], "pass", [], by="qa")
        runtime._finish_after_qa_pass(self.path, first["id"], by="qa")
        self.assertEqual(tasks.find_task(store.load(self.path), second["id"])["status"], "running")
        doc = store.load(self.path)
        self.assertTrue([q for q in doc["queue"]
                         if (q.get("payload") or {}).get("taskId") == second["id"]])

    def test_branch_recovery_when_owner_committed_on_role_branch(self):
        repo = self.dir / "repo2"
        repo.mkdir()
        (repo / "src").mkdir()
        (repo / "src" / "a.ts").write_text("export const a = 1;\n", encoding="utf-8")
        def git(*args):
            return subprocess.run(
                ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
            ).stdout
        git("init", "-q", "-b", "main")
        git("config", "user.email", "a@b.c")
        git("config", "user.name", "lab")
        git("add", "-A")
        git("commit", "-q", "-m", "init")
        group = store.create_group(self.path, "恢复项目", str(repo), root=str(self.dir))
        gid = group["id"]
        store.set_group_worktree_mode(self.path, gid, True)
        wt = worktrees.ensure(str(repo), "backend")
        (wt / "src" / "a.ts").write_text("export const a = 2;\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(wt), "add", "src/a.ts"], check=True)
        subprocess.run(["git", "-C", str(wt), "-c", "user.name=lab",
                        "-c", "user.email=a@b.c", "commit", "-q", "-m", "fix"], check=True)
        sha = subprocess.run(["git", "-C", str(wt), "rev-parse", "HEAD"],
                             capture_output=True, text=True, check=True).stdout.strip()
        task = tasks.create_task(self.path, {
            "groupId": gid, "kind": "implementation", "title": "恢复",
            "owner": "backend", "files": ["src/a.ts"],
        })["task"]
        self.assertIsNone((task.get("branch") or {}).get("commits"))
        self.assertTrue(runtime._recover_task_branch(self.path, task["id"]))
        current = tasks.find_task(store.load(self.path), task["id"])
        self.assertEqual((current.get("branch") or {}).get("commits"), [sha])
        self.assertEqual((current.get("branch") or {}).get("role"), "backend")

    def test_dispatch_to_qa_prefers_qa_state_task_over_later_reference(self):
        first = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "待验收",
            "owner": "backend", "leadId": "pm", "teamId": self.team["id"],
            "files": ["src/a.ts"], "mergePolicy": "none",
        })["task"]
        for status in ("running", "review"):
            tasks.update_task(self.path, first["id"], {"status": status})
        tasks.review_task(self.path, first["id"], "pass", by="pm")
        second = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "排队中",
            "owner": "backend", "leadId": "pm", "teamId": self.team["id"],
            "files": ["tests/second.md"],
        })["task"]
        inbound = self.assign("pm", "给 QA 派活")
        self.fake(f"HANDOFF: @qa 先处理 {first['id']}，再等 {second['id']} 的包")
        runtime.run_role(self.path, self.gid, "pm", "给 QA 派活", inbound["id"])
        doc = store.load(self.path)
        items = [item for item in doc["queue"] if item["role"] == "qa"]
        self.assertTrue(items)
        self.assertEqual(items[0]["payload"]["taskId"], first["id"])

    def test_qa_accept_reads_task_id_from_another_message(self):
        first = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "待验收",
            "owner": "backend", "leadId": "pm", "teamId": self.team["id"],
            "files": ["src/a.ts"], "mergePolicy": "none",
        })["task"]
        for status in ("running", "review"):
            tasks.update_task(self.path, first["id"], {"status": status})
        tasks.review_task(self.path, first["id"], "pass", by="pm")
        evidence.add_evidence(self.path, first["id"], [{
            "type": "command", "command": "node --test", "exitCode": 0,
            "summary": "ok", "source": "machine",
        }], produced_by="backend", source="machine")
        second = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "别的任务",
            "owner": "backend", "leadId": "pm", "teamId": self.team["id"],
            "files": ["tests/other.md"],
        })["task"]
        runtime._handle_qa_accept(
            self.path, "qa", f"验收 {second['id']}：随便看看",
            [{"tag": "ACCEPT", "text": "pass"},
             {"tag": "ETA", "text": "0m", "to": "pm", "from": "qa",
              "text": f"{first['id']} 定向复验通过"}],
            preferred_task_id=second["id"], group_id=self.gid,
        )
        doc = store.load(self.path)
        self.assertEqual(tasks.find_task(doc, first["id"])["status"], "done")
        self.assertEqual(tasks.find_task(doc, second["id"])["status"], "queued")


if __name__ == "__main__":
    unittest.main()
