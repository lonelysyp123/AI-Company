"""M4 回归：人才池、匹配、校验、招聘状态机、人才中心与 UI 契约。"""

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
PY = sys.executable
sys.path.insert(0, str(APP))
import runtime  # noqa: E402
import server  # noqa: E402
import store  # noqa: E402
import talent  # noqa: E402


def new_db(tag="m4"):
    d = TMP_ROOT / f"tests-tmp-{tag}-{uuid.uuid4().hex[:8]}"
    d.mkdir(parents=True, exist_ok=True)
    path = d / "groups.json"
    store.save(path, store.default_doc())
    return d, path


def valid_card(**overrides):
    card = {
        "name": "视觉后端",
        "industry": "iot",
        "family": "backend",
        "specialty": "vision",
        "seniority": "senior",
        "skills": ["模型服务", "GPU 排队"],
        "duties": ["检测模型服务化", "推理任务调度"],
        "cannot": ["改前端契约", "动生产设备"],
        "quote": "模型跑得慢，先看队列。",
        "tools": ["read", "write"],
    }
    card.update(overrides)
    return card


class TalentPool(unittest.TestCase):
    def setUp(self):
        self.dir, self.path = new_db()
        self.group = store.create_group(
            self.path, "项目", str(self.dir / "ws"), root=str(self.dir)
        )
        self.center = store.ensure_hr_group(self.path, str(self.dir / "roles"))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def install(self, **overrides):
        doc = store.load(self.path)
        card = talent.validate_card(store.all_role_cards(doc), valid_card(**overrides))
        result = store.add_hired_role(self.path, card, self.group["id"])
        return result["role"]

    def test_registry_merges_builtin_and_hired(self):
        role = self.install()
        doc = store.load(self.path)
        self.assertTrue(store.is_role(doc, "backend"))
        self.assertTrue(store.is_role(doc, role["id"]))
        self.assertFalse(store.is_role(doc, "backend-vision"))
        self.assertEqual(store.role_card(doc, "backend")["name"], "后端")
        self.assertEqual(store.role_card(doc, role["id"])["origin"], "hired")
        self.assertEqual(store.role_card(doc, "ghost"), {})

    def test_builtin_cards_have_pool_fields(self):
        for role in ("pm", "backend", "frontend", "electrical", "qa", "hr", "cto"):
            card = store.ROLE_CARDS[role]
            self.assertIn("industry", card)
            self.assertIn("family", card)
            self.assertIn("specialty", card)
            self.assertIn("skills", card)
        self.assertFalse(store.ROLE_CARDS["cto"]["searchable"])
        self.assertFalse(store.ROLE_CARDS["hr"]["searchable"])

    def test_validate_card_rejects_task_specific_and_bad_industry(self):
        roles = store.all_role_cards(store.load(self.path))
        with self.assertRaises(store.StoreError) as ctx:
            talent.validate_card(roles, valid_card(name="修 T-12 的后端"))
        self.assertEqual(ctx.exception.code, "ROLE_TOO_TASK_SPECIFIC")

        ok = talent.validate_card(roles, valid_card(name="MQTT-2 接入", industry="iot"))
        self.assertEqual(ok["id"], "iot-backend-vision")

        with self.assertRaises(store.StoreError) as ctx2:
            talent.validate_card(roles, valid_card(industry=""))
        self.assertEqual(ctx2.exception.code, "INDUSTRY_REQUIRED")

        with self.assertRaises(store.StoreError) as ctx3:
            talent.validate_card(roles, valid_card(industry="general"))
        self.assertEqual(ctx3.exception.code, "INDUSTRY_REQUIRED")

        with self.assertRaises(store.StoreError) as ctx4:
            talent.validate_card(roles, valid_card(specialty="dataviz"))
        self.assertEqual(ctx4.exception.code, "SPECIALTY_FAMILY_MISMATCH")

    def test_validate_card_fields_tools_and_duplicate(self):
        roles = store.all_role_cards(store.load(self.path))
        with self.assertRaises(store.StoreError) as ctx:
            talent.validate_card(roles, valid_card(tools=["git push"]))
        self.assertEqual(ctx.exception.code, "TOOLS_FORBIDDEN")

        with self.assertRaises(store.StoreError) as ctx2:
            talent.validate_card(roles, valid_card(duties=["只有一条"]))
        self.assertEqual(ctx2.exception.code, "ROLE_FIELD_INVALID")

        self.install()
        # 同专精多角色：第二个不再判 ROLE_EXISTS，而是自动加序号
        second = talent.validate_card(store.all_role_cards(store.load(self.path)), valid_card())
        self.assertEqual(second["id"], "iot-backend-vision-2")
        self.assertEqual(second["baseId"], "iot-backend-vision")
        self.assertEqual(second["specialty"], "vision")

    def test_pool_view_used_in_busy_and_counts(self):
        role = self.install()
        store.set_member_state(self.path, self.group["id"], role["id"], "working", "T-1")
        pool = store.pool_view(store.load(self.path))
        rows = {row["roleId"]: row for row in pool["roles"]}
        self.assertIn(self.group["id"], rows[role["id"]]["usedIn"])
        self.assertTrue(rows[role["id"]]["busy"])
        self.assertEqual(pool["counts"]["hired"], 1)
        self.assertEqual(pool["counts"]["activeHired"], 1)
        self.assertEqual(pool["counts"]["limit"], 12)

    def test_score_gate_and_general_industry(self):
        roles = {row["roleId"]: row for row in store.pool_view(store.load(self.path))["roles"]}
        need = {"industry": "iot", "family": "backend"}
        matches = [m for m in talent.search(roles, need) if m["roleId"] == "backend"]
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["score"], 82)
        self.assertFalse(any(m["roleId"] == "qa" for m in talent.search(roles, need)))

    def test_specialty_and_skill_mismatch_are_capped(self):
        self.install(name="物联网后端", specialty="iot", skills=["Modbus", "MQTT"])
        self.install(name="视觉后端")
        doc = store.load(self.path)
        roles = {row["roleId"]: row for row in store.pool_view(doc)["roles"]}
        need = {"industry": "iot", "family": "backend", "specialty": "vision"}
        by_id = {m["roleId"]: m for m in talent.search(roles, need, limit=20)}
        self.assertEqual(by_id["iot-backend-vision"]["score"], 100)
        self.assertLessEqual(by_id["iot-backend-iot"]["score"], 69)

        need2 = {"family": "backend", "skills": ["Modbus"]}
        by_id2 = {m["roleId"]: m for m in talent.search(roles, need2, limit=20)}
        self.assertEqual(by_id2["iot-backend-iot"]["score"], 100)
        self.assertLessEqual(by_id2["iot-backend-vision"]["score"], 69)

    def test_search_deterministic_when_busy(self):
        role = self.install()
        need = {"industry": "iot", "family": "backend", "specialty": "vision"}
        before = {m["roleId"]: m["score"] for m in talent.search(
            {row["roleId"]: row for row in store.pool_view(store.load(self.path))["roles"]}, need)}
        store.set_member_state(self.path, self.group["id"], role["id"], "working", "T-2")
        rows = {row["roleId"]: row for row in store.pool_view(store.load(self.path))["roles"]}
        after = {m["roleId"]: m["score"] for m in talent.search(rows, need)}
        self.assertEqual(before[role["id"]], after[role["id"]])
        self.assertTrue(rows[role["id"]]["busy"])

    def test_parse_need_synonyms(self):
        need, missing = talent.parse_need("要个懂 Modbus 的后端")
        self.assertEqual(need["industry"], "iot")
        self.assertEqual(need["family"], "backend")
        self.assertIn("modbus", need["skills"])
        self.assertEqual(missing, [])

        need2, _ = talent.parse_need("储能电气，懂配电")
        self.assertEqual(need2["industry"], "electrical")
        self.assertEqual(need2["specialty"], "storage")

    def test_hire_state_machine_and_idempotency(self):
        doc = store.load(self.path)
        card = talent.validate_card(store.all_role_cards(doc), valid_card())
        hire = store.record_hire(self.path, self.center["id"], "要个视觉后端", card)
        self.assertEqual(hire["state"], "pending")

        approved = store.decide_hire(self.path, hire["id"], True, self.group["id"])
        self.assertEqual(approved["hire"]["state"], "approved")
        repeat = store.decide_hire(self.path, hire["id"], True, self.group["id"])
        self.assertTrue(repeat.get("idempotent"))
        self.assertEqual(repeat["role"]["id"], card["id"])

        with self.assertRaises(store.StoreError) as ctx:
            store.decide_hire(self.path, hire["id"], False)
        self.assertEqual(ctx.exception.code, "HIRE_NOT_PENDING")

        other = store.record_hire(self.path, self.center["id"], "另一个", dict(card, id="x"))
        rejected = store.decide_hire(self.path, other["id"], False)
        self.assertEqual(rejected["hire"]["state"], "rejected")
        with self.assertRaises(store.StoreError) as ctx2:
            store.decide_hire(self.path, other["id"], True)
        self.assertEqual(ctx2.exception.code, "HIRE_NOT_PENDING")

    def test_hire_limit_counts_only_active(self):
        store.mutate(self.path, lambda doc: doc.setdefault("settings", {}).__setitem__("maxHiredRoles", 1))
        first = self.install()
        doc = store.load(self.path)
        card = talent.validate_card(
            store.all_role_cards(doc),
            valid_card(name="物联网二", specialty="iot", skills=["Modbus"]),
        )
        hire = store.record_hire(self.path, self.center["id"], "再要一个", card)
        with self.assertRaises(store.StoreError) as ctx:
            store.decide_hire(self.path, hire["id"], True, self.group["id"])
        self.assertEqual(ctx.exception.code, "HIRE_LIMIT")

        # 停用不占额度：停掉第一个后，第二个可以入职；再恢复第一个则超限
        store.set_role_active(self.path, first["id"], False)
        approved = store.decide_hire(self.path, hire["id"], True, self.group["id"])
        self.assertEqual(approved["hire"]["state"], "approved")
        with self.assertRaises(store.StoreError) as ctx2:
            store.set_role_active(self.path, first["id"], True)
        self.assertEqual(ctx2.exception.code, "HIRE_LIMIT")

    def test_hr_group_unique_and_project_excludes_hr(self):
        again = store.ensure_hr_group(self.path, str(self.dir / "roles"))
        self.assertEqual(again["id"], self.center["id"])
        doc = store.load(self.path)
        self.assertEqual([m["role"] for m in store.find_group(doc, self.center["id"])["members"]],
                         ["user", "cto", "hr"])
        self.assertNotIn("hr", [m["role"] for m in self.group["members"]])

    def test_approve_is_atomic_and_onboards(self):
        store.set_paused(self.path, True)
        doc = store.load(self.path)
        card = talent.validate_card(store.all_role_cards(doc), valid_card())
        hire = store.record_hire(self.path, self.center["id"], "要个视觉后端", card)
        result = store.decide_hire(self.path, hire["id"], True, self.group["id"])

        doc = store.load(self.path)
        group = store.find_group(doc, self.group["id"])
        self.assertIn(card["id"], [m["role"] for m in group["members"]])
        self.assertIn(card["id"], doc["roles"])

        runtime.onboard_role(self.path, self.group["id"], card["id"], "入职")
        doc = store.load(self.path)
        tags = [m["tag"] for m in store.find_group(doc, self.group["id"])["messages"]]
        self.assertIn("ONBOARD", tags)
        self.assertTrue(any(q["role"] == "cto" and q["groupId"] == self.group["id"]
                            for q in doc["queue"]))
        self.assertEqual(result["groupId"], self.group["id"])

    def test_retire_rules(self):
        role = self.install()
        store.set_member_state(self.path, self.group["id"], role["id"], "working", "T-3")
        with self.assertRaises(store.StoreError) as ctx:
            store.set_role_active(self.path, role["id"], False)
        self.assertEqual(ctx.exception.code, "ROLE_IN_USE")

        store.set_member_state(self.path, self.group["id"], role["id"], "idle", None)
        retired = store.set_role_active(self.path, role["id"], False)
        self.assertFalse(retired["active"])
        with self.assertRaises(store.StoreError) as ctx2:
            store.set_role_active(self.path, "backend", False)
        self.assertEqual(ctx2.exception.code, "ROLE_NOT_FOUND")

    def test_hire_tags_and_parsers(self):
        store.bind_role_session(self.path, self.center["id"], "hr", "sess-hr", "headless")
        assign = store.append_message(
            self.path, self.center["id"], "cto", "hr", "招聘：视觉后端", tag="ASSIGN"
        )
        message = store.append_message(
            self.path, self.center["id"], "hr", "cto", "ROLE_CARD: {}", tag="ROLE_CARD",
            via="sess-hr", task=assign["id"],
        )
        self.assertEqual(message["tag"], "ROLE_CARD")
        store.append_message(
            self.path, self.center["id"], "cto", "user", "已转人才中心", tag="HIRE"
        )
        parsed = talent.parse_hire_line(
            "HIRE: industry=iot; family=qa; specialty=hil; need=硬件在环; for=T-3"
        )
        self.assertEqual(parsed["industry"], "iot")
        self.assertEqual(parsed["family"], "qa")
        self.assertEqual(talent.parse_hire_line("industry=iot; family=qa")["family"], "qa")
        card = talent.parse_role_card('blah\nROLE_CARD: {"name": "a", "nested": {"x": 1}}\nend')
        self.assertEqual(card["nested"]["x"], 1)
        rec = talent.parse_recommend("RECOMMEND: roleId=backend; score=72; reasons=通用后端")
        self.assertEqual(rec["roleId"], "backend")
        self.assertEqual(rec["score"], 72)

    def test_unknown_role_becomes_clarify(self):
        doc = store.load(self.path)
        segments = runtime._normalize_targets(doc, [
            {"tag": "ASSIGN", "to": "backend-vision", "text": "做事"},
            {"tag": "ASSIGN", "to": "backend", "text": "查接口"},
        ])
        self.assertEqual(segments[0]["tag"], "CLARIFY")
        self.assertEqual(segments[0]["to"], "user")
        self.assertEqual(segments[1]["tag"], "ASSIGN")


