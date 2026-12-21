"""M5.4 回归：证据包、自动检查、QA 闸门、运行命令采集。"""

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
import evidence  # noqa: E402
import runtime  # noqa: E402
import server  # noqa: E402
import store  # noqa: E402
import tasks  # noqa: E402


def new_db(tag="m5d"):
    d = TMP_ROOT / f"tests-tmp-{tag}-{uuid.uuid4().hex[:8]}"
    d.mkdir(parents=True, exist_ok=True)
    path = d / "groups.json"
    store.save(path, store.default_doc())
    return d, path


class EvidenceAndQa(unittest.TestCase):
    def setUp(self):
        self.dir, self.path = new_db()
        self.ws = self.dir / "ws"
        self.ws.mkdir()
        self.group = store.create_group(self.path, "项目", str(self.ws), root=str(self.dir))
        self.gid = self.group["id"]

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def make(self, acceptance=None):
        return tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "接口",
            "owner": "backend", "files": ["src/a.ts"],
            "acceptance": acceptance or [],
        })["task"]

    def to_qa(self, task):
        for status in ("running", "review"):
            tasks.update_task(self.path, task["id"], {"status": status})
        tasks.review_task(self.path, task["id"], "pass", by="pm")
        return tasks.find_task(store.load(self.path), task["id"])

    def test_add_evidence_validation(self):
        task = self.make()
        result = evidence.add_evidence(self.path, task["id"], [
            {"type": "note", "summary": "手工确认", "source": "agent"},
        ])
        self.assertEqual(len(result["added"]), 1)
        self.assertEqual(result["task"]["evidenceCount"], 1)

        with self.assertRaises(store.StoreError) as ctx:
            evidence.add_evidence(self.path, task["id"], [{"type": "dance"}])
        self.assertEqual(ctx.exception.code, "EVIDENCE_TYPE_INVALID")
        with self.assertRaises(store.StoreError) as ctx2:
            evidence.add_evidence(self.path, task["id"], [{"type": "note"}])
        self.assertEqual(ctx2.exception.code, "EVIDENCE_EMPTY")

        for status in ("running", "review"):
            tasks.update_task(self.path, task["id"], {"status": status})
        tasks.review_task(self.path, task["id"], "pass", by="pm")
        tasks.update_task(self.path, task["id"], {"status": "merge"})
        tasks.update_task(self.path, task["id"], {"status": "done"})
        with self.assertRaises(store.StoreError) as ctx3:
            evidence.add_evidence(self.path, task["id"], [{"type": "note", "summary": "late"}])
        self.assertEqual(ctx3.exception.code, "TASK_TERMINAL")

    def test_auto_checks_pass_and_fail(self):
        good = f'"{sys.executable}" -c "print(123)"'
        task = self.make([
            {"text": "命令能跑", "type": "auto", "check": good},
            {"text": "故意失败", "type": "auto",
             "check": f'"{sys.executable}" -c "import sys; sys.exit(3)"'},
        ])
        result = evidence.run_auto_checks(self.path, task["id"])
        self.assertEqual(len(result["results"]), 2)
        self.assertTrue(result["results"][0]["pass"])
        self.assertFalse(result["results"][1]["pass"])
        statuses = {item["text"]: item["status"] for item in result["task"]["acceptance"]}
        self.assertEqual(statuses["命令能跑"], "pass")
        self.assertEqual(statuses["故意失败"], "fail")
        machine = [item for item in result["task"]["evidence"] if item["source"] == "machine"]
        self.assertEqual(len(machine), 2)
        self.assertEqual(machine[0]["exitCode"], 0)
        self.assertEqual(machine[1]["exitCode"], 3)

    def test_qa_requires_machine_evidence_and_decides(self):
        task = self.make()
        tasks.update_task(self.path, task["id"], {"status": "running"})
        tasks.update_task(self.path, task["id"], {"status": "review"})
        tasks.review_task(self.path, task["id"], "pass", by="pm")

        with self.assertRaises(store.StoreError) as ctx:
            evidence.qa_decide(self.path, task["id"], "pass")
        self.assertEqual(ctx.exception.code, "QA_NO_EVIDENCE")

        evidence.add_evidence(self.path, task["id"], [
            {"type": "command", "command": "npm test", "exitCode": 0, "source": "machine"},
        ], produced_by="backend", source="machine")
        passed = evidence.qa_decide(self.path, task["id"], "pass", ["ok"], by="qa")
        self.assertEqual(passed["task"]["status"], "merge")
        self.assertEqual(passed["task"]["qa"]["decision"], "pass")
        self.assertEqual(passed["task"]["qa"]["evidenceCount"], 1)

    def test_qa_fail_and_permissions(self):
        task = self.make()
        tasks.update_task(self.path, task["id"], {"status": "running"})
        tasks.update_task(self.path, task["id"], {"status": "review"})
        tasks.review_task(self.path, task["id"], "pass", by="pm")

        evidence.add_evidence(self.path, task["id"], [
            {"type": "command", "command": "npm test", "exitCode": 1, "source": "machine"},
        ], source="machine")
        with self.assertRaises(store.StoreError) as ctx:
            evidence.qa_decide(self.path, task["id"], "pass", by="backend")
        self.assertEqual(ctx.exception.code, "QA_NOT_QA")

        failed = evidence.qa_decide(self.path, task["id"], "fail", ["用例失败"], by="qa")
        self.assertEqual(failed["task"]["status"], "running")
        self.assertEqual(failed["task"]["rework"], 1)

    def test_capture_run_machine_evidence(self):
        task = self.make()
        result = evidence.capture_run(self.path, task["id"], [
            {"tool": "pwsh", "command": "pytest -q", "status": "completed", "result": "3 passed"},
            {"tool": "pwsh", "command": "npm run build", "status": "failed", "result": "boom"},
        ], "backend")
        self.assertEqual(len(result["added"]), 2)
        self.assertEqual(result["added"][0]["exitCode"], 0)
        self.assertEqual(result["added"][1]["exitCode"], 1)
        self.assertEqual(result["added"][0]["source"], "machine")

    def test_collect_tool_calls_from_events(self):
        events = [
            {"type": "tool_call", "callId": "c1", "tool": "pwsh",
             "input": {"command": "pytest -q"}},
            {"type": "tool_result", "callId": "c1", "status": "completed", "result": "3 passed"},
            {"type": "tool_call", "callId": "c2", "tool": "read",
             "input": {"file_path": "a.ts"}},
        ]
        calls = runtime._collect_tool_calls(events)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["command"], "pytest -q")
        self.assertEqual(calls[0]["status"], "completed")


