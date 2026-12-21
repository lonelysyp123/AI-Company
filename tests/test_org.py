"""组织人事：岗位任命、裁员进人才池、HR 70% 保留阈值、部门与 UI 契约。"""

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
APP = ROOT / "app"
sys.path.insert(0, str(APP))

import org  # noqa: E402
import runtime  # noqa: E402
import server  # noqa: E402
import store  # noqa: E402
import hierarchy  # noqa: E402


class OrgUnit(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="org-"))
        self.path = self.tmp / "groups.json"
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        store.save(self.path, store.default_doc())
        self.group = store.create_group(
            self.path, "组织测试", str(self.ws), root=str(self.tmp)
        )
        self.gid = self.group["id"]
        self.center = store.ensure_hr_group(self.path, str(self.tmp / "roles"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def view(self):
        return org.org_view(store.load(self.path))

    def test_default_positions_departments_and_candidates(self):
        card = {
            "id": "qa-candidate-1", "name": "测试候补", "industry": "iot", "family": "qa",
            "specialty": "automation", "seniority": "mid",
            "skills": ["自动化"], "duties": ["写测试"], "cannot": [],
            "quote": "先复现。", "tools": ["read"],
        }
        hire = store.record_hire(self.path, self.center["id"], "招测试", card)
        store.decide_hire(self.path, hire["id"], False, note="不符合")
        view = self.view()
        self.assertTrue(any(p["id"] == "quality_manager" for p in view["positions"]))
        self.assertTrue(any(d["name"] == "开发部门" for d in view["departments"]))
        self.assertTrue(any(d["name"] == "测试部门" for d in view["departments"]))
        employees = {row["roleId"]: row for row in view["employees"]}
        self.assertEqual(employees["pm"]["positionName"], "PM")
        self.assertEqual(employees["dev-manager"]["positionName"], "研发经理")
        self.assertEqual(employees["backend"]["departmentName"], "开发部门")
        self.assertEqual(employees["qa"]["positionName"], "测试工程师")
        self.assertEqual(employees["qa"]["departmentName"], "测试部门")
        self.assertEqual(len(view["candidates"]), 1)
        self.assertEqual(view["candidates"][0]["status"], "candidate")
        self.assertEqual(view["candidates"][0]["positionName"], "测试工程师")

    def test_boss_appoints_position_and_department_follows(self):
        view = store.mutate(self.path, lambda doc: org.appoint(doc, "backend", "qa_engineer"))
        row = next(item for item in view["employees"] if item["roleId"] == "backend")
        self.assertEqual(row["positionId"], "qa_engineer")
        self.assertEqual(row["positionName"], "测试工程师")
        self.assertEqual(row["departmentName"], "测试部门")
        saved = store.load(self.path)
        self.assertEqual(saved["appointments"]["backend"]["positionId"], "qa_engineer")
        self.assertEqual(saved["appointments"]["backend"]["appointedBy"], "boss")

    def test_layoff_moves_card_to_pool_and_removes_from_groups(self):
        before = org.org_view(store.load(self.path))
        self.assertTrue(any(row["roleId"] == "backend" for row in before["employees"]))
        view = store.mutate(self.path, lambda doc: org.layoff(doc, "backend", "业务收缩"))
        self.assertFalse(any(row["roleId"] == "backend" for row in view["employees"]))
        left = next(row for row in view["leftEmployees"] if row["roleId"] == "backend")
        self.assertEqual(left["status"], "left")
        self.assertEqual(left["positionId"], "developer")
        saved = store.load(self.path)
        # 角色卡没有删除，仍然存在于注册表中
        self.assertTrue(store.is_role(saved, "backend"))
        # 所有群成员都移除了他
        self.assertFalse(any(
            member["role"] == "backend"
            for group in saved["groups"]
            for member in group["members"]
        ))
        # 裁员后不能再被拉回群里
        with self.assertRaises(store.StoreError) as caught:
            store.add_member(self.path, self.gid, "backend")
        self.assertEqual(caught.exception.code, "EMPLOYEE_LEFT")

    def test_layoff_rejects_busy_or_open_task_employee(self):
        def set_state(doc):
            member = next(item for item in store.find_group(doc, self.gid)["members"]
                          if item.get("role") == "backend")
            member["state"] = "working"
        store.mutate(self.path, set_state)
        with self.assertRaises(store.StoreError) as caught:
            store.mutate(self.path, lambda doc: org.layoff(doc, "backend"))
        self.assertEqual(caught.exception.code, "EMPLOYEE_BUSY")
        # 复原成员状态后，挂一张未收口任务也要拦住
        store.mutate(self.path, lambda doc: [
            member.update({"state": "idle"})
            for member in store.find_group(doc, self.gid)["members"]
            if member.get("role") == "backend"
        ])
        store.mutate(self.path, lambda doc: doc.setdefault("tasks", []).append({
            "id": "t-900", "groupId": self.gid, "owner": "backend",
            "status": "running", "title": "未完成",
        }))
        with self.assertRaises(store.StoreError) as caught:
            store.mutate(self.path, lambda doc: org.layoff(doc, "backend"))
        self.assertEqual(caught.exception.code, "EMPLOYEE_HAS_TASKS")

    def test_hr_evaluation_threshold_70_and_delete_guard(self):
        store.mutate(self.path, lambda doc: org.layoff(doc, "backend"))
        with self.assertRaises(store.StoreError):
            store.mutate(self.path, lambda doc: org.evaluate(doc, "backend", 101))
        view = store.mutate(
            self.path, lambda doc: org.evaluate(doc, "backend", 70, "后续 Modbus 项目要复用")
        )
        row = next(item for item in view["leftEmployees"] if item["roleId"] == "backend")
        self.assertTrue(row["evaluation"]["keep"])
        self.assertEqual(row["evaluation"]["probability"], 70)
        with self.assertRaises(store.StoreError) as caught:
            store.mutate(self.path, lambda doc: org.delete_pool_entry(doc, "backend"))
        self.assertEqual(caught.exception.code, "POOL_MUST_KEEP")
        # 低于 70% 则不保留，HR 可以删除
        view = store.mutate(self.path, lambda doc: org.evaluate(doc, "backend", 40, "用不上"))
        row = next(item for item in view["leftEmployees"] if item["roleId"] == "backend")
        self.assertFalse(row["evaluation"]["keep"])
        view = store.mutate(self.path, lambda doc: org.delete_pool_entry(doc, "backend"))
        self.assertFalse(any(item["roleId"] == "backend" for item in view["pool"]["entries"]))

    def test_hired_role_layoff_and_delete_removes_from_registry(self):
        card = {
            "id": "temp-backend-1", "name": "临时后端", "industry": "iot", "family": "backend",
            "specialty": "iot", "seniority": "mid", "skills": ["Node"],
            "duties": ["接口"], "cannot": [], "quote": "先跑通。", "tools": ["read"],
        }
        hire = store.record_hire(self.path, self.gid, "后端", card)
        result = store.decide_hire(self.path, hire["id"], True, self.gid)
        role_id = result["role"]["id"]
        store.mutate(self.path, lambda doc: org.layoff(doc, role_id, "项目结束"))
        self.assertIn(role_id, store.load(self.path)["roles"])
        store.mutate(self.path, lambda doc: org.evaluate(doc, role_id, 20, "不需要"))
        store.mutate(self.path, lambda doc: org.delete_pool_entry(doc, role_id))
        self.assertNotIn(role_id, store.load(self.path)["roles"])
        self.assertNotIn(role_id, store.all_role_cards(store.load(self.path)))

    def test_public_roster_is_in_every_role_prompt_with_positions(self):
        doc = store.load(self.path)
        group = store.find_group(doc, self.gid)
        roster = org.public_roster(doc, group)
        by_role = {row["roleId"]: row for row in roster}
        self.assertEqual(by_role["pm"]["positionName"], "PM")
        self.assertEqual(by_role["dev-manager"]["positionName"], "研发经理")
        self.assertEqual(by_role["backend"]["departmentName"], "开发部门")
        cto_prompt = runtime._prompt(group, "cto", "评估新项目", None, doc)
        self.assertIn("本群公开名册", cto_prompt)
        self.assertIn("@pm", cto_prompt)
        self.assertIn("岗位：PM", cto_prompt)
        self.assertIn("岗位：研发经理", cto_prompt)
        backend_prompt = runtime._prompt(group, "backend", "实现功能", None, doc)
        self.assertIn("本群公开名册", backend_prompt)
        self.assertIn("@dev-manager", backend_prompt)

    def test_quality_manager_role_and_qa_reporting_line(self):
        card = {
            "id": "quality-manager", "name": "质量经理", "title": "质量经理 · 测试负责人",
            "industry": "general", "family": "qa", "specialty": "management",
            "skills": ["测试策略", "测试用例", "质量门禁"],
            "duties": ["测试计划", "测试用例评审", "分配测试任务给 QA", "测试报告"],
            "cannot": ["改产品代码"], "tools": ["read", "write(tests)"],
            "quote": "先保证用例覆盖。", "searchable": False,
        }
        store.add_hired_role(self.path, card, self.gid)
        store.mutate(self.path, lambda d: org.appoint(d, "quality-manager", "quality_manager"))
        doc = store.load(self.path)
        group = store.find_group(doc, self.gid)
        self.assertEqual(hierarchy.parent_of(doc, self.gid, "quality-manager"), "cto")
        self.assertEqual(hierarchy.parent_of(doc, self.gid, "qa"), "quality-manager")
        self.assertTrue(hierarchy.is_direct(doc, self.gid, "quality-manager", "pm"))
        self.assertTrue(hierarchy.is_direct(doc, self.gid, "quality-manager", "dev-manager"))
        roster = {row["roleId"]: row for row in org.public_roster(doc, group)}
        self.assertEqual(roster["quality-manager"]["positionName"], "质量经理")
        self.assertEqual(roster["quality-manager"]["departmentName"], "测试部门")
        qm_prompt = runtime._prompt(group, "quality-manager", "编写测试用例", None, doc)
        self.assertIn("测试报告不走评审", qm_prompt)
        qa_prompt = runtime._prompt(group, "qa", "执行测试任务", None, doc)
        self.assertIn("你归质量经理管理", qa_prompt)


class OrgHttp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="org-http-"))
        cls.path = cls.tmp / "groups.json"
        store.save(cls.path, store.default_doc())
        group = store.create_group(cls.path, "组织测试", str(cls.tmp / "ws"), root=str(cls.tmp))
        cls.gid = group["id"]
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

    def test_state_org_appoint_layoff_evaluate(self):
        status, state = self.http("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertIn("org", state)
        self.assertTrue(state["org"]["positions"])
        status, res = self.http("POST", "/api/org/appoint", {
            "roleId": "frontend", "positionId": "qa_engineer",
        })
        self.assertEqual(status, 200)
        self.assertTrue(any(
            row["roleId"] == "frontend" and row["positionId"] == "qa_engineer"
            for row in res["org"]["employees"]
        ))
        status, res = self.http("POST", "/api/org/layoff", {
            "roleId": "frontend", "note": "转岗失败",
        })
        self.assertEqual(status, 200)
        self.assertTrue(any(row["roleId"] == "frontend" for row in res["org"]["leftEmployees"]))
        status, res = self.http("POST", "/api/org/evaluate", {
            "roleId": "frontend", "probability": 30, "note": "不用",
        })
        self.assertEqual(status, 200)
        row = next(item for item in res["org"]["leftEmployees"] if item["roleId"] == "frontend")
        self.assertFalse(row["evaluation"]["keep"])
        status, res = self.http("POST", "/api/org/pool/delete", {"roleId": "frontend"})
        self.assertEqual(status, 200)
        self.assertFalse(any(row["roleId"] == "frontend" for row in res["org"]["pool"]["entries"]))


class OrgUiContract(unittest.TestCase):
    def test_ui_markers(self):
        html = (APP / "index.html").read_text(encoding="utf-8")
        src = (APP / "app.js").read_text(encoding="utf-8")
        css = (APP / "styles.css").read_text(encoding="utf-8")
        for marker in (
            'id="btn-employees"', 'id="org-overlay"', 'id="btn-org-employees"',
            'id="btn-org-departments"', 'id="talent-position"', 'id="talent-status"',
        ):
            self.assertIn(marker, html)
        # 团队入口和团队弹层已从界面移除，用员工/部门组织架构替代
        self.assertNotIn('id="btn-team"', html)
        self.assertNotIn('id="team-overlay"', html)
        for text in ("openOrg", "renderOrg", "appointEmployee", "layoffEmployee",
                     "evaluatePool", "deletePoolEntry", "orgEmployee", "/api/org/appoint",
                     "/api/org/layoff", "/api/org/evaluate"):
            self.assertIn(text, src)
        self.assertIn('id="roster-caption"', html)
        for text in ("in_meeting", "会议中", "STAGE_LABELS", "workflow: kind === 'project'"):
            self.assertIn(text, src)
        self.assertIn(".org-emp-grid", css)
        self.assertIn(".org-dept-grid", css)


if __name__ == "__main__":
    unittest.main()
