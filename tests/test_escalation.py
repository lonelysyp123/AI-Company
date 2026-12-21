"""回归：analysis 任务收尾后，组长给上级的 RESULT/HANDOFF 仍必须转交上级。

2026-12-17 的 g-6 事故：dev-manager 跑的是 PM 派下来的 analysis 规划任务，
他回复“已合入 main，请 PM 核验并收口”时编排器把任务收尾误当成“有人接手”，
跳过 _escalate → PM 不被唤醒 → 全队空闲。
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
import projects  # noqa: E402
import runtime  # noqa: E402
import store  # noqa: E402
import tasks  # noqa: E402

runtime.set_quota_limit(100_000)


class EscalationAfterAnalysis(unittest.TestCase):
    def setUp(self):
        self.dir = TMP_ROOT / f"tests-tmp-escalation-{uuid.uuid4().hex[:8]}"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "groups.json"
        store.save(self.path, store.default_doc())
        self.ws = self.dir / "ws"
        self.ws.mkdir()
        (self.ws / "src").mkdir()
        (self.ws / "src" / "a.ts").write_text("export const a = 1;\n", encoding="utf-8")
        self.group = store.create_group(self.path, "项目", str(self.ws), root=str(self.dir))
        self.gid = self.group["id"]
        self.team = projects.create_team(self.path, {
            "groupId": self.gid, "kind": "backend", "leadId": "dev-manager",
            "members": ["frontend", "backend", "qa"],
            "ownership": {"src/**": "frontend"},
        })
        store.set_paused(self.path, True)
        self._real = runtime._run_process
        self.calls = 0

    def tearDown(self):
        runtime._run_process = self._real
        shutil.rmtree(self.dir, ignore_errors=True)

    def fake(self, texts):
        """texts: 单条字符串或按调用顺序返回的列表。"""
        if isinstance(texts, str):
            texts = [texts]
        queue = list(texts)

        def fake_run(group, role, prompt, session_id, timeout=None, model=None,
                     effort="off", run_id=None, data_path=None, beat=None):
            self.calls += 1
            text = queue.pop(0) if queue else texts[-1]
            return {
                "text": text,
                "sessionId": f"sess-{role}-{self.calls}",
                "requests": 1,
                "log": "",
                "usage": None,
            }

        runtime._run_process = fake_run

    def make_plan(self):
        task = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "analysis",
            "title": "规划：合入 t-105 后请 PM 核验",
            "owner": "dev-manager", "leadId": "dev-manager",
            "teamId": self.team["id"], "status": "queued", "priority": 1,
        })["task"]
        tasks.update_task(self.path, task["id"], {"status": "running"})
        return task["id"]

    def assign_to_dev_manager(self, text="请合入 t-105 并回执新的 main hash"):
        assign = store.append_message(
            self.path, self.gid, "pm", "dev-manager", text, tag="ASSIGN", system=True
        )
        runtime.run_role(
            self.path, self.gid, "dev-manager", text, assign["id"],
            entity_task_id=self.plan_id,
        )
        return assign

    def test_analysis_result_escalates_to_parent(self):
        """事故原样场景：analysis 任务上的 RESULT 必须把 PM 入队。"""
        self.plan_id = self.make_plan()
        self.fake("RESULT: @pm 已合入 main 60d4364，请核验并收口 t-105")
        assign = self.assign_to_dev_manager()
        doc = store.load(self.path)
        plan = tasks.find_task(doc, self.plan_id)
        self.assertEqual(plan["status"], "done")
        self.assertEqual((plan.get("meta") or {}).get("escalatedTo"), "pm")
        pm_items = [item for item in doc["queue"] if item["role"] == "pm"]
        self.assertEqual(len(pm_items), 1)
        text = pm_items[0]["payload"].get("instruction") or pm_items[0]["payload"].get("text") or ""
        self.assertIn("已合入 main", text)
        new_msgs = store.find_group(doc, self.gid)["messages"]
        self.assertTrue(any(
            m.get("from") == "cto" and m.get("to") == "pm" and m.get("tag") == "ASSIGN"
            for m in new_msgs
        ))

    def test_handoff_after_result_does_not_double_enqueue_parent(self):
        """同一份 analysis 交付连续两轮 RESULT + HANDOFF 只叫 PM 一次。"""
        self.plan_id = self.make_plan()
        self.fake([
            "RESULT: @pm 已合入 main 60d4364，请核验并收口 t-105",
            "HANDOFF: @pm 请核验新的 main hash 与三个文件 blob 后收口 t-105",
        ])
        assign = self.assign_to_dev_manager()
        self.assertEqual(
            sum(1 for item in store.load(self.path)["queue"] if item["role"] == "pm"), 1
        )
        # 同一 entity_task 的第二轮再回执：不能再次入队
        runtime.run_role(
            self.path, self.gid, "dev-manager", "请继续回执并收口", assign["id"],
            entity_task_id=self.plan_id,
        )
        self.assertEqual(
            sum(1 for item in store.load(self.path)["queue"] if item["role"] == "pm"), 1
        )

    def test_dispatch_down_and_upward_result_both_handled(self):
        """同一轮既向下 HANDOFF，又向上 RESULT：两边都要生效。"""
        self.plan_id = self.make_plan()
        self.fake(
            "HANDOFF: @frontend 请按评审意见继续处理\n"
            "RESULT: @pm 已评审，请核验并收口 t-105"
        )
        assign = self.assign_to_dev_manager("评审 t-105 并处理下游")
        doc = store.load(self.path)
        roles = [item["role"] for item in doc["queue"]]
        self.assertIn("frontend", roles)
        self.assertIn("pm", roles)

    def test_plain_result_on_implementation_task_does_not_duplicate_review_queue(self):
        """普通实现任务的 RESULT → 评审 走原链路，不应再额外多叫一次上级。"""
        task = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "改接口",
            "owner": "frontend", "leadId": "dev-manager", "teamId": self.team["id"],
            "files": ["src/a.ts"],
        })["task"]
        tasks.update_task(self.path, task["id"], {"status": "running"})
        assign = store.append_message(
            self.path, self.gid, "dev-manager", "frontend", "改接口，做完回 RESULT",
            tag="ASSIGN", system=True,
        )
        self.fake("RESULT: @dev-manager 改完了，单测 3 passed")
        runtime.run_role(
            self.path, self.gid, "frontend", "改接口，做完回 RESULT", assign["id"],
            entity_task_id=task["id"],
        )
        doc = store.load(self.path)
        current = tasks.find_task(doc, task["id"])
        self.assertEqual(current["status"], "review")
        dm_items = [item for item in doc["queue"] if item["role"] == "dev-manager"]
        self.assertEqual(len(dm_items), 1)
        text = dm_items[0]["payload"].get("instruction") or dm_items[0]["payload"].get("text") or ""
        self.assertIn("评审", text)

    def test_unacknowledged_escalation_gets_reminder(self):
        """上级迟迟没有接手：超时后补一次提醒，已接手/已提醒间隔内不重复。"""
        self.plan_id = self.make_plan()
        self.fake("RESULT: @pm 已合入 main 60d4364，请核验并收口 t-105")
        self.assign_to_dev_manager()

        def age_and_clear(doc):
            next(t for t in doc["tasks"] if t["id"] == self.plan_id)["meta"]["escalatedTs"] = 1.0
            doc["queue"] = []
            return None

        store.mutate(self.path, age_and_clear)
        reminded = runtime._escalation_reminders(self.path)
        self.assertEqual(reminded, [self.plan_id])
        doc = store.load(self.path)
        self.assertEqual([item["role"] for item in doc["queue"]], ["pm"])
        meta = tasks.find_task(doc, self.plan_id)["meta"]
        self.assertEqual(meta["escalationReminderCount"], 1)

        # 间隔未到不重复提醒
        runtime._escalation_reminders(self.path)
        self.assertEqual(len(store.load(self.path)["queue"]), 1)
        # 上级跑过一轮后记已接手，后续不再提醒
        runtime._ack_escalations(self.path, self.gid, "pm")
        self.assertTrue(
            tasks.find_task(store.load(self.path), self.plan_id)["meta"]["escalationAcknowledgedTs"]
        )
        store.mutate(self.path, lambda d: (d["queue"].clear(), None)[1])
        runtime._escalation_reminders(self.path)
        self.assertEqual(store.load(self.path)["queue"], [])


if __name__ == "__main__":
    unittest.main()
