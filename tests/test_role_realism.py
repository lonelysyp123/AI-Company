"""角色描述贴合实际：能力归一化、HR 写卡口径、角色说明 Markdown 生成。"""

from __future__ import annotations

import shutil
import sys
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
sys.path.insert(0, str(APP))
sys.path.insert(0, str(ROOT))

import role_docs  # noqa: E402
import store  # noqa: E402
import talent  # noqa: E402
import optimize_roles  # noqa: E402


def _card(**overrides):
    card = {
        "name": "数据运营专员",
        "title": "数据运营 · 周报与看板",
        "industry": "internet",
        "family": "operations",
        "specialty": "shortvideo",
        "seniority": "mid",
        "skills": ["数据复盘", "周报撰写"],
        "duties": ["整理每周内容数据并输出复盘周报", "维护选题与排期表"],
        "can": ["用表格整理数据并写复盘", "输出选题与排期"],
        "cannot": ["不实际操作拍摄剪辑软件", "不登录平台发布", "不承诺涨粉数据"],
        "quote": "先看数据，再改选题。",
        "tools": ["read", "write", "xlsx"],
    }
    card.update(overrides)
    return card


class CardGrounding(unittest.TestCase):
    def setUp(self):
        self.dir = ROOT / "data" / f"tests-tmp-roles-{uuid.uuid4().hex[:8]}"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "groups.json"
        store.save(self.path, store.default_doc())

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_present_card_fills_legacy_blank_fields(self):
        legacy = {
            "id": "legacy-ops-role",
            "name": "历史运营角色",
            "industry": "internet", "family": "operations", "specialty": "shortvideo",
            "duties": ["剪辑成片", "做封面"], "cannot": ["不代出镜", "不承诺数据"],
            "tools": [], "origin": "hired",
        }
        shown = talent.present_card(legacy)
        self.assertEqual(shown["title"], "历史运营角色")
        self.assertEqual(shown["tools"], list(talent.FAMILY_TOOLS["operations"]))
        self.assertIn("写文件（文档 / 代码）", shown["can"])
        self.assertNotIn("title", legacy, "归一化不应改写原始角色卡")
        self.assertEqual(legacy["tools"], [])

    def test_present_card_canonicalizes_old_tool_spellings(self):
        old = {
            "name": "质量经理", "family": "qa", "origin": "hired", "can": [],
            "tools": ["read", "write(tests)", "pwsh(test)", "read_image", "write"],
        }
        shown = talent.present_card(old)
        self.assertEqual(shown["tools"], ["read", "write", "pwsh", "read_image"])
        self.assertTrue(all(t in talent.TOOL_LABELS for t in shown["tools"]))
        self.assertTrue(shown["can"])

    def test_validate_card_requires_real_tools_and_backfills_title_can(self):
        roles = store.all_role_cards(store.default_doc())
        bare = _card(title="", can=[], tools=["read", "write(tests)"])
        accepted = talent.validate_card(roles, bare)
        self.assertEqual(accepted["title"], "数据运营专员")
        self.assertEqual(accepted["tools"], ["read", "write"])
        self.assertIn("读文件与资料", accepted["can"])
        self.assertIn("写文件（文档 / 代码）", accepted["can"])

        for bad_tools in ([], ["figma"], ["git push"], ["pwsh"]):
            with self.subTest(tools=bad_tools):
                with self.assertRaises(store.StoreError) as ctx:
                    talent.validate_card(roles, _card(tools=bad_tools))
                self.assertEqual(ctx.exception.code, "TOOLS_FORBIDDEN")

        explicit = talent.validate_card(roles, _card())
        self.assertEqual(explicit["title"], "数据运营 · 周报与看板")
        self.assertEqual(explicit["can"], _card()["can"])

    def test_builtin_cards_only_list_real_tool_names(self):
        for role_id, card in store.ROLE_CARDS.items():
            for tool in card.get("tools") or []:
                self.assertIn(tool, talent.TOOL_LABELS, f"{role_id} 的工具名不真实：{tool}")
        shown = store.all_role_cards(store.default_doc())
        self.assertIn("write", shown["pm"]["tools"])
        self.assertIn("docx", shown["pm"]["tools"])
        self.assertIn("写 docs/", shown["pm"]["can"])
        for role_id in ("cto", "pm", "dev-manager", "backend", "frontend", "electrical", "qa", "hr"):
            self.assertTrue(shown[role_id]["tools"], f"{role_id} 的工具列表不能为空")

    def test_hr_prompt_carries_realism_rules_and_new_fields(self):
        source = (APP / "runtime.py").read_text(encoding="utf-8")
        self.assertIn("talent.ROLE_CARD_RULES", source)
        self.assertIn("name / title / industry / family / specialty / seniority", source)
        for phrase in ("出镜、拍摄", "剪映/PR", "tools 至少登记 1 个", "title"):
            self.assertIn(phrase, talent.ROLE_CARD_RULES)


