"""M5.2 回归：团队、ownership、生命周期、recon 六件套、项目脑。"""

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
import projects  # noqa: E402
import server  # noqa: E402
import store  # noqa: E402
import tasks  # noqa: E402


def new_db(tag="m5b"):
    d = TMP_ROOT / f"tests-tmp-{tag}-{uuid.uuid4().hex[:8]}"
    d.mkdir(parents=True, exist_ok=True)
    path = d / "groups.json"
    store.save(path, store.default_doc())
    return d, path


class TeamAndRecon(unittest.TestCase):
    def setUp(self):
        self.dir, self.path = new_db()
        self.group = store.create_group(self.path, "项目", str(self.dir / "ws"), root=str(self.dir))
        self.gid = self.group["id"]

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def team(self, **overrides):
        payload = {
            "groupId": self.gid, "kind": "backend", "name": "后端组",
            "leadId": "pm", "members": ["backend", "qa"],
            "ownership": {"src/api/**": "backend", "src/tests/**": "qa"},
        }
        payload.update(overrides)
        return projects.create_team(self.path, payload)

    def task(self, **overrides):
        payload = {
            "groupId": self.gid, "kind": "implementation", "title": "接口",
            "owner": "backend", "files": ["src/api/device.ts"],
        }
        payload.update(overrides)
        return tasks.create_task(self.path, payload)["task"]

    def test_team_create_and_validation(self):
        team = self.team()
        self.assertEqual(team["id"], "team-1")
        self.assertEqual(team["leadId"], "pm")
        self.assertEqual(team["members"], ["backend", "qa"])
        doc = store.load(self.path)
        owner, _ = store.owner_for_path(doc, self.gid, "src/api/device.ts")
        self.assertEqual(owner, "backend")

        with self.assertRaises(store.StoreError) as ctx:
            self.team(leadId="cto")
        self.assertEqual(ctx.exception.code, "TEAM_MEMBER_INVALID")
        with self.assertRaises(store.StoreError) as ctx2:
            self.team(members=["ghost"])
        self.assertEqual(ctx2.exception.code, "TEAM_MEMBER_INVALID")
        with self.assertRaises(store.StoreError) as ctx3:
            self.team(ownership={"src/api/**": "ghost"})
        self.assertEqual(ctx3.exception.code, "TEAM_OWNERSHIP_INVALID")
        with self.assertRaises(store.StoreError) as ctx4:
            self.team(ownership={"src/**/api": "backend"})
        self.assertEqual(ctx4.exception.code, "TEAM_OWNERSHIP_INVALID")

    def test_lead_cannot_implement(self):
        team = self.team()
        with self.assertRaises(store.StoreError) as ctx:
            self.task(teamId=team["id"], owner="pm", files=["src/api/lead.ts"])
        self.assertEqual(ctx.exception.code, "TASK_LEAD_CANNOT_IMPLEMENT")

    def test_file_ownership_enforced(self):
        team = self.team()
        ws = Path(self.dir / "ws")
        (ws / "src/api").mkdir(parents=True, exist_ok=True)
        # 新文件：创建者/执行者自动持有
        ok = self.task(teamId=team["id"], owner="backend", files=["src/api/new.ts"])
        self.assertEqual(ok["teamId"], team["id"])
        doc = store.load(self.path)
        owner, _ = store.owner_for_path(doc, self.gid, "src/api/new.ts")
        self.assertEqual(owner, "backend")

        # 已有文件归别人：拒绝
        (ws / "src/api/device.ts").write_text("x", encoding="utf-8")
        store.set_file_owner(self.path, self.gid, "src/api/device.ts", "qa", by="user")
        with self.assertRaises(store.StoreError) as ctx:
            self.task(teamId=team["id"], owner="backend", files=["src/api/device.ts"])
        self.assertEqual(ctx.exception.code, "FILE_OWNED_BY")

        # 已有文件没有归属：等 BOSS 分配
        (ws / "src/db").mkdir(parents=True, exist_ok=True)
        (ws / "src/db/a.ts").write_text("x", encoding="utf-8")
        with self.assertRaises(store.StoreError) as ctx2:
            self.task(teamId=team["id"], owner="backend", files=["src/db/a.ts"])
        self.assertEqual(ctx2.exception.code, "TASK_FILE_UNOWNED")

    def test_recon_blocks_implementation(self):
        projects.set_lifecycle(self.path, self.gid, "recon")
        with self.assertRaises(store.StoreError) as ctx:
            self.task()
        self.assertEqual(ctx.exception.code, "PROJECT_RECON_REQUIRED")

        analysis = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "analysis", "title": "看代码",
            "owner": "backend", "files": [],
        })["task"]
        self.assertEqual(analysis["kind"], "analysis")

    def test_start_recon_creates_analysis_task(self):
        projects.set_lifecycle(self.path, self.gid, "active")
        team = self.team()
        result = projects.start_recon(self.path, {"groupId": self.gid})
        task = result["task"]
        self.assertEqual(task["kind"], "analysis")
        self.assertEqual(task["owner"], "pm")
        self.assertEqual(task["budget"]["minutes"], 60)
        self.assertTrue(task["meta"]["recon"])

        doc = store.load(self.path)
        group = store.find_group(doc, self.gid)
        self.assertEqual(group["lifecycle"], "recon")
        self.assertEqual(group["recon"]["status"], "running")
        self.assertEqual(group["recon"]["taskId"], task["id"])
        self.assertEqual(team["leadId"], "pm")

        with self.assertRaises(store.StoreError) as ctx:
            projects.start_recon(self.path, {"groupId": self.gid})
        self.assertEqual(ctx.exception.code, "RECON_RUNNING")

    def test_complete_recon_requires_min_artifacts(self):
        self.team()
        projects.start_recon(self.path, {"groupId": self.gid})
        with self.assertRaises(store.StoreError) as ctx:
            projects.complete_recon(self.path, {
                "groupId": self.gid,
                "artifacts": {"项目说明.md": "入口", "代码地图.md": "模块"},
            })
        self.assertEqual(ctx.exception.code, "RECON_INCOMPLETE")

        result = projects.complete_recon(self.path, {
            "groupId": self.gid,
            "artifacts": {
                "项目说明.md": "入口与构建",
                "测试基线.md": "3 passed",
                "文件归属.json": '{"src/api/**": "backend"}',
                "风险清单.md": "无",
            },
            "unknowns": ["发布流程待确认"],
        })
        self.assertEqual(result["lifecycle"], "planned")
        self.assertEqual(result["recon"]["status"], "done")
        self.assertEqual(result["brain"]["artifacts"]["项目说明.md"], "入口与构建")
        self.assertEqual(len(result["brain"]["unknowns"]), 1)

        impl = self.task()
        self.assertEqual(impl["status"], "queued")

        with self.assertRaises(store.StoreError) as ctx2:
            projects.complete_recon(self.path, {
                "groupId": self.gid,
                "artifacts": {"UNKNOWN.md": "x"},
            })
        self.assertEqual(ctx2.exception.code, "RECON_ARTIFACT_UNKNOWN")


