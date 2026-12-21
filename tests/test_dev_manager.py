"""研发经理角色：组织架构（CTO→PM→研发经理→开发组）与合并决策归属。"""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

import hierarchy  # noqa: E402
import projects  # noqa: E402
import runtime  # noqa: E402
import store  # noqa: E402


class TaskJson(unittest.TestCase):
    def test_long_task_json_is_not_truncated(self):
        import json
        payload = {
            "owner": "frontend",
            "title": "合并 dev/frontend 到基线并同卡完成 A3-02 自检",
            "files": ["ui/ModbusTool/MainWindow.xaml.cs"],
            "acceptance": [{"text": "验收项 " + "很长" * 600}],
            "priority": 2,
        }
        line = "TASK: " + json.dumps(payload, ensure_ascii=False)
        self.assertGreater(len(line), 900)
        segments = runtime._parse_segments(line)
        self.assertEqual(segments[0]["tag"], "TASK")
        self.assertEqual(json.loads(segments[0]["text"])["owner"], "frontend")

    def test_truncated_json_is_not_salvaged_from_inner_array(self):
        with self.assertRaises(ValueError):
            runtime._json_payload('{"owner":"frontend","files":["a","b"],"acceptance":[{"text":"x')


class DevManager(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="devmgr-"))
        self.path = self.tmp / "groups.json"
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        store.save(self.path, store.default_doc())
        g = store.create_group(self.path, "研发项目", str(self.ws), root=str(self.tmp))
        self.gid = g["id"]
        self.doc = store.load(self.path)

    def test_default_group_has_dev_manager(self):
        members = [m["role"] for m in store.find_group(self.doc, self.gid)["members"]]
        self.assertIn("dev-manager", members)
        self.assertIn("dev-manager", store.ROLE_CARDS)

    def test_chain_of_command(self):
        self.assertEqual(hierarchy.parent_of(self.doc, self.gid, "dev-manager"), "pm")
        self.assertEqual(hierarchy.parent_of(self.doc, self.gid, "backend"), "dev-manager")
        self.assertEqual(hierarchy.parent_of(self.doc, self.gid, "frontend"), "dev-manager")
        self.assertEqual(hierarchy.parent_of(self.doc, self.gid, "electrical"), "dev-manager")
        self.assertEqual(hierarchy.parent_of(self.doc, self.gid, "qa"), "pm")
        self.assertTrue(hierarchy.is_direct(self.doc, self.gid, "pm", "dev-manager"))
        self.assertTrue(hierarchy.is_direct(self.doc, self.gid, "dev-manager", "backend"))
        self.assertFalse(hierarchy.is_direct(self.doc, self.gid, "pm", "backend"))
        self.assertEqual(hierarchy.resolve_target(self.doc, self.gid, "研发经理"), "dev-manager")

    def test_pm_no_longer_assigns_dev_directly(self):
        pm_prompt = runtime._prompt(store.find_group(self.doc, self.gid), "pm", "写 PRD", None, self.doc)
        self.assertIn("研发经理", pm_prompt)
        self.assertIn("dev-manager", pm_prompt)

    def test_dev_manager_prompt_owns_tasks_review_merge(self):
        group = store.find_group(self.doc, self.gid)
        prompt = runtime._prompt(group, "dev-manager", "拆任务", None, self.doc)
        self.assertIn("研发经理", prompt)
        self.assertIn("TASK", prompt)
        self.assertIn("合并", prompt)
        self.assertIn("评审", prompt)

    def test_dev_manager_is_team_lead_for_merge(self):
        team = projects.create_team(self.path, {
            "groupId": self.gid, "kind": "fullstack", "leadId": "dev-manager",
            "members": ["backend", "frontend", "electrical"],
        })
        doc = store.load(self.path)
        self.assertEqual(runtime._lead_team(doc, self.gid, "dev-manager")["id"], team["id"])
        self.assertTrue(hierarchy.is_lead(doc, self.gid, "dev-manager"))
        self.assertFalse(hierarchy.is_lead(doc, self.gid, "backend"))


if __name__ == "__main__":
    unittest.main()
