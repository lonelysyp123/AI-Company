"""m-421 回归：taxonomy 中文下拉（运营/短视频运营、汽车）与中文别名归一。"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
sys.path.insert(0, str(APP))
import talent  # noqa: E402


class TaxonomyLabelTest(unittest.TestCase):
    def test_operations_family_visible_with_chinese_title(self):
        families = talent.taxonomy()["families"]
        self.assertIn("operations", families)
        op = families["operations"]
        self.assertEqual(op["title"], "运营")
        self.assertEqual(op["specialties"].get("shortvideo"), "短视频运营")

    def test_industry_auto_is_chinese(self):
        self.assertEqual(talent.taxonomy()["industries"].get("auto"), "汽车")

    def test_no_hidden_hr_family_in_dropdown(self):
        self.assertNotIn("hr", talent.taxonomy()["families"])

    def test_chinese_card_names_normalize_to_ids(self):
        # HR 角色卡直接写「汽车/运营」，必须能归一成 id，否则 validate_card 必挂。
        self.assertEqual(talent.INDUSTRY_ALIASES.get("汽车"), "auto")
        self.assertEqual(talent.FAMILY_ALIASES.get("运营"), "operations")
        self.assertIn("auto", talent.FAMILY_INDUSTRIES["operations"])

    def test_operations_tool_whitelist_not_empty_request_driven(self):
        # 工具白名单只做字符串校验，operations 未单列时应回退到通用词表而不是 KeyError。
        self.assertIn("operations", talent.FAMILIES)


if __name__ == "__main__":
    unittest.main()
