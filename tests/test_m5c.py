"""M5.3 回归：评审、合并请求、令牌、受控提交、范围校验。"""

import json
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import unittest

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
TMP_ROOT = ROOT / "data"
sys.path.insert(0, str(APP))
import merge  # noqa: E402
import server  # noqa: E402
import store  # noqa: E402
import tasks  # noqa: E402


def new_db(tag="m5c"):
    d = TMP_ROOT / f"tests-tmp-{tag}-{uuid.uuid4().hex[:8]}"
    d.mkdir(parents=True, exist_ok=True)
    path = d / "groups.json"
    store.save(path, store.default_doc())
    return d, path


def git(ws: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=ws, capture_output=True, text=True, timeout=30
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc.stdout


def make_repo(base: Path) -> Path:
    ws = base / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    git(ws, "init", "-q")
    (ws / "src").mkdir(exist_ok=True)
    (ws / "src" / "a.ts").write_text("export const a = 1;\n", encoding="utf-8")
    (ws / "src" / "b.ts").write_text("export const b = 1;\n", encoding="utf-8")
    git(ws, "add", ".")
    git(ws, "-c", "user.name=Test", "-c", "user.email=test@example.com",
        "commit", "-q", "-m", "base")
    return ws


class MergeFlow(unittest.TestCase):
    def setUp(self):
        self.dir, self.path = new_db()
        self.ws = make_repo(self.dir)
        self.group = store.create_group(self.path, "项目", str(self.ws), root=str(self.dir))
        self.gid = self.group["id"]
        self.team = self.make_team()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def make_team(self):
        import projects
        return projects.create_team(self.path, {
            "groupId": self.gid, "kind": "backend", "leadId": "pm",
            "members": ["backend"], "ownership": {"src/**": "backend"},
        })

    def make_task(self, files=None):
        return tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "改接口",
            "owner": "backend", "teamId": self.team["id"],
            "files": files or ["src/a.ts"],
        })["task"]

    def to_qa(self, task, review_by="pm"):
        for status in ("running", "review"):
            tasks.update_task(self.path, task["id"], {"status": status})
        tasks.review_task(self.path, task["id"], "pass", by=review_by)
        return tasks.find_task(store.load(self.path), task["id"])

    def test_review_requires_lead_and_review_status(self):
        task = self.make_task()
        with self.assertRaises(store.StoreError) as ctx:
            tasks.review_task(self.path, task["id"], "pass", by="pm")
        self.assertEqual(ctx.exception.code, "REVIEW_NOT_READY")

        tasks.update_task(self.path, task["id"], {"status": "running"})
        tasks.update_task(self.path, task["id"], {"status": "review"})
        with self.assertRaises(store.StoreError) as ctx2:
            tasks.review_task(self.path, task["id"], "pass", by="backend")
        self.assertEqual(ctx2.exception.code, "REVIEW_NOT_LEAD")

        result = tasks.review_task(self.path, task["id"], "changes", ["缺测试"], by="pm")
        self.assertEqual(result["task"]["status"], "running")
        self.assertEqual(result["task"]["rework"], 1)

        tasks.update_task(self.path, task["id"], {"status": "review"})
        passed = tasks.review_task(self.path, task["id"], "pass", by="pm")["task"]
        self.assertEqual(passed["status"], "qa")
        self.assertEqual(passed["review"]["decision"], "pass")

    def test_merge_request_requires_qa_and_git(self):
        task = self.make_task()
        with self.assertRaises(store.StoreError) as ctx:
            merge.request_merge(self.path, task["id"], {})
        self.assertEqual(ctx.exception.code, "MERGE_NOT_READY")

        qa_task = self.to_qa(task)
        with self.assertRaises(store.StoreError) as ctx2:
            merge.request_merge(self.path, qa_task["id"], {})
        self.assertEqual(ctx2.exception.code, "MERGE_EMPTY_DIFF")

        (self.ws / "src" / "a.ts").write_text("export const a = 2;\n", encoding="utf-8")
        result = merge.request_merge(self.path, qa_task["id"], {"risk": "low"})
        self.assertEqual(result["task"]["status"], "merge")
        self.assertEqual(result["task"]["merge"]["state"], "requested")
        self.assertTrue(result["request"]["diffHash"].startswith("sha256:"))

        plain = self.dir / "plain"
        plain.mkdir()
        gid = store.create_group(self.path, "非 git", str(plain), root=str(self.dir))["id"]
        plain_task = tasks.create_task(self.path, {
            "groupId": gid, "kind": "implementation", "title": "x",
            "owner": "backend", "files": ["src/a.ts"],
        })["task"]
        for status in ("running", "review"):
            tasks.update_task(self.path, plain_task["id"], {"status": status})
        tasks.review_task(self.path, plain_task["id"], "pass", by="pm")
        (plain / "src").mkdir()
        (plain / "src" / "a.ts").write_text("x", encoding="utf-8")
        with self.assertRaises(store.StoreError) as ctx3:
            merge.request_merge(self.path, plain_task["id"], {})
        self.assertEqual(ctx3.exception.code, "WORKSPACE_NOT_GIT")

    def test_approve_and_reject(self):
        qa_task = self.to_qa(self.make_task())
        (self.ws / "src" / "a.ts").write_text("export const a = 3;\n", encoding="utf-8")
        merge.request_merge(self.path, qa_task["id"], {})

        approved = merge.approve_merge(self.path, qa_task["id"], True)
        self.assertEqual(approved["task"]["merge"]["state"], "approved")
        self.assertTrue(approved["token"])
        self.assertEqual(approved["task"]["merge"]["tokenId"], "mt-1")

        doc = store.load(self.path)
        self.assertEqual(len(doc["mergeTokens"]), 1)
        self.assertFalse(doc["mergeTokens"][0]["usedAt"])

    def test_reject_returns_to_running(self):
        qa_task = self.to_qa(self.make_task())
        (self.ws / "src" / "a.ts").write_text("export const a = 4;\n", encoding="utf-8")
        merge.request_merge(self.path, qa_task["id"], {})
        rejected = merge.approve_merge(self.path, qa_task["id"], False, "范围太大")
        self.assertEqual(rejected["task"]["status"], "running")
        self.assertEqual(rejected["task"]["merge"]["state"], "rejected")
        self.assertEqual(rejected["task"]["rework"], 1)

    def test_execute_commits_only_claimed_files(self):
        qa_task = self.to_qa(self.make_task())
        (self.ws / "src" / "a.ts").write_text("export const a = 5;\n", encoding="utf-8")
        (self.ws / "src" / "b.ts").write_text("export const b = 5;\n", encoding="utf-8")
        merge.request_merge(self.path, qa_task["id"], {})
        approved = merge.approve_merge(self.path, qa_task["id"], True)

        result = merge.execute_merge(self.path, approved["token"])
        self.assertTrue(result["sha"])
        self.assertEqual(result["files"], ["src/a.ts"])

        names = git(self.ws, "show", "--pretty=format:", "--name-only", result["sha"])
        committed = [line for line in names.splitlines() if line.strip()]
        self.assertEqual(committed, ["src/a.ts"])

        status = git(self.ws, "status", "--porcelain")
        self.assertIn("src/b.ts", status)

        task = tasks.find_task(store.load(self.path), qa_task["id"])
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["merge"]["state"], "merged")

        with self.assertRaises(store.StoreError) as ctx:
            merge.execute_merge(self.path, approved["token"])
        self.assertEqual(ctx.exception.code, "MERGE_TOKEN_USED")

    def test_stale_and_expired_tokens(self):
        qa_task = self.to_qa(self.make_task())
        (self.ws / "src" / "a.ts").write_text("export const a = 6;\n", encoding="utf-8")
        merge.request_merge(self.path, qa_task["id"], {})
        approved = merge.approve_merge(self.path, qa_task["id"], True)

        (self.ws / "src" / "a.ts").write_text("export const a = 7;\n", encoding="utf-8")
        with self.assertRaises(store.StoreError) as ctx:
            merge.execute_merge(self.path, approved["token"])
        self.assertEqual(ctx.exception.code, "MERGE_STALE")

        def expire(doc):
            doc["mergeTokens"][0]["expiresAt"] = 0

        store.mutate(self.path, expire)
        with self.assertRaises(store.StoreError) as ctx2:
            merge.execute_merge(self.path, approved["token"])
        self.assertIn(ctx2.exception.code, ("MERGE_TOKEN_EXPIRED", "MERGE_STALE"))


