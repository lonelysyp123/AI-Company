"""M5.1 回归：任务实体、状态机、文件认领、API 与任务板契约。"""

import json
import shutil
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
import server  # noqa: E402
import store  # noqa: E402
import tasks  # noqa: E402


def new_db(tag="m5"):
    d = TMP_ROOT / f"tests-tmp-{tag}-{uuid.uuid4().hex[:8]}"
    d.mkdir(parents=True, exist_ok=True)
    path = d / "groups.json"
    store.save(path, store.default_doc())
    return d, path


class TaskEntity(unittest.TestCase):
    def setUp(self):
        self.dir, self.path = new_db()
        self.group = store.create_group(self.path, "项目", str(self.dir / "ws"), root=str(self.dir))
        self.gid = self.group["id"]

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def make(self, **overrides):
        payload = {
            "groupId": self.gid,
            "kind": "implementation",
            "title": "设备接入接口",
            "owner": "backend",
            "files": ["src/api/device.ts"],
        }
        payload.update(overrides)
        return tasks.create_task(self.path, payload)["task"]

    def test_create_defaults_and_view(self):
        task = self.make()
        self.assertEqual(task["id"], "t-1")
        self.assertEqual(task["status"], "queued")
        self.assertEqual(task["priority"], 2)
        self.assertEqual(task["budget"]["requests"], 40)
        self.assertEqual(task["fileCount"], 1)
        self.assertEqual(task["acceptance"], [])
        self.assertEqual(task["merge"]["state"], "none")

    def test_file_validation_cap_and_warning(self):
        with self.assertRaises(store.StoreError) as ctx:
            self.make(files=["src/**/*.ts"])
        self.assertEqual(ctx.exception.code, "TASK_FILES_GLOB")
        with self.assertRaises(store.StoreError) as ctx2:
            self.make(files=["C:/abs/file.ts"])
        self.assertEqual(ctx2.exception.code, "TASK_FILES_ABSOLUTE")
        with self.assertRaises(store.StoreError) as ctx3:
            self.make(files=[f"src/f{i}.ts" for i in range(31)])
        self.assertEqual(ctx3.exception.code, "TASK_TOO_MANY_FILES")

        result = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "多文件",
            "owner": "backend", "files": [f"src/f{i}.ts" for i in range(21)],
        })
        self.assertEqual(len(result["warnings"]), 1)

    def test_owner_and_files_required(self):
        with self.assertRaises(store.StoreError) as ctx:
            self.make(owner="")
        self.assertEqual(ctx.exception.code, "TASK_OWNER_REQUIRED")
        with self.assertRaises(store.StoreError) as ctx2:
            self.make(owner="cto")
        self.assertEqual(ctx2.exception.code, "TASK_OWNER_INVALID")
        with self.assertRaises(store.StoreError) as ctx3:
            self.make(owner="ghost")
        self.assertEqual(ctx3.exception.code, "TASK_OWNER_INVALID")
        with self.assertRaises(store.StoreError) as ctx4:
            self.make(files=[])
        self.assertEqual(ctx4.exception.code, "TASK_FILES_REQUIRED")

    def test_claim_overlap_and_release(self):
        first = self.make(files=["src/api/device.ts"])
        with self.assertRaises(store.StoreError) as ctx:
            self.make(title="另一个", files=["src/api/device.ts"])
        self.assertEqual(ctx.exception.code, "TASK_FILE_CLAIMED")

        second = self.make(title="别的文件", files=["src/api/other.ts"])
        self.assertNotEqual(first["id"], second["id"])

        for status in ("running", "review", "qa", "merge", "done"):
            tasks.update_task(self.path, first["id"], {"status": status})
        again = self.make(title="接手", files=["src/api/device.ts"])
        self.assertEqual(again["title"], "接手")

    def test_transitions_and_terminal(self):
        task = self.make()
        with self.assertRaises(store.StoreError) as ctx:
            tasks.update_task(self.path, task["id"], {"status": "done"})
        self.assertEqual(ctx.exception.code, "TASK_TRANSITION_INVALID")

        for status in ("running", "review", "qa", "merge", "done"):
            task = tasks.update_task(self.path, task["id"], {"status": status})["task"]
            self.assertEqual(task["status"], status)

    def test_dependency_blocks_running(self):
        first = self.make(title="前置", files=["src/a.ts"])
        second = self.make(title="后续", files=["src/b.ts"], dependsOn=[first["id"]])
        with self.assertRaises(store.StoreError) as ctx:
            tasks.update_task(self.path, second["id"], {"status": "running"})
        self.assertEqual(ctx.exception.code, "TASK_DEPENDENCY_BLOCKED")

        for status in ("running", "review", "qa", "merge", "done"):
            tasks.update_task(self.path, first["id"], {"status": status})
        done = tasks.update_task(self.path, second["id"], {"status": "running"})
        self.assertEqual(done["task"]["status"], "running")

    def test_patch_files_conflict(self):
        self.make(title="A", files=["src/a.ts"])
        second = self.make(title="B", files=["src/b.ts"])
        with self.assertRaises(store.StoreError) as ctx:
            tasks.update_task(self.path, second["id"], {"files": ["src/a.ts"]})
        self.assertEqual(ctx.exception.code, "TASK_FILE_CLAIMED")

    def test_pause_carries_reason(self):
        task = self.make()
        paused = tasks.update_task(self.path, task["id"], {
            "status": "paused",
            "pause": {"code": "MANUAL_PAUSE", "message": "BOSS 让先停"},
        })["task"]
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(paused["pause"]["code"], "MANUAL_PAUSE")
        resumed = tasks.update_task(self.path, task["id"], {"status": "running"})["task"]
        self.assertIsNone(resumed["pause"])


