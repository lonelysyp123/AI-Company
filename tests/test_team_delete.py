"""团队删除 + 文件归属规则（多个底层开发怎么分文件）。"""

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
import store  # noqa: E402
import tasks  # noqa: E402


def new_db(tag="teamdel"):
    d = TMP_ROOT / f"tests-tmp-{tag}-{uuid.uuid4().hex[:8]}"
    d.mkdir(parents=True, exist_ok=True)
    path = d / "groups.json"
    store.save(path, store.default_doc())
    return d, path


class TeamDelete(unittest.TestCase):
    def setUp(self):
        self.dir, self.path = new_db()
        self.ws = self.dir / "ws"
        self.ws.mkdir()
        self.group = store.create_group(self.path, "modbus", str(self.ws), root=str(self.dir))
        self.gid = self.group["id"]
        # 模拟真实配置：组长 iot-backend-iot + 第二个同专精组员 iot-backend-iot-2
        import talent

        def card(name, seniority, duties, cannot, quote):
            return {
                "name": name, "industry": "iot", "family": "backend", "specialty": "iot",
                "seniority": seniority, "skills": ["Node.js"], "duties": duties,
                "cannot": cannot, "quote": quote, "tools": ["read", "write"],
            }

        self.lead = store.add_hired_role(self.path, talent.validate_card(
            store.all_role_cards(store.load(self.path)),
            card("物联网后端组长", "senior", ["拆任务", "评审合并"], ["不写实现代码", "不兼任组员"], "先评审。"),
        ), self.gid)["role"]["id"]
        self.newbie = store.add_hired_role(self.path, talent.validate_card(
            store.all_role_cards(store.load(self.path)),
            card("物联网后端组员", "mid", ["实现", "交付 diff"], ["不拆任务", "不评审"], "先跑通。"),
        ), self.gid)["role"]["id"]
        self.assertEqual(self.lead, "iot-backend-iot")
        self.assertEqual(self.newbie, "iot-backend-iot-2")
        self.team = projects.create_team(self.path, {
            "groupId": self.gid, "kind": "backend", "leadId": self.lead,
            "members": ["backend", "qa", self.newbie],
            "ownership": {
                "src/protocol/**": "backend",
                "src/transport/**": self.newbie,
                "src/poller.js": self.newbie,
                "tests/**": "qa",
            },
        })

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_delete_team_removes_only_the_team(self):
        result = projects.delete_team(self.path, self.team["id"])
        self.assertEqual(result["deleted"], self.team["id"])
        doc = store.load(self.path)
        self.assertEqual(projects.teams_of(doc, self.gid), [])
        # 群成员、工作区不动
        roles = {m["role"] for m in store.find_group(doc, self.gid)["members"]}
        self.assertIn("backend", roles)
        self.assertIn(self.newbie, roles)

    def test_delete_unknown_team_404(self):
        with self.assertRaises(store.StoreError) as ctx:
            projects.delete_team(self.path, "team-99")
        self.assertEqual(ctx.exception.code, "TEAM_NOT_FOUND")

    def test_delete_refuses_while_active_tasks_are_attached(self):
        task = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "轮询",
            "owner": self.newbie, "leadId": self.lead, "teamId": self.team["id"],
            "files": ["src/poller.js"],
        })["task"]
        tasks.update_task(self.path, task["id"], {"status": "queued"})
        with self.assertRaises(store.StoreError) as ctx:
            projects.delete_team(self.path, self.team["id"])
        self.assertEqual(ctx.exception.code, "TEAM_IN_USE")
        # 取消任务后可以删
        tasks.update_task(self.path, task["id"], {"status": "cancelled"})
        projects.delete_team(self.path, self.team["id"])
        self.assertEqual(projects.teams_of(store.load(self.path), self.gid), [])


