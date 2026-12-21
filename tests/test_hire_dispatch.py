"""CTO → HR 的招聘派发：不能走 start_hire 的 BOSS 原话解析，要直接派 HR。"""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

import runtime  # noqa: E402
import store  # noqa: E402


class HireInstruction(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp(prefix="hire-"))
        self.path = tmp / "groups.json"
        ws = tmp / "ws"
        ws.mkdir()
        store.save(self.path, store.default_doc())
        store.create_group(self.path, "人才中心", str(ws), kind="hr", root=str(tmp))
        self.doc = store.load(self.path)

    def test_cto_text_gets_server_matches(self):
        text = "行业internet/岗位短视频策划/技能选题、脚本/职责定选题/验收脚本可执行"
        matches = runtime._hire_matches(self.doc, text)
        self.assertTrue(matches)
        self.assertTrue(all("roleId" in m for m in matches))
        instruction = runtime._hire_instruction(self.doc, text)
        self.assertIn("服务端检索结果", instruction)
        self.assertIn("CTO 的招聘需求", instruction)

    def test_unknown_industry_does_not_crash(self):
        instruction = runtime._hire_instruction(self.doc, "行业不存在的行业/岗位x")
        self.assertIn("CTO 的招聘需求", instruction)
        self.assertIn("CLARIFY", instruction)

    def test_start_hire_parse_fails_for_cto_text(self):
        # 这条文本是 CTO 写的，不是 BOSS 原话；parse_need 认不出来——所以 CTO→HR 不能再走 start_hire
        import talent
        need, missing = talent.parse_need("行业internet/岗位短视频策划/技能选题/职责定选题/验收脚本可执行")
        self.assertEqual(need, {})
        self.assertIn("industry", missing)


if __name__ == "__main__":
    unittest.main()
