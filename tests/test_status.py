"""项目事实快照 + CTO「回答 vs 派活」协议。"""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
sys.path.insert(0, str(APP))

import runtime  # noqa: E402
import status  # noqa: E402
import store  # noqa: E402
import tasks  # noqa: E402


class StatusFacts(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="status-"))
        self.path = self.tmp / "groups.json"
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        (self.ws / "docs" / "company").mkdir(parents=True)
        store.save(self.path, store.default_doc())
        group = store.create_group(self.path, "状态测试", str(self.ws), root=str(self.tmp))
        self.group_id = group["id"]
        tasks.create_task(self.path, {
            "groupId": self.group_id, "kind": "implementation", "title": "改 .gitignore",
            "owner": "backend", "files": ["README.md"], "status": "queued",
        })
        tasks.create_task(self.path, {
            "groupId": self.group_id, "kind": "implementation", "title": "补测试",
            "owner": "qa", "files": ["tests/test_v2.py"], "status": "queued",
        })
        assign = store.append_message(self.path, self.group_id, "cto", "backend",
                                      "任务：改 .gitignore", tag="ASSIGN")
        store.bind_role_session(self.path, self.group_id, "backend", "session-b",
                                "headless", workdir=str(self.ws))
        store.append_message(self.path, self.group_id, "backend", "cto",
                             "RESULT: 已加 .dsh/ 忽略", tag="RESULT",
                             via="session-b", task=assign["id"])
        self.doc = store.load(self.path)

    def test_facts_counts(self):
        data = status.facts(self.doc, self.group_id)
        self.assertEqual(len(data["tasks"]), 2)
        self.assertEqual(data["counts"].get("queued"), 2)
        self.assertEqual(len(data["results"]), 1)

    def test_digest_mentions_progress(self):
        text = status.digest(self.doc, self.group_id)
        self.assertIn("项目：状态测试", text)
        self.assertIn("改 .gitignore", text)
        self.assertIn("补测试", text)
        self.assertIn("最近交付", text)
        self.assertIn("已加 .dsh/ 忽略", text)

    def test_markdown_has_table(self):
        md = status.markdown(self.doc, self.group_id)
        self.assertIn("# 状态测试 · 项目现状", md)
        self.assertIn("| 任务 | 负责人 | 状态 | 认领文件 |", md)
        self.assertIn("改 .gitignore", md)
        self.assertIn("补测试", md)

    def test_refresh_writes_status_file(self):
        path = status.refresh(str(self.ws), self.doc, self.group_id)
        self.assertTrue(path)
        target = Path(path)
        self.assertTrue(target.is_file())
        self.assertIn("项目现状", target.read_text(encoding="utf-8"))
        # 事实没变：再刷一次内容一致
        before = target.read_text(encoding="utf-8")
        status.refresh(str(self.ws), self.doc, self.group_id)
        self.assertEqual(before, target.read_text(encoding="utf-8"))

    def test_pending_decisions_only_unanswered(self):
        store.append_message(self.path, self.group_id, "cto", "user",
                             "CLARIFY: 这个需求现在做吗？", tag="CLARIFY")
        store.append_message(self.path, self.group_id, "user", None, "现在不做")
        store.append_message(self.path, self.group_id, "cto", "user",
                             "ESCALATE: 服务重启，任务中断，等你决定", tag="ESCALATE")
        doc = store.load(self.path)
        data = status.facts(doc, self.group_id)
        self.assertEqual([m["tag"] for m in data["waiting"]], ["ESCALATE"])
        text = status.digest(doc, self.group_id)
        self.assertIn("待 BOSS 拍板：1 项", text)
        self.assertIn("ESCALATE", text)
        md = status.markdown(doc, self.group_id)
        self.assertIn("## 待 BOSS 拍板", md)

    def test_stuck_task_listed(self):
        doc = store.load(self.path)
        task_id = doc["tasks"][0]["id"]
        tasks.update_task(self.path, task_id, {"status": "running"})
        tasks.update_task(self.path, task_id, {"status": "blocked"})
        doc = store.load(self.path)
        data = status.facts(doc, self.group_id)
        self.assertEqual([t["id"] for t in data["stuck"]], [task_id])
        self.assertIn("卡住", status.markdown(doc, self.group_id))

    def test_old_decision_closed_by_later_result(self):
        store.append_message(self.path, self.group_id, "cto", "user",
                             "CLARIFY: 要不要做 A？", tag="CLARIFY")
        store.append_message(self.path, self.group_id, "cto", "user",
                             "RESULT: A 已经做完了", tag="RESULT")
        doc = store.load(self.path)
        self.assertEqual(status.facts(doc, self.group_id)["waiting"], [])


class CtoAnswerProtocol(unittest.TestCase):
    def test_instruction_has_answer_and_facts(self):
        text = runtime.cto_instruction("项目现在什么进度？", 1, 3, "项目：EMS\n- t-1 改 .gitignore")
        self.assertIn("ANSWER:", text)
        self.assertIn("禁止 ASSIGN/PLAN/HIRE", text)
        self.assertIn("项目事实", text)
        self.assertIn("t-1 改 .gitignore", text)
        self.assertIn("问进度", text)

    def test_parse_answer_segment(self):
        segments = runtime._parse_segments("ANSWER: EMS 现在有 2 个任务在排队，0 个在跑。")
        self.assertEqual(segments[0]["tag"], "ANSWER")
        self.assertIn("2 个任务", segments[0]["text"])

    def test_answer_tag_is_accepted_by_store(self):
        self.assertIn("ANSWER", store.TAGS)


if __name__ == "__main__":
    unittest.main()