class TaskHttp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir, cls.path = new_db("http")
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
            with urllib.request.urlopen(req, timeout=8) as res:
                return res.status, json.loads(res.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_task_crud_and_state(self):
        status, group = self.http("POST", "/api/groups", {
            "title": "任务 HTTP", "workspace": str(self.dir / "ws-http"), "kind": "project",
        })
        self.assertEqual(status, 200)
        gid = group["group"]["id"]

        status, created = self.http("POST", "/api/tasks", {
            "groupId": gid, "kind": "implementation", "title": "登录接口",
            "owner": "backend", "files": ["src/login.ts"],
            "acceptance": [{"text": "返回 200", "type": "auto", "check": "pytest"}],
        })
        self.assertEqual(status, 200, created)
        task = created["task"]
        self.assertEqual(task["fileCount"], 1)

        status, listing = self.http("GET", f"/api/tasks?groupId={gid}")
        self.assertEqual(status, 200)
        self.assertEqual(len(listing["tasks"]), 1)

        status, one = self.http("GET", f"/api/tasks/{task['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(one["task"]["id"], task["id"])

        status, moved = self.http("PATCH", f"/api/tasks/{task['id']}", {"status": "running"})
        self.assertEqual(status, 200)
        self.assertEqual(moved["task"]["status"], "running")

        status, state = self.http("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(len(state["tasks"]), 1)

        status, missing = self.http("GET", "/api/tasks/t-999")
        self.assertEqual(status, 404)
        self.assertIn("TASK_NOT_FOUND", missing["error"])


class TaskUiContract(unittest.TestCase):
    def test_task_board_contract(self):
        html = (APP / "index.html").read_text(encoding="utf-8")
        src = (APP / "app.js").read_text(encoding="utf-8")
        css = (APP / "styles.css").read_text(encoding="utf-8")
        server_src = (APP / "server.py").read_text(encoding="utf-8")
        for marker in ('id="btn-tasks"', 'id="task-overlay"', 'id="task-board"',
                       'id="task-detail"', 'id="task-filter"'):
            self.assertIn(marker, html, marker)
        self.assertIn("function renderTaskBoard", src)
        self.assertIn("function renderTaskDetail", src)
        self.assertIn("TASK_STATUS_META", src)
        self.assertIn("/api/tasks", src)
        self.assertIn(".task-overlay", css)
        for route in ('"/api/tasks"', "api_task_patch"):
            self.assertIn(route, server_src)


if __name__ == "__main__":
    unittest.main()
