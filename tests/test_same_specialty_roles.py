"""同专精多角色：BOSS 要「复制一个现在的后端」时，HR 不必自造专精绕开 ROLE_EXISTS。

回归：
1. 角色 id 仍由 行业-职能-专精 决定；base id 被占用时自动加序号（-2、-3…）。
2. 序号 id 仍合规；-1 / -0 / -01 / -x 这类不算。
3. 待批的卡也占 id：两张同专精的卡先后出，不会撞成同一个 id。
4. 招聘上限、精确重复 id 的保护不变。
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
import runtime  # noqa: E402
import store  # noqa: E402
import talent  # noqa: E402


def new_db(tag="samespec"):
    d = TMP_ROOT / f"tests-tmp-{tag}-{uuid.uuid4().hex[:8]}"
    d.mkdir(parents=True, exist_ok=True)
    path = d / "groups.json"
    store.save(path, store.default_doc())
    return d, path


def member_card(**overrides):
    """第二个 iot 后端：组员卡（写实现），不是组长卡。"""
    card = {
        "name": "物联网后端组员",
        "industry": "iot",
        "family": "backend",
        "specialty": "iot",
        "seniority": "mid",
        "skills": ["Node.js", "Modbus RTU/TCP", "git"],
        "duties": ["按任务卡实现轮询核心", "交付过审 diff 与单测"],
        "cannot": ["不拆任务", "不评审合并", "不改认领文件之外的文件"],
        "quote": "先跑通，再优化。",
        "tools": ["read", "write", "pwsh", "grep"],
    }
    card.update(overrides)
    return card


def lead_card():
    return member_card(
        name="物联网后端组长",
        seniority="senior",
        duties=["评估方案", "拆任务派组员", "评审合并"],
        cannot=["不写实现代码", "不兼任组员"],
        quote="先评审，再合并。",
    )


class SameSpecialtyRoles(unittest.TestCase):
    def setUp(self):
        self.dir, self.path = new_db()
        self.group = store.create_group(
            self.path, "modbus", str(self.dir / "ws"), root=str(self.dir)
        )
        self.gid = self.group["id"]

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def roles(self):
        return store.all_role_cards(store.load(self.path))

    def install(self, card):
        return store.add_hired_role(
            self.path, talent.validate_card(self.roles(), card), self.gid
        )["role"]

    def test_second_same_specialty_gets_ordinal_id(self):
        lead = self.install(lead_card())
        self.assertEqual(lead["id"], "iot-backend-iot")

        second = talent.validate_card(self.roles(), member_card())
        self.assertEqual(second["id"], "iot-backend-iot-2")
        self.assertEqual(second["baseId"], "iot-backend-iot")
        # 分类字段照实保留：检索、团队规则、UI 都还认它是 iot 后端
        self.assertEqual(second["industry"], "iot")
        self.assertEqual(second["family"], "backend")
        self.assertEqual(second["specialty"], "iot")
        self.assertEqual(second["seniority"], "mid")

        installed = store.add_hired_role(self.path, second, self.gid)["role"]
        self.assertEqual(installed["id"], "iot-backend-iot-2")
        doc = store.load(self.path)
        self.assertTrue(store.is_role(doc, "iot-backend-iot"))
        self.assertTrue(store.is_role(doc, "iot-backend-iot-2"))
        self.assertTrue(any(m["role"] == "iot-backend-iot-2" for m in store.find_group(doc, self.gid)["members"]))

    def test_third_takes_smallest_free_ordinal(self):
        self.install(lead_card())
        self.install(member_card())
        third = talent.validate_card(self.roles(), member_card(name="物联网后端组员乙"))
        self.assertEqual(third["id"], "iot-backend-iot-3")

    def test_base_id_free_stays_unsuffixed(self):
        card = talent.validate_card(self.roles(), member_card())
        self.assertEqual(card["id"], "iot-backend-iot")
        self.assertEqual(card["baseId"], "iot-backend-iot")

    def test_id_pattern_accepts_ordinal_only(self):
        for ok in ("iot-backend-iot", "iot-backend-iot-2", "iot-backend-iot-17"):
            self.assertTrue(talent.ID_PATTERN.match(ok), ok)
        for bad in ("iot-backend-iot-1", "iot-backend-iot-0", "iot-backend-iot-01",
                    "iot-backend-iot-x", "iot-backend", "iot-backend-iot-2-3"):
            self.assertFalse(talent.ID_PATTERN.match(bad), bad)

    def test_exact_duplicate_id_still_rejected_on_install(self):
        card = talent.validate_card(self.roles(), member_card())
        store.add_hired_role(self.path, card, self.gid)
        with self.assertRaises(store.StoreError) as ctx:
            store.add_hired_role(self.path, card, self.gid)
        self.assertEqual(ctx.exception.code, "ROLE_EXISTS")

    def test_pending_cards_do_not_collide(self):
        # 组长已入职；HR 先后出两张同专精组员卡（都还没批），id 不能撞
        self.install(lead_card())
        doc = store.load(self.path)
        group = store.find_group(doc, self.gid)
        first = runtime._prepare_hr_result(
            self.path, group, doc, "第一个组员",
            "ROLE_CARD: " + __import__("json").dumps(member_card(), ensure_ascii=False),
            [{"tag": "ROLE_CARD", "to": "cto", "text": ""}],
        )
        self.assertIsNone(first)
        doc = store.load(self.path)
        second = runtime._prepare_hr_result(
            self.path, group, doc, "第二个组员",
            "ROLE_CARD: " + __import__("json").dumps(member_card(name="物联网后端组员乙"), ensure_ascii=False),
            [{"tag": "ROLE_CARD", "to": "cto", "text": ""}],
        )
        self.assertIsNone(second)
        pending = [h["card"]["id"] for h in store.load(self.path)["hires"] if h["state"] == "pending"]
        self.assertEqual(pending, ["iot-backend-iot-2", "iot-backend-iot-3"])

    def test_search_finds_both_roles_of_same_specialty(self):
        self.install(lead_card())
        self.install(member_card())
        matches = talent.search(self.roles(), {"industry": "iot", "family": "backend", "specialty": "iot"})
        ids = {m["roleId"] for m in matches}
        self.assertIn("iot-backend-iot", ids)
        self.assertIn("iot-backend-iot-2", ids)

    def test_search_results_flag_the_lead(self):
        import projects

        lead = self.install(lead_card())
        member = self.install(member_card())
        projects.create_team(self.path, {
            "groupId": self.gid, "kind": "backend", "leadId": lead["id"],
            "members": ["backend", "qa", member["id"]],
            "ownership": {"src/**": "backend", "src/poller.js": member["id"], "tests/**": "qa"},
        })
        matches = runtime._annotate_matches(
            store.load(self.path),
            talent.search(self.roles(), {"industry": "iot", "family": "backend", "specialty": "iot"}),
        )
        flags = {m["roleId"]: m["isLead"] for m in matches}
        self.assertTrue(flags[lead["id"]])
        self.assertFalse(flags[member["id"]])


if __name__ == "__main__":
    unittest.main()
