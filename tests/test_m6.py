"""M6 编排集成：ASSIGN→任务、组长拆任务、交付→评审→QA。"""

import json
import shutil
import sys
import uuid
from pathlib import Path

import unittest

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
TMP_ROOT = ROOT / "data"
sys.path.insert(0, str(APP))
import projects  # noqa: E402
import runtime  # noqa: E402
import store  # noqa: E402
import tasks  # noqa: E402

# 整套测试会跑上百次角色运行：把每分钟额度上限调高，别被 27 次/分钟卡住
runtime.set_quota_limit(100_000)


def new_db(tag="m6"):
    d = TMP_ROOT / f"tests-tmp-{tag}-{uuid.uuid4().hex[:8]}"
    d.mkdir(parents=True, exist_ok=True)
    path = d / "groups.json"
    store.save(path, store.default_doc())
    return d, path


class Orchestration(unittest.TestCase):
    def setUp(self):
        self.dir, self.path = new_db()
        self.ws = self.dir / "ws"
        self.ws.mkdir()
        (self.ws / "src").mkdir()
        (self.ws / "src" / "a.ts").write_text("export const a = 1;\n", encoding="utf-8")
        self.group = store.create_group(self.path, "项目", str(self.ws), root=str(self.dir))
        self.gid = self.group["id"]
        self.team = projects.create_team(self.path, {
            "groupId": self.gid, "kind": "backend", "leadId": "pm",
            "members": ["backend", "qa"],
            "ownership": {"src/**": "backend"},
        })
        store.set_paused(self.path, True)
        runtime.set_quota_limit(100_000)  # 整套测试会跑上百次角色运行，别被 27 次/分钟卡住
        self._real = runtime._run_process

    def tearDown(self):
        runtime._run_process = self._real
        shutil.rmtree(self.dir, ignore_errors=True)

    def fake(self, text: str):
        calls = {"n": 0}

        def fake_run(group, role, prompt, session_id, timeout=None, model=None,
                     effort="off", run_id=None, data_path=None, beat=None):
            calls["n"] += 1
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

    def test_start_task_wires_assign_and_queue(self):
        task = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "改接口",
            "owner": "backend", "teamId": self.team["id"], "files": ["src/a.ts"],
        })["task"]
        result = runtime.start_task(self.path, task["id"])
        self.assertEqual(result["task"]["status"], "running")
        self.assertEqual(result["task"]["assignMessageId"], result["assign"]["id"])
        self.assertEqual(result["queue"]["payload"]["taskId"], task["id"])
        self.assertEqual(result["assign"]["tag"], "ASSIGN")

    def test_transient_timeout_requeues_instead_of_failing(self):
        self.assertTrue(runtime._is_transient_error("dsh: TIMEOUT: Request timed out."))
        self.assertTrue(runtime._is_transient_error("HTTP 503 upstream"))
        self.assertFalse(runtime._is_transient_error("syntax error in config"))

        assign = self.assign("backend", "实现 Modbus")
        original = runtime._execute

        def boom(*args, **kwargs):
            raise RuntimeError("角色运行失败：dsh: TIMEOUT: Request timed out.")

        runtime._execute = boom
        try:
            runtime._chain_run(
                self.path, self.gid, "backend", "实现 Modbus", assign["id"],
                f"{self.gid}:backend", attempts=1,
            )
        finally:
            runtime._execute = original

        doc = store.load(self.path)
        queued = [item for item in doc["queue"] if item["role"] == "backend"]
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["attempts"], 2)
        member = next(m for m in store.find_group(doc, self.gid)["members"] if m["role"] == "backend")
        self.assertEqual(member["state"], "queued")
        events = [item.get("event") for item in store.read_audit(self.path)]
        self.assertIn("provider_timeout", events)

    def test_cto_assign_to_lead_creates_plan_task(self):
        self.fake("ASSIGN @pm: 把需求拆成前端/后端任务")
        runtime.run_role(self.path, self.gid, "cto", "拆任务")
        doc = store.load(self.path)
        plans = [task for task in doc["tasks"] if task["kind"] == "analysis"]
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0]["owner"], "pm")
        self.assertEqual(plans[0]["teamId"], self.team["id"])
        queued = [item for item in doc["queue"] if item["role"] == "pm"]
        self.assertTrue(queued)
        self.assertEqual(queued[0]["payload"]["taskId"], plans[0]["id"])

    def test_lead_task_materializes_implementation_tasks(self):
        plan = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "analysis", "title": "规划",
            "owner": "pm", "leadId": "pm", "teamId": self.team["id"],
        })["task"]
        tasks.update_task(self.path, plan["id"], {"status": "running"})
        assign = self.assign("pm", "拆任务")
        payload = {
            "owner": "backend", "title": "设备接口", "files": ["src/a.ts"],
            "acceptance": [{"text": "单测通过"}], "priority": 2,
        }
        self.fake("TASK: " + json.dumps(payload, ensure_ascii=False))
        runtime.run_role(self.path, self.gid, "pm", "拆任务", assign["id"],
                         entity_task_id=plan["id"])
        doc = store.load(self.path)
        impl = [task for task in doc["tasks"] if task["kind"] == "implementation"]
        self.assertEqual(len(impl), 1)
        self.assertEqual(impl[0]["owner"], "backend")
        self.assertEqual(impl[0]["status"], "running")
        self.assertEqual(impl[0]["parentId"], plan["id"])
        self.assertEqual(impl[0]["leadId"], "pm")
        plan_after = tasks.find_task(doc, plan["id"])
        self.assertEqual(plan_after["status"], "done")
        queued = [item for item in doc["queue"] if item["payload"].get("taskId") == impl[0]["id"]]
        self.assertEqual(len(queued), 1)

    def test_employee_result_moves_review_and_enqueues_lead_review(self):
        task = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "改接口",
            "owner": "backend", "leadId": "pm", "teamId": self.team["id"],
            "files": ["src/a.ts"],
        })["task"]
        assign = self.assign("backend", "改接口")
        tasks.update_task(self.path, task["id"], {"status": "running"})
        self.fake("RESULT: 改完了，pytest 3 passed")
        runtime.run_role(self.path, self.gid, "backend", "改接口", assign["id"],
                         entity_task_id=task["id"])
        doc = store.load(self.path)
        current = tasks.find_task(doc, task["id"])
        self.assertEqual(current["status"], "review")
        queued = [item for item in doc["queue"] if item["role"] == "pm"]
        self.assertTrue(queued)
        text = queued[0]["payload"].get("text") or queued[0]["payload"].get("instruction") or ""
        self.assertIn("评审", text)

    def test_lead_review_pass_moves_qa_and_queues_qa(self):
        task = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "改接口",
            "owner": "backend", "leadId": "pm", "teamId": self.team["id"],
            "files": ["src/a.ts"],
        })["task"]
        tasks.update_task(self.path, task["id"], {"status": "running"})
        tasks.update_task(self.path, task["id"], {"status": "review"})
        assign = self.assign("pm", f"评审 {task['id']}：后端交付")
        self.fake("REVIEW: pass")
        runtime.run_role(self.path, self.gid, "pm", f"评审 {task['id']}：后端交付", assign["id"])
        doc = store.load(self.path)
        current = tasks.find_task(doc, task["id"])
        self.assertEqual(current["status"], "qa")
        self.assertEqual(current["review"]["decision"], "pass")
        qa_queue = [item for item in doc["queue"] if item["role"] == "qa"]
        self.assertTrue(qa_queue)
        text = qa_queue[0]["payload"].get("text") or qa_queue[0]["payload"].get("instruction") or ""
        self.assertIn(f"验收 {task['id']}", text)

    def test_cto_memory_is_shared_across_groups(self):
        other = store.create_group(self.path, "项目B", str(self.dir / "ws2"), root=str(self.dir))
        self.fake("RESULT: 项目A的口径：设备协议优先 Modbus")
        runtime.run_role(self.path, self.gid, "cto", "定口径")
        doc = store.load(self.path)
        group_b = store.find_group(doc, other["id"])
        context = runtime._role_context(group_b, "cto", doc=doc)
        self.assertIn("公司记忆", context)
        self.assertIn("Modbus", context)

    def test_role_prompts_are_distinct(self):
        doc = store.load(self.path)
        plain = store.create_group(self.path, "无团队项目", str(self.dir / "plain"), root=str(self.dir))
        pm = runtime._prompt(plain, "pm", "需求简报", "m-1", store.load(self.path))
        self.assertIn("PRD", pm)
        self.assertIn("HANDOFF", pm)
        qa = runtime._prompt(self.group, "qa", "请起草验收标准", "m-1", doc)
        self.assertIn("ACCEPTANCE", qa)
        lead = runtime._prompt(self.group, "pm", "评估方案并拆任务", "m-1", doc)
        self.assertIn("TASK", lead)
        self.assertTrue("git" in lead.lower())

    def test_lead_task_materializes_without_plan_task(self):
        # 团队建得比 CTO 派活晚时，组长没有 entity_task_id；TASK 仍要落成任务
        self.fake("TASK: " + json.dumps({
            "owner": "backend", "title": "实现 pdu", "files": ["src/a.ts"],
            "acceptance": [{"text": "单测通过"}],
        }, ensure_ascii=False))
        assign = self.assign("backend", "x")  # 占位，避免签名冲突
        lead_assign = self.assign("pm", "评估方案并拆任务")
        runtime.run_role(self.path, self.gid, "pm", "评估方案并拆任务", lead_assign["id"])
        doc = store.load(self.path)
        impl = [task for task in doc["tasks"] if task["kind"] == "implementation"]
        self.assertEqual(len(impl), 1)
        self.assertEqual(impl[0]["owner"], "backend")
        self.assertIsNone(impl[0]["parentId"])

    def test_lead_step_instruction_forbids_code(self):
        doc = store.load(self.path)
        self.assertTrue(runtime._lead_team(doc, self.gid, "pm"))
        captured = {}

        def fake_execute(data_path, group, role, instruction, task_id, member, timeout=None,
                         entity_task_id=None):
            captured["instruction"] = instruction
            return {"messages": [{"id": "m-1", "tag": "TASK", "text": "{}"}],
                    "requests": 1, "sessionId": "s"}

        original = runtime._execute
        runtime._execute = fake_execute
        try:
            assign = self.assign("pm", "评估方案并拆任务")
            runtime._chain_run(self.path, self.gid, "pm", "评估方案并拆任务",
                               assign["id"], f"{self.gid}:pm", attempts=1)
        finally:
            runtime._execute = original
        text = captured.get("instruction") or ""
        self.assertIn("不要修改任何文件", text)
        self.assertIn("TASK", text)

    def test_loop_detection_ignores_readonly_and_non_commands(self):
        import time as _time

        import runs as runs_mod

        now_ms = int(_time.time() * 1000)
        reads = [{"hash": "read", "at": now_ms - 1000, "text": "read"} for _ in range(6)]
        self.assertEqual(runs_mod.classify({"status": "running", "phase": "thinking",
                                            "startedTs": _time.time(),
                                            "lastEventTs": _time.time(),
                                            "lastSeenTs": _time.time(),
                                            "recentTools": reads})["state"], "healthy")
        status = [{"hash": "st", "at": now_ms - 1000, "text": "git status --porcelain"}
                  for _ in range(6)]
        self.assertNotEqual(runs_mod.classify({"status": "running", "phase": "tool",
                                               "startedTs": _time.time(),
                                               "lastEventTs": _time.time(),
                                               "lastSeenTs": _time.time(),
                                               "recentTools": status})["state"], "looping")
        same = [{"hash": "same", "at": now_ms - 1000, "text": "node --test tests/x.test.js"}
                for _ in range(6)]
        self.assertEqual(runs_mod.classify({"status": "running", "phase": "tool",
                                            "startedTs": _time.time(),
                                            "lastEventTs": _time.time(),
                                            "lastSeenTs": _time.time(),
                                            "recentTools": same})["state"], "looping")

    def test_request_review_endpoint_logic(self):
        task = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "改接口",
            "owner": "backend", "leadId": "pm", "teamId": self.team["id"],
            "files": ["src/a.ts"],
        })["task"]
        tasks.update_task(self.path, task["id"], {"status": "running"})
        result = runtime.request_review(self.path, task["id"])
        self.assertEqual(result["lead"], "pm")
        doc = store.load(self.path)
        current = tasks.find_task(doc, task["id"])
        self.assertEqual(current["status"], "review")
        self.assertTrue(any(q["role"] == "pm" for q in doc["queue"]))

    def test_request_qa_logic(self):
        task = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "改接口",
            "owner": "backend", "leadId": "pm", "teamId": self.team["id"],
            "files": ["src/a.ts"],
        })["task"]
        for status in ("running", "review"):
            tasks.update_task(self.path, task["id"], {"status": status})
        tasks.review_task(self.path, task["id"], "pass", by="pm")
        result = runtime.request_qa(self.path, task["id"])
        self.assertEqual(result["taskId"], task["id"])
        doc = store.load(self.path)
        self.assertTrue(any(q["role"] == "qa" for q in doc["queue"]))
        with self.assertRaises(store.StoreError):
            runtime.request_qa(self.path, "t-999")

    def test_role_run_retries_on_provider_timeout(self):
        assign = self.assign("backend", "干活")
        original = runtime._execute

        def boom(*args, **kwargs):
            raise RuntimeError("角色运行失败：dsh: TIMEOUT: Request timed out.")

        runtime._execute = boom
        try:
            runtime._thread_run(
                self.path, self.gid, "backend", "干活", assign["id"],
                {"role": "backend", "sessionId": None}, f"{self.gid}:backend", 1,
            )
        finally:
            runtime._execute = original
        doc = store.load(self.path)
        queued = [item for item in doc["queue"] if item["role"] == "backend"]
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["kind"], "role")
        self.assertEqual(queued[0]["attempts"], 2)

    def test_org_ui_contract(self):
        html = (ROOT / "app" / "index.html").read_text(encoding="utf-8")
        src = (ROOT / "app" / "app.js").read_text(encoding="utf-8")
        for marker in ('id="btn-employees"', 'id="org-overlay"', 'id="btn-org-employees"',
                       'id="btn-org-departments"', 'id="talent-position"', 'id="talent-status"'):
            self.assertIn(marker, html)
        for text in ("openOrg", "renderOrg", "appointEmployee", "layoffEmployee",
                     "evaluatePool", "deletePoolEntry"):
            self.assertIn(text, src)

    def test_cto_assign_hr_triggers_hire_search(self):
        center = store.create_group(self.path, "人才中心", str(self.dir / "hr"), kind="hr", root=None)
        self.fake("ASSIGN @hr: 招一个懂 Modbus 的后端；行业 iot；岗位 后端；技能 Modbus/MQTT")
        runtime.run_role(self.path, center["id"], "cto", "帮我招个人")
        doc = store.load(self.path)
        queued = [item for item in doc["queue"] if item["role"] == "hr"]
        self.assertEqual(len(queued), 1)
        text = queued[0]["payload"].get("instruction") or ""
        self.assertIn("服务端检索结果", text)
        self.assertIn("Modbus", text)

    def test_qa_accept_pass_moves_merge(self):
        # mergePolicy=none（证据/交付确认类）：QA 通过后直接 done，不再停在 merge 等 BOSS。
        task = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "改接口",
            "owner": "backend", "leadId": "pm", "teamId": self.team["id"],
            "files": ["src/a.ts"], "mergePolicy": "none",
        })["task"]
        for status in ("running", "review"):
            tasks.update_task(self.path, task["id"], {"status": status})
        tasks.review_task(self.path, task["id"], "pass", by="pm")
        import evidence
        evidence.add_evidence(self.path, task["id"], [{
            "type": "command", "command": "pytest -q", "exitCode": 0,
            "summary": "3 passed", "source": "machine",
        }], produced_by="backend", source="machine")
        assign = self.assign("qa", f"验收 {task['id']}：跑测试")
        self.fake("ACCEPT: pass\npytest 3 passed")
        runtime.run_role(self.path, self.gid, "qa", f"验收 {task['id']}：跑测试", assign["id"])
        current = tasks.find_task(store.load(self.path), task["id"])
        self.assertEqual(current["status"], "done")
        self.assertEqual(current["qa"]["decision"], "pass")


if __name__ == "__main__":
    unittest.main()
