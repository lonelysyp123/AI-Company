"""评审档案、版本副本、三轮裁决、测试报告 100% 门禁、技能/规则沉淀。"""

import re
import json
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

import governance  # noqa: E402
import org  # noqa: E402
import server  # noqa: E402
import store  # noqa: E402
import tasks  # noqa: E402


class GovernanceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gov-"))
        self.path = self.tmp / "groups.json"
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        store.save(self.path, store.default_doc())
        self.group = store.create_group(
            self.path, "治理测试", str(self.ws), root=str(self.tmp)
        )
        self.gid = self.group["id"]

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def doc(self, doc_id):
        return next(item for item in store.load(self.path)["documents"] if item["id"] == doc_id)

    def make(self, **overrides):
        payload = {
            "groupId": self.gid,
            "type": "requirements",
            "title": "需求规格说明书",
            "author": "pm",
            "content": "# v1\n目标：交付 A5-02/A5-03 修复。",
        }
        payload.update(overrides)
        return store.mutate(self.path, lambda d: governance.create_document(d, payload))

    def submit(self, doc_id):
        return store.mutate(self.path, lambda d: governance.submit_document(d, doc_id, "pm"))

    def vote(self, doc_id, reviewer, verdict, comments=None):
        return store.mutate(
            self.path,
            lambda d: governance.cast_vote(d, doc_id, reviewer, verdict, comments),
        )

    def copy(self, doc_id):
        return store.mutate(self.path, lambda d: governance.copy_document(d, doc_id, "pm"))

    def edit(self, doc_id, content=None, pass_rate=None):
        return store.mutate(
            self.path,
            lambda d: governance.update_version(d, doc_id, None, content, pass_rate),
        )

    def test_create_archives_versioned_file_with_timestamp(self):
        view = self.make()
        doc = self.doc(view["id"])
        version = doc["versions"][0]
        path = Path(doc["versions"][0]["absPath"])
        self.assertTrue(path.is_file())
        self.assertIn("/docs/archive/需求规格说明书/", path.as_posix())
        self.assertRegex(path.name, r"_v001_\d{8}-\d{6}\.md$")
        self.assertEqual(path.read_text(encoding="utf-8"), "# v1\n目标：交付 A5-02/A5-03 修复。")
        self.assertEqual(view["versions"][0]["status"], "draft")
        self.assertEqual(version["sha256"], view["currentSha256"])

    def test_submitted_version_is_immutable_and_revision_is_new_copy(self):
        view = self.make()
        doc_id = view["id"]
        self.submit(doc_id)
        first = self.doc(doc_id)["versions"][0]
        first_path = Path(first["absPath"])
        first_text = first_path.read_text(encoding="utf-8")
        # 已提交版本不可编辑
        with self.assertRaises(store.StoreError) as caught:
            self.edit(doc_id, "不该改这里")
        self.assertEqual(caught.exception.code, "VERSION_IMMUTABLE")
        self.vote(doc_id, "cto", "changes", ["先改一版"])
        self.vote(doc_id, "dev-manager", "changes", ["先改一版"])
        # 修改要复制新版本
        copied = self.copy(doc_id)
        self.assertEqual(copied["currentVersion"], 2)
        doc = self.doc(doc_id)
        second = doc["versions"][1]
        self.assertEqual(second["sourceVersionId"], first["id"])
        self.assertNotEqual(second["file"], first["file"])
        self.assertRegex(second["file"], r"_v002_\d{8}-\d{6}\.md$")
        self.edit(doc_id, "# v2\n已补充验收标准与异常分支。")
        self.assertEqual(Path(first["absPath"]).read_text(encoding="utf-8"), first_text)
        self.assertIn("已补充验收标准", Path(self.doc(doc_id)["versions"][1]["absPath"]).read_text(encoding="utf-8"))

    def test_review_three_rounds_and_arbitration_outcomes(self):
        doc_id = self.make()["id"]
        # 第 1 轮：一个通过，一个要求修改
        self.submit(doc_id)
        self.vote(doc_id, "cto", "approve")
        self.vote(doc_id, "dev-manager", "changes", ["缺少验收标准"])
        doc = self.doc(doc_id)
        self.assertEqual(doc["status"], "changes_requested")
        self.assertEqual(doc["sessions"][0]["round"], 1)
        # 第 2/3 轮
        for round_no in (2, 3):
            self.copy(doc_id)
            self.edit(doc_id, f"# v{round_no}\n仍待确认")
            self.submit(doc_id)
            self.vote(doc_id, "cto", "approve")
            self.vote(doc_id, "dev-manager", "changes", ["还缺异常分支"])
        doc = self.doc(doc_id)
        self.assertEqual(doc["status"], "escalated")
        self.assertEqual(len(doc["sessions"]), 3)
        self.assertEqual(doc["arbitrations"][-1]["decider"], "boss")
        self.assertEqual(doc["arbitrations"][-1]["status"], "open")
        # 不允许第 4 轮
        with self.assertRaises(store.StoreError):
            self.copy(doc_id)
        # 错误裁决人不允许
        with self.assertRaises(store.StoreError):
            store.mutate(
                self.path,
                lambda d: governance.arbitrate(d, doc_id, "cto", "approved", "技术意见"),
            )
        # BOSS 附条件通过 -> 复制修改 -> 条件核对通过 -> 归档
        view = store.mutate(
            self.path,
            lambda d: governance.arbitrate(
                d, doc_id, "boss", "approved_with_conditions", "补完即可",
                conditions=["补齐异常分支和验收标准"],
            ),
        )
        self.assertEqual(view["status"], "conditions_pending")
        self.copy(doc_id)
        self.edit(doc_id, "# v4\n已补齐条件")
        view = store.mutate(
            self.path,
            lambda d: governance.condition_check(d, doc_id, "boss", True, "条件核对通过"),
        )
        self.assertEqual(view["status"], "approved")
        self.assertEqual(view["versions"][-1]["status"], "approved")
        self.assertTrue(view["versions"][-1]["archivedAt"])

    def test_scope_reduced_arbitration_and_test_report_gate(self):
        doc_id = self.make(title="范围测试")["id"]
        for round_no in (1, 2, 3):
            if round_no > 1:
                self.copy(doc_id)
                self.edit(doc_id, f"# r{round_no}")
            self.submit(doc_id)
            self.vote(doc_id, "cto", "changes", ["范围太大"])
            self.vote(doc_id, "dev-manager", "changes", ["先做核心"])
        view = store.mutate(
            self.path,
            lambda d: governance.arbitrate(
                d, doc_id, "boss", "scope_reduced", "缩范围",
                content="# 缩范围版\n只保留 A5-02/A5-03 修复",
            ),
        )
        self.assertEqual(view["status"], "approved")
        self.assertEqual(view["versions"][-1]["status"], "approved")
        self.assertIn("缩范围版", view["content"])

        # 测试报告：不走评审；通过率 80% 只能 interim
        report = self.make(title="测试报告", type="test_report", author="qa", passRate=80)
        report_id = report["id"]
        self.assertEqual(report["reviewerSeats"], [])
        submitted = self.submit(report_id)
        self.assertEqual(submitted["status"], "interim")
        self.assertEqual(self.doc(report_id)["sessions"], [])
        self.copy(report_id)
        self.edit(report_id, "# 测试报告 v2\n通过率 100%", pass_rate=100)
        submitted = self.submit(report_id)
        self.assertEqual(submitted["status"], "approved")
        self.assertEqual(submitted["outcome"], "approved")
        self.assertEqual(submitted["versions"][-1]["status"], "approved")

    def test_reviewer_must_be_occupant_of_review_position(self):
        view = self.make(
            title="测试用例", type="test_cases", author="qa",
            reviewers=["pm", "rd_manager", "quality_manager"],
            content="用例 1：连接拒绝提示正确",
        )
        doc_id = view["id"]
        self.submit(doc_id)
        # 质量经理岗位空缺：评审会处于等待状态，任何人都不能投票/开会
        with self.assertRaises(store.StoreError) as caught:
            self.vote(doc_id, "pm", "approve")
        self.assertEqual(caught.exception.code, "MEETING_NOT_STARTED")
        # BOSS 任命 QA 到质量经理岗位后，可以投票
        store.mutate(self.path, lambda d: org.appoint(d, "qa", "quality_manager"))
        store.mutate(self.path, lambda d: governance.activate_ready_meetings_in_doc(d))
        self.vote(doc_id, "pm", "approve")
        self.vote(doc_id, "dev-manager", "approve")
        result = self.vote(doc_id, "qa", "approve")
        self.assertEqual(result["status"], "approved")

    def test_approved_review_creates_role_skill_and_learning_context(self):
        doc_id = self.make()["id"]
        self.submit(doc_id)
        self.vote(doc_id, "cto", "changes", ["缺少验收标准"])
        self.vote(doc_id, "dev-manager", "changes", ["接口错误码没写清"])
        self.copy(doc_id)
        self.edit(doc_id, "# v2\n已补充验收标准与错误码")
        self.submit(doc_id)
        self.vote(doc_id, "cto", "approve")
        self.vote(doc_id, "dev-manager", "approve")
        doc = store.load(self.path)
        skills = [item for item in doc["skills"] if item["roleId"] == "pm"]
        self.assertTrue(skills)
        self.assertTrue(any("验收标准" in item["body"] for item in skills))
        context = governance.learning_context(doc, "pm", "需求规格说明书评审")
        self.assertIn("相关个人技能", context)
        self.assertIn("验收标准", context)
        # 技能正文不追加到角色卡
        self.assertNotIn("错误码没写清", str(store.role_card(doc, "pm")))

    def test_lesson_promote_to_rule_and_qa_failure_capture(self):
        lesson = store.mutate(
            self.path,
            lambda d: governance.record_lesson(
                d, "backend", "修复缺陷必须加回归测试", "每次 QA 指出问题后补一条回归测试",
                ["backend", "QA缺陷"], "manual", ["t-1"],
            ),
        )
        rule = store.mutate(
            self.path,
            lambda d: governance.promote_lesson(d, lesson["id"], "cto", True, "position:developer"),
        )
        self.assertEqual(rule["scope"], "position:developer")
        doc = store.load(self.path)
        context = governance.learning_context(doc, "backend", "开发任务")
        self.assertIn("回归测试", context)
        task = {"id": "t-9", "owner": "backend", "title": "修复连接失败提示", "kind": "implementation"}
        store.mutate(
            self.path,
            lambda d: governance.capture_qa_failure(d, task, ["提示被核心已断开覆盖"]),
        )
        doc = store.load(self.path)
        skills = [item for item in doc["skills"] if item["roleId"] == "backend"]
        self.assertTrue(any("提示被核心已断开覆盖" in item["body"] for item in skills))

    def test_meeting_waits_for_busy_reviewer_then_restores_state(self):
        doc_id = self.make(title="评审会等待测试")["id"]
        def set_busy(d):
            member = next(
                m for m in store.find_group(d, self.gid)["members"] if m["role"] == "dev-manager"
            )
            member["state"] = "working"
            member["currentTask"] = "m-999"
            return None
        store.mutate(self.path, set_busy)
        self.submit(doc_id)
        doc = self.doc(doc_id)
        session = doc["sessions"][-1]
        self.assertEqual(session["status"], "waiting")
        self.assertIn("dev-manager", session["meeting"]["waitingFor"])
        with self.assertRaises(store.StoreError) as caught:
            self.vote(doc_id, "cto", "approve")
        self.assertEqual(caught.exception.code, "MEETING_NOT_STARTED")
        # 评委忙完当前工作
        def finish_work(d):
            member = next(
                m for m in store.find_group(d, self.gid)["members"] if m["role"] == "dev-manager"
            )
            member["state"] = "idle"
            member["currentTask"] = None
            return None
        store.mutate(self.path, finish_work)
        started = store.mutate(
            self.path, lambda d: governance.activate_ready_meetings_in_doc(d)
        )
        self.assertIn(session["id"], started)
        doc = self.doc(doc_id)
        active = next(s for s in doc["sessions"] if s["id"] == session["id"])
        self.assertEqual(active["status"], "open")
        current = store.load(self.path)
        members = {
            m["role"]: m for m in store.find_group(current, self.gid)["members"]
        }
        self.assertEqual(members["cto"]["state"], "in_meeting")
        self.assertEqual(members["dev-manager"]["state"], "in_meeting")
        self.vote(doc_id, "cto", "approve")
        self.vote(doc_id, "dev-manager", "approve")
        current = store.load(self.path)
        members = {
            m["role"]: m for m in store.find_group(current, self.gid)["members"]
        }
        self.assertEqual(members["cto"]["state"], "idle")
        self.assertEqual(members["dev-manager"]["state"], "idle")
        self.assertEqual(self.doc(doc_id)["status"], "approved")

    def test_stage_gate_blocks_implementation_until_design_docs_approved(self):
        store.mutate(
            self.path,
            lambda d: store.find_group(d, self.gid).update({"stage": "initiation"}),
        )
        payload = {
            "groupId": self.gid, "kind": "implementation", "title": "实现任务",
            "owner": "backend", "files": ["src/gate-test.ts"], "status": "draft",
        }
        with self.assertRaises(store.StoreError) as caught:
            tasks.create_task(self.path, payload)
        self.assertEqual(caught.exception.code, "STAGE_GATE_BLOCKED")
        # 通过三轮评审归档：立项 -> 需求 -> 方案，阶段自动推进到开发
        for doc_type, title, author in (
            ("charter", "立项文档", "pm"),
            ("requirements", "需求规格说明书", "pm"),
            ("design", "方案设计文档", "dev-manager"),
        ):
            view = self.make(
                title=title, type=doc_type, author=author,
                reviewers=["cto"], content=f"# {title}",
            )
            self.submit(view["id"])
            self.vote(view["id"], "cto", "approve")
        current = store.load(self.path)
        self.assertEqual(store.find_group(current, self.gid)["stage"], "development")
        created = tasks.create_task(self.path, payload)
        self.assertEqual(created["task"]["kind"], "implementation")
        self.assertEqual(created["task"]["name"], "实现任务")

    def test_task_names_are_chinese_and_unique(self):
        payload = {
            "groupId": self.gid, "kind": "analysis", "title": "核对需求",
            "owner": "pm", "status": "draft",
        }
        first = tasks.create_task(self.path, payload)["task"]
        second = tasks.create_task(self.path, payload)["task"]
        self.assertEqual(first["name"], "核对需求")
        self.assertEqual(second["name"], "核对需求（二）")
        self.assertTrue(all(not str(item["name"]).startswith("t-") for item in (first, second)))