class TalentHttp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir, cls.path = new_db("http")
        store.save(cls.path, store.default_doc())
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

    def test_pool_search_and_center(self):
        status, state = self.http("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertIn("pool", state)
        self.assertIn("taxonomy", state)

        status, pool = self.http("GET", "/api/pool")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(pool["counts"]["builtin"], 7)

        status, search = self.http("POST", "/api/talent/search", {"brief": "要个懂 Modbus 的后端"})
        self.assertEqual(status, 200)
        self.assertEqual(search["need"]["industry"], "iot")

        status, first = self.http("POST", "/api/talent/center", {})
        status2, second = self.http("POST", "/api/talent/center", {})
        self.assertEqual(status, 200)
        self.assertEqual(status2, 200)
        self.assertEqual(first["group"]["id"], second["group"]["id"])


class TalentUiContract(unittest.TestCase):
    def test_ui_and_routes_present(self):
        html = (APP / "index.html").read_text(encoding="utf-8")
        src = (APP / "app.js").read_text(encoding="utf-8")
        server_src = (APP / "server.py").read_text(encoding="utf-8")
        css = (APP / "styles.css").read_text(encoding="utf-8")
        for marker in ('id="btn-pool"', 'id="btn-hr"', 'id="talent-overlay"',
                       'id="hire-bar"', 'id="talent-grid"', 'id="talent-detail"'):
            self.assertIn(marker, html)
        self.assertIn("renderHireBar", src)
        self.assertIn("openTalent", src)
        self.assertIn("/api/hire/accept", src)
        self.assertIn("/api/hire/approve", src)
        self.assertIn("/api/talent/center", src)
        for route in ("/api/pool", "/api/talent/search", "/api/hire/approve", "/api/roles/status"):
            self.assertIn(route, server_src)
        self.assertIn(".talent-overlay", css)
        for tag in ("HIRE", "RECOMMEND", "ROLE_CARD", "ONBOARD"):
            self.assertIn(tag, src)


if __name__ == "__main__":
    unittest.main()
