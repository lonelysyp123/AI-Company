"""M5.6 回归：护栏、冲突上报/授权/解冲突、阈值暂停与例外。"""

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
import conflicts  # noqa: E402
import guardrails  # noqa: E402
import server  # noqa: E402
import store  # noqa: E402
import tasks  # noqa: E402


def new_db(tag="m5f"):
    d = TMP_ROOT / f"tests-tmp-{tag}-{uuid.uuid4().hex[:8]}"
    d.mkdir(parents=True, exist_ok=True)
    path = d / "groups.json"
    store.save(path, store.default_doc())
    return d, path


class ConflictFlow(unittest.TestCase):
    def setUp(self):
        self.dir, self.path = new_db()
        self.ws = self.dir / "ws"
        self.ws.mkdir()
        (self.ws / "a.ts").write_text("line1\nline2\nline3\n", encoding="utf-8")
        (self.ws / "b.ts").write_text("b1\nb2\n", encoding="utf-8")
        self.group = store.create_group(self.path, "项目", str(self.ws), root=str(self.dir))
        self.gid = self.group["id"]

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def to_merge(self, files=None):
        task = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "改接口",
            "owner": "backend", "files": files or ["a.ts"],
        })["task"]
        for status in ("running", "review"):
            tasks.update_task(self.path, task["id"], {"status": status})
        tasks.review_task(self.path, task["id"], "pass", by="pm")
        tasks.update_task(self.path, task["id"], {"status": "merge"})
        return task

    def test_guardrail_defaults_override_and_check(self):
        doc = store.load(self.path)
        rows = guardrails.effective(doc)
        self.assertEqual(rows["task.maxFiles"]["value"], 30)
        self.assertEqual(rows["conflict.resolve.maxDiff"]["value"], 100)
        self.assertEqual(rows["conflict.resolve.maxDiff"]["secondary"]["maxFiles"], 3)

        guardrails.set_value(self.path, "conflict.resolve.maxDiff", 50)
        self.assertEqual(guardrails.get(store.load(self.path), "conflict.resolve.maxDiff")["value"], 50)

        doc = store.load(self.path)
        check = guardrails.check(doc, "conflict.resolve.maxDiff",
                                 {"lines": 120, "files": 4, "minutes": 20})
        self.assertTrue(check["triggered"])
        self.assertEqual(len(check["reasons"]), 3)

    def test_report_requires_merge_and_claimed_files(self):
        task = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "x",
            "owner": "backend", "files": ["b.ts"],
        })["task"]
        with self.assertRaises(store.StoreError) as ctx:
            conflicts.report(self.path, task["id"], ["a.ts"], "冲突")
        self.assertEqual(ctx.exception.code, "CONFLICT_NOT_READY")

        task = self.to_merge()
        with self.assertRaises(store.StoreError) as ctx2:
            conflicts.report(self.path, task["id"], ["b.ts"], "越界")
        self.assertEqual(ctx2.exception.code, "CONFLICT_FILES_INVALID")

        result = conflicts.report(self.path, task["id"], ["a.ts"], "函数签名冲突")
        self.assertEqual(result["task"]["status"], "conflict")
        self.assertEqual(result["conflict"]["state"], "reported")

    def test_authorize_snapshot_and_reject(self):
        task = self.to_merge()
        conflicts.report(self.path, task["id"], ["a.ts"], "冲突")
        authorized = conflicts.authorize(self.path, task["id"], True, "只改 a.ts")
        self.assertEqual(authorized["task"]["conflict"]["state"], "authorized")
        snapshot = Path(authorized["task"]["conflict"]["snapshot"])
        self.assertTrue((snapshot / "a.ts").is_file())

        other = self.to_merge(["b.ts"])
        conflicts.report(self.path, other["id"], ["b.ts"], "冲突")
        rejected = conflicts.authorize(self.path, other["id"], False, "打回")
        self.assertEqual(rejected["task"]["status"], "running")
        self.assertEqual(rejected["task"]["conflict"]["state"], "rejected")

    def test_submit_under_threshold_goes_review(self):
        task = self.to_merge()
        conflicts.report(self.path, task["id"], ["a.ts"], "冲突")
        conflicts.authorize(self.path, task["id"], True)
        (self.ws / "a.ts").write_text("line1\nline2\nline3\nmerged\n", encoding="utf-8")
        result = conflicts.submit(self.path, task["id"], "保留双方")
        self.assertFalse(result["paused"])
        self.assertEqual(result["task"]["status"], "review")
        self.assertEqual(result["task"]["conflict"]["state"], "resolved")
        self.assertTrue(result["task"]["evidence"])

    def test_submit_over_threshold_pauses_with_reason(self):
        task = self.to_merge()
        conflicts.report(self.path, task["id"], ["a.ts"], "冲突")
        conflicts.authorize(self.path, task["id"], True)
        (self.ws / "a.ts").write_text("\n".join(f"line{i}" for i in range(200)) + "\n",
                                      encoding="utf-8")
        result = conflicts.submit(self.path, task["id"], "大改")
        self.assertTrue(result["paused"])
        self.assertEqual(result["task"]["status"], "paused")
        pause = result["task"]["pause"]
        self.assertEqual(pause["code"], "GUARDRAIL_CONFLICT_DIFF")
        self.assertEqual(pause["guardrail"], "conflict.resolve.maxDiff")
        self.assertIn("allow_once", pause["options"])
        self.assertGreater(pause["actual"]["lines"], 100)
        self.assertEqual(result["task"]["conflict"]["state"], "guardrail")

    def test_guardrail_allow_once_and_raise_limit(self):
        task = self.to_merge()
        conflicts.report(self.path, task["id"], ["a.ts"], "冲突")
        conflicts.authorize(self.path, task["id"], True)
        (self.ws / "a.ts").write_text("\n".join(f"x{i}" for i in range(150)) + "\n",
                                      encoding="utf-8")
        conflicts.submit(self.path, task["id"], "大改")
        allowed = guardrails.resolve_pause(self.path, task["id"], "allow_once")
        self.assertEqual(allowed["task"]["status"], "review")
        self.assertEqual(allowed["task"]["guardrailExceptions"][0]["guardrail"],
                         "conflict.resolve.maxDiff")

        other = self.to_merge(["b.ts"])
        conflicts.report(self.path, other["id"], ["b.ts"], "冲突")
        conflicts.authorize(self.path, other["id"], True)
        (self.ws / "b.ts").write_text("\n".join(f"y{i}" for i in range(150)) + "\n",
                                      encoding="utf-8")
        conflicts.submit(self.path, other["id"], "大改")
        raised = guardrails.resolve_pause(self.path, other["id"], "raise_limit", 300)
        self.assertEqual(raised["task"]["status"], "review")
        self.assertEqual(guardrails.get(store.load(self.path),
                                        "conflict.resolve.maxDiff")["value"], 300)

    def test_guardrail_rework_and_abort(self):
        task = self.to_merge()
        conflicts.report(self.path, task["id"], ["a.ts"], "冲突")
        conflicts.authorize(self.path, task["id"], True)
        (self.ws / "a.ts").write_text("\n".join(f"z{i}" for i in range(150)) + "\n",
                                      encoding="utf-8")
        conflicts.submit(self.path, task["id"], "大改")
        rework = guardrails.resolve_pause(self.path, task["id"], "rework")
        self.assertEqual(rework["task"]["status"], "running")
        self.assertEqual(rework["task"]["conflict"]["state"], "rejected")

        other = self.to_merge(["b.ts"])
        conflicts.report(self.path, other["id"], ["b.ts"], "冲突")
        conflicts.authorize(self.path, other["id"], True)
        (self.ws / "b.ts").write_text("\n".join(f"z{i}" for i in range(150)) + "\n",
                                      encoding="utf-8")
        conflicts.submit(self.path, other["id"], "大改")
        aborted = guardrails.resolve_pause(self.path, other["id"], "abort")
        self.assertEqual(aborted["task"]["status"], "cancelled")

    def test_calibration_suggestion_after_samples(self):
        for index in range(10):
            guardrails.record_sample(self.path, "conflict.resolve.maxDiff", {
                "lines": 40 + index, "files": 1, "minutes": 2,
            })
        suggestion = guardrails.suggestion(store.load(self.path), "conflict.resolve.maxDiff")
        self.assertIsNotNone(suggestion)
        self.assertEqual(suggestion["samples"], 10)
        self.assertGreater(suggestion["p90Lines"], 0)