class OwnershipRules(unittest.TestCase):
    def setUp(self):
        self.dir, self.path = new_db("own")
        self.ws = self.dir / "ws"
        self.ws.mkdir()
        self.group = store.create_group(self.path, "modbus", str(self.ws), root=str(self.dir))
        self.gid = self.group["id"]

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_longest_match_wins(self):
        ownership = {
            "src/**": "backend",
            "src/transport/**": "iot-backend-iot-2",
            "src/poller.js": "iot-backend-iot-2",
        }
        self.assertEqual(tasks.owner_of(ownership, "src/a.js"), "backend")
        self.assertEqual(tasks.owner_of(ownership, "src/transport/tcp.js"), "iot-backend-iot-2")
        self.assertEqual(tasks.owner_of(ownership, "src/poller.js"), "iot-backend-iot-2")
        self.assertIsNone(tasks.owner_of(ownership, "tests/a.test.js"))

    def test_one_path_has_one_owner_and_dirs_inherit(self):
        team = projects.create_team(self.path, {
            "groupId": self.gid, "kind": "backend", "leadId": "backend", "members": ["qa"],
            "ownership": {"src": "backend", "src/transport": "qa", "tests": "qa"},
        })
        doc = store.load(self.path)
        self.assertEqual(store.owner_for_path(doc, self.gid, "src/a.js")[0], "backend")
        self.assertEqual(store.owner_for_path(doc, self.gid, "src/transport/tcp.js")[0], "qa")
        self.assertEqual(store.owner_for_path(doc, self.gid, "tests/a.test.js")[0], "qa")
        # owner 必须是角色 id 字符串
        with self.assertRaises(store.StoreError) as ctx:
            projects.create_team(self.path, {
                "groupId": self.gid, "kind": "backend", "leadId": "backend", "members": ["qa"],
                "ownership": {"src/**": [1]},
            })
        self.assertEqual(ctx.exception.code, "TEAM_OWNERSHIP_INVALID")

    def test_owner_can_be_any_active_role(self):
        projects.create_team(self.path, {
            "groupId": self.gid, "kind": "backend", "leadId": "backend", "members": ["qa"],
            "ownership": {"src/**": "frontend"},
        })
        doc = store.load(self.path)
        self.assertEqual(store.owner_for_path(doc, self.gid, "src/a.js")[0], "frontend")

    def test_task_file_must_belong_to_owner(self):
        team = projects.create_team(self.path, {
            "groupId": self.gid, "kind": "backend", "leadId": "backend", "members": ["qa"],
            "ownership": {"src": "backend", "tests": "qa"},
        })
        (self.ws / "src").mkdir(exist_ok=True)
        (self.ws / "src/pdu.js").write_text("x", encoding="utf-8")
        # 已有文件归 backend，不能派给 qa
        with self.assertRaises(store.StoreError) as ctx:
            tasks.create_task(self.path, {
                "groupId": self.gid, "kind": "implementation", "title": "改协议",
                "owner": "qa", "leadId": "backend", "teamId": team["id"],
                "files": ["src/pdu.js"],
            })
        self.assertEqual(ctx.exception.code, "FILE_OWNED_BY")
        # 已有文件没有归属：等 BOSS 分配
        (self.ws / "docs").mkdir(exist_ok=True)
        (self.ws / "docs/a.md").write_text("x", encoding="utf-8")
        with self.assertRaises(store.StoreError) as ctx2:
            tasks.create_task(self.path, {
                "groupId": self.gid, "kind": "implementation", "title": "改文档",
                "owner": "qa", "leadId": "backend", "teamId": team["id"],
                "files": ["docs/a.md"],
            })
        self.assertEqual(ctx2.exception.code, "TASK_FILE_UNOWNED")

    def test_no_preconfigured_ownership_creator_owns_new_file(self):
        team = projects.create_team(self.path, {
            "groupId": self.gid, "kind": "backend", "leadId": "backend", "members": ["qa"],
        })
        # 没有预配置：新文件由创建者/执行者自动持有
        first = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "改协议",
            "owner": "qa", "leadId": "backend", "teamId": team["id"],
            "files": ["src/pdu.js"], "status": "queued",
        })["task"]
        self.assertEqual(first["owner"], "qa")
        doc = store.load(self.path)
        self.assertEqual(store.owner_for_path(doc, self.gid, "src/pdu.js")[0], "qa")
        with self.assertRaises(store.StoreError) as ctx:
            tasks.create_task(self.path, {
                "groupId": self.gid, "kind": "implementation", "title": "也改协议",
                "owner": "qa", "leadId": "backend", "teamId": team["id"],
                "files": ["src/pdu.js"], "status": "queued",
            })
        self.assertIn(ctx.exception.code, ("TASK_FILE_CONFLICT", "TASK_FILE_CLAIMED"))


if __name__ == "__main__":
    unittest.main()
