"""建群勾选角色 + 群成员拉人/踢人。"""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

import store  # noqa: E402


class Members(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="members-"))
        self.path = self.tmp / "groups.json"
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        store.save(self.path, store.default_doc())
        self.group = store.create_group(
            self.path, "成员测试", str(self.ws), root=str(self.tmp),
            roles=["backend", "qa"],
        )
        self.gid = self.group["id"]

    def roles(self):
        doc = store.load(self.path)
        return [m["role"] for m in store.find_group(doc, self.gid)["members"]]

    def test_create_with_checked_roles(self):
        self.assertEqual(self.roles(), ["user", "cto", "backend", "qa"])

    def test_create_ignores_unknown_and_duplicate(self):
        g = store.create_group(
            self.path, "再建一个", str(self.ws), root=str(self.tmp),
            roles=["backend", "backend", "not-a-role"],
        )
        doc = store.load(self.path)
        members = [m["role"] for m in store.find_group(doc, g["id"])["members"]]
        self.assertEqual(members, ["user", "cto", "backend"])

    def test_default_members_unchanged(self):
        g = store.create_group(self.path, "默认群", str(self.ws), root=str(self.tmp))
        doc = store.load(self.path)
        members = [m["role"] for m in store.find_group(doc, g["id"])["members"]]
        self.assertEqual(len(members), len(store.ROLES))
        self.assertIn("pm", members)
        self.assertIn("dev-manager", members)

    def test_add_member(self):
        store.add_member(self.path, self.gid, "frontend")
        self.assertEqual(self.roles(), ["user", "cto", "backend", "qa", "frontend"])

    def test_add_duplicate_rejected(self):
        with self.assertRaises(store.StoreError) as ctx:
            store.add_member(self.path, self.gid, "qa")
        self.assertEqual(ctx.exception.code, "ALREADY_MEMBER")

    def test_add_unknown_rejected(self):
        with self.assertRaises(store.StoreError) as ctx:
            store.add_member(self.path, self.gid, "nobody")
        self.assertEqual(ctx.exception.code, "ROLE_NOT_FOUND")

    def test_remove_member(self):
        store.remove_member(self.path, self.gid, "qa")
        self.assertEqual(self.roles(), ["user", "cto", "backend"])

    def test_boss_and_cto_protected(self):
        for role in ("user", "cto"):
            with self.assertRaises(store.StoreError) as ctx:
                store.remove_member(self.path, self.gid, role)
            self.assertEqual(ctx.exception.code, "MEMBER_PROTECTED")

    def test_busy_member_not_removable(self):
        store.set_member_state(self.path, self.gid, "qa", "working", "测试任务")
        with self.assertRaises(store.StoreError) as ctx:
            store.remove_member(self.path, self.gid, "qa")
        self.assertEqual(ctx.exception.code, "MEMBER_BUSY")
        store.set_member_state(self.path, self.gid, "qa", "idle", None)
        store.remove_member(self.path, self.gid, "qa")
        self.assertNotIn("qa", self.roles())

    def test_member_with_open_task_not_removable(self):
        import tasks

        tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "改文件",
            "owner": "qa", "files": ["README.md"], "status": "queued",
        })
        with self.assertRaises(store.StoreError) as ctx:
            store.remove_member(self.path, self.gid, "qa")
        self.assertEqual(ctx.exception.code, "MEMBER_HAS_TASKS")


if __name__ == "__main__":
    unittest.main()