class GovernanceHttp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="gov-http-"))
        cls.path = cls.tmp / "groups.json"
        store.save(cls.path, store.default_doc())
        cls.group = store.create_group(
            cls.path, "治理HTTP", str(cls.tmp / "ws"), root=str(cls.tmp)
        )
        cls.gid = cls.group["id"]
        cls.httpd = server.Server(("127.0.0.1", 0), cls.path, str(ROOT.parent), False)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        shutil.rmtree(cls.tmp, ignore_errors=True)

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

    def test_document_http_flow(self):
        status, created = self.http("POST", "/api/docs", {
            "groupId": self.gid, "type": "requirements", "title": "HTTP 需求",
            "author": "pm", "content": "# v1", 
        })
        self.assertEqual(status, 200)
        doc_id = created["document"]["id"]
        self.assertIn("docs/archive/需求规格说明书/", created["document"]["currentFile"])
        status, _ = self.http("POST", "/api/docs/submit", {"docId": doc_id})
        self.assertEqual(status, 200)
        status, _ = self.http("POST", "/api/docs/vote", {
            "docId": doc_id, "reviewer": "cto", "verdict": "changes",
            "comments": ["补验收标准"],
        })
        self.assertEqual(status, 200)
        status, _ = self.http("POST", "/api/docs/vote", {
            "docId": doc_id, "reviewer": "dev-manager", "verdict": "changes",
            "comments": ["补异常路径"],
        })
        self.assertEqual(status, 200)
        status, copied = self.http("POST", "/api/docs/copy", {"docId": doc_id})
        self.assertEqual(status, 200)
        self.assertEqual(copied["document"]["currentVersion"], 2)
        status, _ = self.http("PATCH", "/api/docs/version", {
            "docId": doc_id, "content": "# v2", 
        })
        self.assertEqual(status, 200)
        status, _ = self.http("POST", "/api/docs/submit", {"docId": doc_id})
        self.assertEqual(status, 200)
        status, _ = self.http("POST", "/api/docs/vote", {
            "docId": doc_id, "reviewer": "cto", "verdict": "approve",
        })
        self.assertEqual(status, 200)
        status, res = self.http("POST", "/api/docs/vote", {
            "docId": doc_id, "reviewer": "dev-manager", "verdict": "approve",
        })
        self.assertEqual(status, 200)
        self.assertEqual(res["document"]["status"], "approved")
        status, gov = self.http("GET", "/api/governance")
        self.assertEqual(status, 200)
        self.assertTrue(any(item["roleId"] == "pm" for item in gov["skills"]))
        status, state = self.http("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertIn("governance", state)

    def test_ui_markers(self):
        html = (ROOT / "app" / "index.html").read_text(encoding="utf-8")
        src = (ROOT / "app" / "app.js").read_text(encoding="utf-8")
        css = (ROOT / "app" / "styles.css").read_text(encoding="utf-8")
        for marker in ('id="btn-governance"', 'id="governance-overlay"',
                       'id="btn-gov-docs"', 'id="btn-gov-knowledge"'):
            self.assertIn(marker, html)
        for text in ("openGovernance", "renderGovernance"):
            self.assertIn(text, src)
        self.assertIn(".gov-item", css)


if __name__ == "__main__":
    unittest.main()