class MergeHttp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir, cls.path = new_db("http")
        cls.ws = make_repo(cls.dir)
        cls.group = store.create_group(cls.path, "项目", str(cls.ws), root=str(cls.dir))
        cls.httpd = server.Server(("127.0.0.1", 0), cls.path, str(ROOT.parent), False)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        shutil.rmtree(cls.dir, ignore_errors=True)

    def http(self, method, endpoint, body=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{endpoint}", data,
            {"Content-Type": "application/json"}, method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as res:
                return res.status, json.loads(res.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_merge_endpoints(self):
        gid = self.group["id"]
        status, created = self.http("POST", "/api/tasks", {
            "groupId": gid, "kind": "implementation", "title": "HTTP 合并",
            "owner": "backend", "files": ["src/a.ts"],
        })
        self.assertEqual(status, 200, created)
        task_id = created["task"]["id"]
        for target in ("running", "review"):
            status, _ = self.http("PATCH", f"/api/tasks/{task_id}", {"status": target})
            self.assertEqual(status, 200)

        status, reviewed = self.http("POST", "/api/tasks/review", {
            "taskId": task_id, "decision": "pass", "by": "pm",
        })
        self.assertEqual(status, 200, reviewed)
        self.assertEqual(reviewed["task"]["status"], "qa")

        (self.ws / "src" / "a.ts").write_text("export const a = 20;\n", encoding="utf-8")
        status, requested = self.http("POST", "/api/tasks/merge-request",
                                     {"taskId": task_id, "risk": "low"})
        self.assertEqual(status, 200, requested)

        status, approved = self.http("POST", "/api/tasks/merge/approve",
                                    {"taskId": task_id, "approve": True})
        self.assertEqual(status, 200, approved)
        self.assertTrue(approved["token"])

        status, merged = self.http("POST", "/api/merge/execute", {"token": approved["token"]})
        self.assertEqual(status, 200, merged)
        self.assertTrue(merged["sha"])


class MergeUiContract(unittest.TestCase):
    def test_merge_controls_contract(self):
        src = (APP / "app.js").read_text(encoding="utf-8")
        server_src = (APP / "server.py").read_text(encoding="utf-8")
        for text in ("mergeRequest", "mergeApprove", "/api/tasks/merge-request",
                     "/api/tasks/merge/approve", "merge_task.py"):
            self.assertIn(text, src + server_src)
        self.assertIn("/api/merge/execute", server_src)


if __name__ == "__main__":
    unittest.main()