class ProjectHttp(unittest.TestCase):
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

    def test_team_project_and_recon_endpoints(self):
        status, group = self.http("POST", "/api/groups", {
            "title": "项目", "workspace": str(self.dir / "ws"), "kind": "project",
        })
        self.assertEqual(status, 200)
        gid = group["group"]["id"]

        status, created = self.http("POST", "/api/teams", {
            "groupId": gid, "kind": "backend", "leadId": "pm",
            "members": ["backend", "qa"],
            "ownership": {"src/api/**": "backend"},
        })
        self.assertEqual(status, 200, created)
        self.assertEqual(created["team"]["leadId"], "pm")

        status, listing = self.http("GET", f"/api/teams?groupId={gid}")
        self.assertEqual(status, 200)
        self.assertEqual(len(listing["teams"]), 1)

        status, started = self.http("POST", "/api/projects/recon/start", {"groupId": gid})
        self.assertEqual(status, 200, started)
        self.assertEqual(started["lifecycle"], "recon")

        status, project = self.http("GET", f"/api/projects?groupId={gid}")
        self.assertEqual(status, 200)
        self.assertEqual(project["project"]["lifecycle"], "recon")

        status, completed = self.http("POST", "/api/projects/recon/complete", {
            "groupId": gid,
            "artifacts": {
                "项目说明.md": "入口",
                "测试基线.md": "green",
                "文件归属.json": "{}",
            },
        })
        self.assertEqual(status, 200, completed)
        self.assertEqual(completed["lifecycle"], "planned")

        status, state = self.http("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(len(state["teams"]), 1)
        self.assertIn(gid, state["projectBrain"])


class ProjectUiContract(unittest.TestCase):
    def test_lifecycle_and_recon_contract(self):
        src = (APP / "app.js").read_text(encoding="utf-8")
        html = (APP / "index.html").read_text(encoding="utf-8")
        server_src = (APP / "server.py").read_text(encoding="utf-8")
        self.assertIn("LIFECYCLE_META", src)
        self.assertIn("recon 阶段", src)
        self.assertIn('id="btn-tasks"', html)
        for route in ("/api/teams", "/api/projects/recon/start", "/api/projects/recon/complete"):
            self.assertIn(route, server_src)


if __name__ == "__main__":
    unittest.main()
