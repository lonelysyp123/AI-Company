"""PM 的 HANDOFF 必须先落成正式 ASSIGN，组长才说得出话。

回归 m-241：PM 用 HANDOFF 把活交给组长，编排器拿 HANDOFF 的 id 起链，
组长一开口就被签名校验判 TASK_NOT_ASSIGNED（「没有被派过任务 m-241」），整条链第 1 步就挂。
"""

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


def new_db(tag="handoff"):
    d = TMP_ROOT / f"tests-tmp-{tag}-{uuid.uuid4().hex[:8]}"
    d.mkdir(parents=True, exist_ok=True)
    path = d / "groups.json"
    store.save(path, store.default_doc())
    return d, path


class HandoffBecomesAssign(unittest.TestCase):
    def setUp(self):
        self.dir, self.path = new_db()
        self.ws = self.dir / "ws"
        self.ws.mkdir()
        self.group = store.create_group(self.path, "modbus", str(self.ws), root=str(self.dir))
        self.gid = self.group["id"]
        projects.create_team(self.path, {
            "groupId": self.gid, "kind": "backend", "leadId": "backend",
            "members": ["qa"],
            "ownership": {"src/**": "backend", "tests/**": "qa"},
        })
        store.set_paused(self.path, True)
        runtime.set_quota_limit(100_000)  # 整套测试会跑上百次角色运行，别被 27 次/分钟卡住
        self._real = runtime._run_process

    def tearDown(self):
        runtime._run_process = self._real
        shutil.rmtree(self.dir, ignore_errors=True)

    def fake(self, text: str):
        def fake_run(group, role, prompt, session_id, timeout=None, model=None,
                     effort="off", run_id=None, data_path=None, beat=None):
            return {
                "text": text, "sessionId": f"sess-{role}", "requests": 1,
                "log": "", "usage": None,
            }

        runtime._run_process = fake_run

    def test_handoff_creates_formal_assign_and_lead_can_reply(self):
        inbound = store.append_message(
            self.path, self.gid, "cto", "pm", "写 PRD 并交给组长", tag="ASSIGN"
        )
        self.fake("PRD: docs/company/产品需求文档.md 解析 Modbus\nHANDOFF: @backend 按方案实现")
        runtime.run_role(self.path, self.gid, "pm", "写 PRD", inbound["id"])

        doc = store.load(self.path)
        assigns = [
            m for m in store.find_group(doc, self.gid)["messages"]
            if m.get("tag") == "ASSIGN" and m.get("to") == "backend"
        ]
        self.assertEqual(len(assigns), 1, "HANDOFF 没有落成派给组长的 ASSIGN")
        self.assertEqual(assigns[0]["from"], "pm")
        self.assertTrue(assigns[0].get("system"))
        queued = [item for item in doc["queue"] if item["role"] == "backend"]
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["payload"]["source"], assigns[0]["id"],
                         "起链用的任务号必须是那条 ASSIGN，不是 HANDOFF")
        plan = tasks.find_task(doc, queued[0]["payload"]["taskId"])
        self.assertEqual(plan["assignMessageId"], assigns[0]["id"])

        # 组长真的能回话（以前会在这里抛 TASK_NOT_ASSIGNED）
        self.fake("ACTION: 收到，先拆任务")
        runtime._chain_run(
            self.path, self.gid, "backend", queued[0]["payload"]["text"],
            queued[0]["payload"]["source"], f"{self.gid}:backend",
            task_id=queued[0]["payload"]["taskId"],
        )
        doc = store.load(self.path)
        replies = [
            m for m in store.find_group(doc, self.gid)["messages"]
            if m.get("from") == "backend"
        ]
        self.assertTrue(replies, "组长还是没能发言")
        self.assertEqual(replies[-1]["task"], assigns[0]["id"])
        self.assertEqual(tasks.find_task(doc, plan["id"])["status"], "done")

    def test_assign_message_is_reused_as_is(self):
        inbound = store.append_message(
            self.path, self.gid, "cto", "pm", "把活交给组长", tag="ASSIGN"
        )
        self.fake("ASSIGN @backend: 拆任务；验收：有回执")
        runtime.run_role(self.path, self.gid, "pm", "派活", inbound["id"])
        doc = store.load(self.path)
        assigns = [
            m for m in store.find_group(doc, self.gid)["messages"]
            if m.get("tag") == "ASSIGN" and m.get("to") == "backend"
        ]
        self.assertEqual(len(assigns), 1, "本来就是 ASSIGN，不该再补一条")
        self.assertFalse(assigns[0].get("system"))
        queued = [item for item in doc["queue"] if item["role"] == "backend"]
        self.assertEqual(queued[0]["payload"]["source"], assigns[0]["id"])

    # ── 派工写进正文也要能派出去 ─────────────────────────────────────────
    def test_inline_assign_in_body_is_parsed(self):
        segments = runtime._parse_segments(
            "ACTION: 已转组长派 QA 与 backend。下一步：等回执。偏好更新：无 "
            "@backend [ASSIGN]: 请派 @qa 验收 t-1 "
            "@backend [HANDOFF]: 返工 t-2"
        )
        self.assertEqual(
            [(s["tag"], s["to"]) for s in segments],
            [("ACTION", None), ("ASSIGN", "backend"), ("HANDOFF", "backend")],
        )
        self.assertIn("等回执", segments[0]["text"])
        self.assertEqual(segments[1]["text"], "请派 @qa 验收 t-1")
        self.assertEqual(segments[2]["text"], "返工 t-2")

    def test_inline_assign_dispatches_lead(self):
        inbound = store.append_message(
            self.path, self.gid, "cto", "pm", "转组长派活", tag="ASSIGN"
        )
        self.fake(
            "ACTION: 已核基线；已转组长。偏好更新：无 "
            "@backend [ASSIGN]: 请派 @qa 出 t-1 验收结论"
        )
        result = runtime.run_role(self.path, self.gid, "pm", "转组长", inbound["id"])
        self.assertEqual(result["dispatched"], ["backend"])
        doc = store.load(self.path)
        queued = [item for item in doc["queue"] if item["role"] == "backend"]
        self.assertEqual(len(queued), 1, "正文里的 [ASSIGN] 没有派链给组长")
        self.assertIn("验收结论", queued[0]["payload"]["text"])


if __name__ == "__main__":
    unittest.main()