class RoleDocs(unittest.TestCase):
    def setUp(self):
        self.dir = ROOT / "data" / f"tests-tmp-roledocs-{uuid.uuid4().hex[:8]}"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "groups.json"
        store.save(self.path, store.default_doc())
        self.group = store.create_group(
            self.path, "测试项目", str(self.dir / "ws"), root=str(self.dir)
        )

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _install(self, **overrides):
        doc = store.load(self.path)
        card = talent.validate_card(store.all_role_cards(doc), _card(**overrides))
        store.add_hired_role(self.path, card, self.group["id"])
        return card["id"]

    def test_markdown_comes_from_real_card_and_org(self):
        role_id = self._install()
        doc = store.load(self.path)
        document = role_docs.role_document(doc, role_id)
        md = document["markdown"]
        self.assertEqual(document["filename"], "角色说明-数据运营专员.md")
        self.assertIn("# 数据运营专员", md)
        self.assertIn("数据运营 · 周报与看板", md)
        self.assertIn("互联网行业 · 运营 · 短视频运营 · 中级", md)
        self.assertIn("`xlsx`", md)
        self.assertIn("产出 Excel 表格", md)
        self.assertIn("不实际操作拍摄剪辑软件", md)
        self.assertIn("测试项目", md)
        self.assertIn("研发经理", md)  # 汇报线取自 hierarchy，不是硬编码
        self.assertNotIn("None", md)
        self.assertNotIn("—（", md)

    def test_missing_role_is_a_clear_error(self):
        doc = store.load(self.path)
        with self.assertRaises(store.StoreError) as ctx:
            role_docs.role_document(doc, "ghost-role")
        self.assertEqual(ctx.exception.status, 404)

    def test_export_all_writes_index_and_is_stable(self):
        role_id = self._install()
        doc = store.load(self.path)
        out = self.dir / "docs" / "roles"
        written = role_docs.export_all(doc, out)
        ids = [row["roleId"] for row in written]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertIn(role_id, ids)
        self.assertIn("cto", ids)
        self.assertNotIn("user", ids)
        self.assertTrue((out / "README.md").is_file())
        for row in written:
            self.assertTrue((out / row["filename"]).is_file(), row)
        first = {row["filename"]: (out / row["filename"]).read_bytes() for row in written}
        again = role_docs.export_all(doc, out)
        self.assertEqual([r["filename"] for r in again], [r["filename"] for r in written])
        for name, body in first.items():
            self.assertEqual((out / name).read_bytes(), body, f"{name} 重新生成内容不稳定")

    def test_optimizer_updates_are_idempotent_and_drop_fake_skills(self):
        doc = store.load(self.path)
        doc["roles"]["internet-operations-shortvideo-2"] = {
            "name": "短视频剪辑", "industry": "internet", "family": "operations",
            "specialty": "shortvideo", "seniority": "mid",
            "skills": ["剪映", "PR"], "duties": ["剪出成片", "制作封面"],
            "cannot": ["不代出镜", "不承诺数据"], "quote": "剪掉废话。",
            "tools": [], "can": [], "origin": "hired", "active": True,
        }
        first = optimize_roles.apply_updates(doc)
        self.assertIn("internet-operations-shortvideo-2", [r for r, _ in first])
        card = doc["roles"]["internet-operations-shortvideo-2"]
        self.assertEqual(card["name"], "短视频剪辑指导")
        self.assertNotIn("剪映", card["skills"])
        self.assertNotIn("PR", card["skills"])
        self.assertTrue(card["tools"])
        self.assertTrue(card["can"])
        self.assertTrue(card["title"])
        self.assertIn("不实际操作剪映/PR 等软件渲染或导出成片", card["cannot"])
        second = optimize_roles.apply_updates(doc)
        self.assertEqual(second, [], "重复运行不应再改任何字段")


if __name__ == "__main__":
    unittest.main()
