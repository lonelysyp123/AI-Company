"""M7 汇报链：不允许越级沟通（CTO→PM→组长→组员，QA 归组长，HR 只对 CTO）。

BOSS 的原话：「CTO 和后端开发之间有很密切的沟通，这个其实是不合理的，
CTO 更多的是和 PM 沟通，PM 和后端组长沟通，后端组长才和后端开发沟通，不要越级沟通。」
"""

import shutil
import sys
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
TMP_ROOT = ROOT / "data"
sys.path.insert(0, str(APP))
import hierarchy  # noqa: E402
import projects  # noqa: E402
import runtime  # noqa: E402
import store  # noqa: E402
import tasks  # noqa: E402

# 整套测试会跑上百次角色运行：把每分钟额度上限调高，别被 27 次/分钟卡住
runtime.set_quota_limit(100_000)


def new_db(tag="m7"):
    d = TMP_ROOT / f"tests-tmp-{tag}-{uuid.uuid4().hex[:8]}"
    d.mkdir(parents=True, exist_ok=True)
    path = d / "groups.json"
    store.save(path, store.default_doc())
    return d, path


class ChainOfCommandTree(unittest.TestCase):
    """纯函数：谁能直接找谁。"""

    def setUp(self):
        self.dir, self.path = new_db()
        self.ws = self.dir / "ws"
        self.ws.mkdir()
        self.group = store.create_group(self.path, "项目", str(self.ws), root=str(self.dir))
        self.gid = self.group["id"]
        self.team = projects.create_team(self.path, {
            "groupId": self.gid, "kind": "backend", "leadId": "backend",
            "members": ["qa"], "ownership": {"src/**": "backend", "tests/**": "qa"},
        })
        self.doc = store.load(self.path)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_parent_chain(self):
        self.assertEqual(hierarchy.parent_of(self.doc, self.gid, "cto"), "user")
        self.assertEqual(hierarchy.parent_of(self.doc, self.gid, "pm"), "cto")
        self.assertEqual(hierarchy.parent_of(self.doc, self.gid, "backend"), "pm")
        self.assertEqual(hierarchy.parent_of(self.doc, self.gid, "qa"), "backend")
        self.assertIsNone(hierarchy.parent_of(self.doc, self.gid, "user"))
        self.assertEqual(hierarchy.depth_of(self.doc, self.gid, "user"), 0)
        self.assertEqual(hierarchy.depth_of(self.doc, self.gid, "qa"), 4)

    def test_direct_only_adjacent(self):
        d = self.doc
        self.assertTrue(hierarchy.is_direct(d, self.gid, "cto", "pm"))
        self.assertTrue(hierarchy.is_direct(d, self.gid, "pm", "cto"))
        self.assertTrue(hierarchy.is_direct(d, self.gid, "pm", "backend"))
        self.assertTrue(hierarchy.is_direct(d, self.gid, "backend", "qa"))
        self.assertTrue(hierarchy.is_direct(d, self.gid, "qa", "backend"))
        self.assertFalse(hierarchy.is_direct(d, self.gid, "cto", "backend"))
        self.assertFalse(hierarchy.is_direct(d, self.gid, "cto", "qa"))
        # QA 起草验收标准要 PM 确认，这条例外是既定流程
        self.assertTrue(hierarchy.is_direct(d, self.gid, "qa", "pm"))
        self.assertTrue(hierarchy.is_direct(d, self.gid, "pm", "qa"))

    def test_next_hop(self):
        d = self.doc
        self.assertEqual(hierarchy.next_hop(d, self.gid, "cto", "backend"), "pm")
        self.assertEqual(hierarchy.next_hop(d, self.gid, "cto", "qa"), "pm")
        self.assertEqual(hierarchy.next_hop(d, self.gid, "pm", "qa"), "qa")
        self.assertEqual(hierarchy.next_hop(d, self.gid, "qa", "cto"), "backend")
        self.assertEqual(hierarchy.next_hop(d, self.gid, "backend", "pm"), "pm")

    def test_resolve_target_aliases(self):
        d = self.doc
        self.assertEqual(hierarchy.resolve_target(d, self.gid, "backend"), "backend")
        self.assertEqual(hierarchy.resolve_target(d, self.gid, "组长"), "backend")
        self.assertEqual(hierarchy.resolve_target(d, self.gid, "PM"), "pm")
        self.assertEqual(hierarchy.resolve_target(d, self.gid, "测试"), "qa")
        self.assertEqual(hierarchy.resolve_target(d, self.gid, "CTO"), "cto")
        self.assertIsNone(hierarchy.resolve_target(d, self.gid, "外星人"))

    def test_route_segments_marks_redirect(self):
        routed = hierarchy.route_segments(self.doc, self.gid, "cto", [
            {"tag": "ASSIGN", "to": "backend", "text": "改 pdu.js"},
            {"tag": "ASSIGN", "to": "pm", "text": "写 PRD"},
        ])
        self.assertEqual(routed[0]["to"], "pm")
        self.assertEqual(routed[0]["redirectedFrom"], "backend")
        self.assertIn("编排器转达", routed[0]["text"])
        self.assertIn("改 pdu.js", routed[0]["text"])
        self.assertEqual(routed[1]["to"], "pm")
        self.assertNotIn("redirectedFrom", routed[1])

    def test_hr_only_talks_to_cto(self):
        center = store.create_group(self.path, "人才中心", str(self.dir / "hr"),
                                    kind="hr", root=None)
        doc = store.load(self.path)
        self.assertEqual(hierarchy.parent_of(doc, center["id"], "hr"), "cto")
        self.assertTrue(hierarchy.is_direct(doc, center["id"], "cto", "hr"))
        self.assertFalse(hierarchy.is_direct(doc, center["id"], "hr", "backend"))


