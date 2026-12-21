"""m-447 回归：CTO 跨群派工的群目标解析。"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
sys.path.insert(0, str(APP))
import runtime  # noqa: E402


class ParseGroupTargetTest(unittest.TestCase):
    def test_title_form(self):
        text = "ASSIGN @backend 群:开发群 任务：修接口；验收：单测过"
        self.assertEqual(runtime.parse_group_target(text), "开发群")

    def test_id_form_equals(self):
        self.assertEqual(runtime.parse_group_target("ASSIGN @qa 群=g-123 任务：复测"), "g-123")

    def test_plain_assign_has_no_target(self):
        self.assertIsNone(runtime.parse_group_target("ASSIGN @backend 任务：改接口"))

    def test_empty_text(self):
        self.assertIsNone(runtime.parse_group_target(""))

    def test_target_does_not_swallow_punctuation(self):
        text = "ASSIGN @pm 群:产品群，任务：写 PRD"
        self.assertEqual(runtime.parse_group_target(text), "产品群")


if __name__ == "__main__":
    unittest.main()