class ConflictHttp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir, cls.path = new_db("http")
        cls.ws = cls.dir / "ws"
        cls.ws.mkdir()
        (cls.ws / "a.ts").write_text("a\n", encoding="utf-8")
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

    def test_guardrails_and_conflict_endpoints(self):
        status, data = self.http("GET", "/api/guardrails")
        self.assertEqual(status, 200)
        self.assertIn("conflict.resolve.maxDiff", data["guardrails"])

        status, updated = self.http("PATCH", "/api/guardrails",
                                    {"id": "conflict.resolve.maxDiff", "value": 150})
        self.assertEqual(status, 200)
        self.assertEqual(updated["value"], 150)

        status, error = self.http("POST", "/api/tasks/conflict",
                                  {"taskId": "t-999", "files": ["a.ts"]})
        self.assertEqual(status, 404)
        self.assertIn("TASK_NOT_FOUND", error["error"])

        status, state = self.http("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertIn("guardrails", state)


class ConflictUiContract(unittest.TestCase):
    def test_conflict_and_guardrail_contract(self):
        src = (APP / "app.js").read_text(encoding="utf-8")
        server_src = (APP / "server.py").read_text(encoding="utf-8")
        for text in ("reportConflict", "authorizeConflict", "submitConflict",
                     "guardrailAction", "data-conflict-auth", "data-guardrail"):
            self.assertIn(text, src)
        for route in ('"/api/tasks/conflict"', '"/api/tasks/conflict/authorize"',
                      '"/api/tasks/conflict/submit"', '"/api/guardrails"',
                      '"/api/guardrails/exception"'):
            self.assertIn(route, server_src)


if __name__ == "__main__":
    unittest.main()