class ChainOfCommandRuntime(unittest.TestCase):
    def setUp(self):
        self.dir, self.path = new_db()
        self.ws = self.dir / "ws"
        self.ws.mkdir()
        (self.ws / "src").mkdir()
        (self.ws / "src" / "a.js").write_text("export const a = 1;\n", encoding="utf-8")
        self.group = store.create_group(self.path, "项目", str(self.ws), root=str(self.dir))
        self.gid = self.group["id"]
        self.team = projects.create_team(self.path, {
            "groupId": self.gid, "kind": "backend", "leadId": "backend",
            "members": ["qa"], "ownership": {"src/**": "backend", "tests/**": "qa"},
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
                "text": text, "sessionId": f"sess-{role}-{calls['n']}",
                "requests": 1, "log": "", "usage": None,
            }

        runtime._run_process = fake_run

    def assign(self, sender: str, to: str, text: str):
        # 测试里不跑真实会话：用编排器身份补 ASSIGN（system=True 跳过会话签名）
        return store.append_message(
            self.path, self.gid, sender, to, text, tag="ASSIGN", system=True,
        )

    def outbox(self, doc):
        return [m for m in store.find_group(doc, self.gid)["messages"] if m.get("tag") == "ASSIGN"]

    def test_cto_cannot_assign_member_directly(self):
        self.fake("ASSIGN @backend: 改 src/a.js；验收：单测过")
        result = runtime.run_role(self.path, self.gid, "cto", "让后端改代码")
        doc = store.load(self.path)
        assign = self.outbox(doc)[-1]
        self.assertEqual(assign["to"], "pm")
        self.assertIn("越级", assign["text"])
        self.assertIn("@backend", assign["text"])
        self.assertEqual(result["redirects"][0]["original"], "backend")
        self.assertEqual(result["redirects"][0]["to"], "pm")
        queued = [item for item in doc["queue"] if item["role"] == "pm"]
        self.assertTrue(queued)
        self.assertFalse([item for item in doc["queue"] if item["role"] == "backend"])

    def test_cto_cannot_assign_lead_directly(self):
        self.fake("ASSIGN @backend: 评估一下这个需求")
        runtime.run_role(self.path, self.gid, "cto", "评估需求")
        doc = store.load(self.path)
        assign = self.outbox(doc)[-1]
        self.assertEqual(assign["to"], "pm")
        self.assertEqual([t for t in doc["tasks"] if t["kind"] == "analysis"], [])

    def test_pm_handoff_lead_creates_plan_task(self):
        inbound = self.assign("cto", "pm", "写 PRD 并交给组长")
        self.fake("PRD: docs/company/产品需求文档.md 解析 Modbus\nHANDOFF: @backend 按方案实现")
        result = runtime.run_role(self.path, self.gid, "pm", "写 PRD", inbound["id"])
        doc = store.load(self.path)
        plans = [task for task in doc["tasks"] if task["kind"] == "analysis"]
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0]["owner"], "backend")
        self.assertEqual(result["dispatched"], ["backend"])
        queued = [item for item in doc["queue"] if item["role"] == "backend"]
        self.assertEqual(queued[0]["payload"]["taskId"], plans[0]["id"])

    def test_lead_task_assign_authored_by_lead(self):
        inbound = self.assign("pm", "backend", "按 PRD 拆任务")
        self.fake('TASK: {"owner":"qa","title":"补测试","files":["tests/a.test.js"],'
                  '"acceptance":[{"text":"用例通过"}]}')
        runtime.run_role(self.path, self.gid, "backend", "拆任务", inbound["id"])
        doc = store.load(self.path)
        assign = self.outbox(doc)[-1]
        self.assertEqual(assign["from"], "backend")
        self.assertEqual(assign["to"], "qa")
        self.assertTrue(assign.get("system"))
        self.assertTrue([item for item in doc["queue"] if item["role"] == "qa"])

    def test_member_result_escalates_to_lead_not_cto(self):
        inbound = self.assign("backend", "qa", "补测试")
        self.fake("RESULT: 补完了 tests/a.test.js\n偏好更新：无")
        runtime.run_role(self.path, self.gid, "qa", "补测试", inbound["id"])
        doc = store.load(self.path)
        self.assertTrue([item for item in doc["queue"] if item["role"] == "backend"])
        self.assertFalse([item for item in doc["queue"] if item["role"] == "cto"])
        nudge = self.outbox(doc)[-1]
        self.assertEqual(nudge["to"], "backend")
        self.assertEqual(nudge["from"], "pm")

    def test_member_cannot_call_cto_directly(self):
        inbound = self.assign("backend", "qa", "补测试")
        self.fake("ASK @cto: 这个接口要不要支持 RTU？")
        runtime.run_role(self.path, self.gid, "qa", "补测试", inbound["id"])
        doc = store.load(self.path)
        ask = [m for m in store.find_group(doc, self.gid)["messages"]
               if m.get("tag") == "ASK"][-1]
        self.assertEqual(ask["from"], "qa")
        self.assertEqual(ask["to"], "backend")

    def test_qa_accept_assign_comes_from_lead(self):
        # 本条只在本测试里临时加一个非组长的执行角色，避免影响其他用例的汇报链。
        projects.update_team(self.path, self.team["id"], {
            "members": ["qa", "frontend"],
            "ownership": {"src/**": "backend", "tests/**": "qa", "web/**": "frontend"},
        })
        task = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "改接口",
            "owner": "frontend", "leadId": "backend", "teamId": self.team["id"],
            "files": ["web/a.js"],
        })["task"]
        tasks.update_task(self.path, task["id"], {"status": "running"})
        tasks.update_task(self.path, task["id"], {"status": "review"})
        review_assign = self.assign("pm", "backend", f"评审 {task['id']}")
        self.fake("REVIEW: pass\n测试覆盖够")
        runtime.run_role(self.path, self.gid, "backend", f"评审 {task['id']}",
                         review_assign["id"])
        doc = store.load(self.path)
        assign = self.outbox(doc)[-1]
        self.assertEqual(assign["from"], "backend")
        self.assertEqual(assign["to"], "qa")
        self.assertIn(f"验收 {task['id']}", assign["text"])

    def test_start_task_assign_from_supervisor(self):
        task = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "改接口",
            "owner": "qa", "teamId": self.team["id"], "files": ["tests/a.test.js"],
        })["task"]
        result = runtime.start_task(self.path, task["id"])
        self.assertEqual(result["assign"]["from"], "backend")
        self.assertEqual(result["assign"]["to"], "qa")
        self.assertTrue(result["assign"].get("system"))

    def test_system_message_skips_session_signature(self):
        with self.assertRaises(store.StoreError):
            store.append_message(self.path, self.gid, "backend", "qa", "派活", tag="ASSIGN")
        message = store.append_message(
            self.path, self.gid, "backend", "qa", "派活", tag="ASSIGN",
            system=True, origin="m-1",
        )
        self.assertTrue(message.get("system"))
        self.assertEqual(message.get("origin"), "m-1")

    def test_run_notice_goes_to_supervisor(self):
        """超时/限流这类运行告警发给直接上级，不在群里制造 CTO→组员 的越级声音。"""
        runtime._notify(self.path, self.gid, "qa", "第 3 步超时（180s）")
        doc = store.load(self.path)
        notice = [m for m in store.find_group(doc, self.gid)["messages"]
                  if m.get("tag") == "ESCALATE"][-1]
        self.assertEqual(notice["from"], "pm")
        self.assertEqual(notice["to"], "backend")
        self.assertIn("[qa]", notice["text"])
        self.assertTrue(notice.get("system"))

    def test_onboard_notice_goes_to_boss_and_assign_via_supervisor(self):
        result = runtime.onboard_role(self.path, self.gid, "frontend", "先看项目说明")
        self.assertEqual(result["message"]["to"], "user")
        self.assertIn("@dev-manager", result["message"]["text"])
        doc = store.load(self.path)
        queued = [item for item in doc["queue"] if item["role"] == "cto"]
        self.assertTrue(queued)
        self.assertIn("@dev-manager", queued[0]["payload"]["instruction"])

    def test_no_cross_level_messages_after_flow(self):
        """跑完 CTO→PM→组长→组员 一条链后，群里不该出现越级消息。"""
        self.fake("ASSIGN @qa: 补测试；验收：用例通过")
        runtime.run_role(self.path, self.gid, "cto", "补测试")
        inbound = self.outbox(store.load(self.path))[-1]
        self.fake("PRD: docs/company/产品需求文档.md 补测试\nHANDOFF: @backend 安排")
        runtime.run_role(self.path, self.gid, "pm", "写 PRD", inbound["id"])
        doc = store.load(self.path)
        for message in store.find_group(doc, self.gid)["messages"]:
            src, dst = message.get("from"), message.get("to")
            if not src or not dst or src == "user":
                continue
            self.assertTrue(
                hierarchy.is_direct(doc, self.gid, src, dst),
                f"越级消息：{src} -> {dst}（{message.get('tag')}）{message.get('text')[:40]}",
            )


if __name__ == "__main__":
    unittest.main()