class EvidenceHttp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir, cls.path = new_db("http")
        cls.ws = cls.dir / "ws"
        cls.ws.mkdir()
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
            with urllib.request.urlopen(req, timeout=30) as res:
                return res.status, json.loads(res.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_evidence_autocheck_and_qa(self):
        gid = self.group["id"]
        status, created = self.http("POST", "/api/tasks", {
            "groupId": gid, "kind": "implementation", "title": "HTTP 证据",
            "owner": "backend", "files": ["src/a.ts"],
            "acceptance": [{"text": "ok", "type": "auto",
                            "check": f'"{sys.executable}" -c "print(1)"'}],
        })
        self.assertEqual(status, 200, created)
        task_id = created["task"]["id"]
        for target in ("running", "review"):
            self.http("PATCH", f"/api/tasks/{task_id}", {"status": target})
        self.http("POST", "/api/tasks/review", {"taskId": task_id, "decision": "pass", "by": "pm"})

        status, auto = self.http("POST", "/api/tasks/evidence/auto", {"taskId": task_id})
        self.assertEqual(status, 200, auto)
        self.assertTrue(auto["results"][0]["pass"])

        status, added = self.http("POST", "/api/tasks/evidence", {
            "taskId": task_id,
            "items": [{"type": "note", "summary": "人工确认"}],
        })
        self.assertEqual(status, 200, added)

        status, qa = self.http("POST", "/api/tasks/qa", {"taskId": task_id, "decision": "pass"})
        self.assertEqual(status, 200, qa)
        self.assertEqual(qa["task"]["status"], "merge")

        status, state = self.http("GET", "/api/state")
        self.assertEqual(status, 200)
        task = next(item for item in state["tasks"] if item["id"] == task_id)
        self.assertGreaterEqual(len(task["evidence"]), 2)


class EvidenceUiContract(unittest.TestCase):
    def test_evidence_and_qa_contract(self):
        src = (APP / "app.js").read_text(encoding="utf-8")
        server_src = (APP / "server.py").read_text(encoding="utf-8")
        for text in ("runAutoChecks", "qaDecide", "data-auto-check", "data-qa",
                     "/api/tasks/evidence/auto", "/api/tasks/qa"):
            self.assertIn(text, src)
        for route in ('"/api/tasks/evidence"', '"/api/tasks/evidence/auto"', '"/api/tasks/qa"'):
            self.assertIn(route, server_src)


if __name__ == "__main__":
    unittest.main()
