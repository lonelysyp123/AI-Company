"""角色成长第一阶段：自动起草 → CTO/BOSS 确认 → append-only 实践手册 → 版本化注入。"""

from __future__ import annotations

import shutil
import sys
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
sys.path.insert(0, str(APP))

import governance  # noqa: E402
import role_docs  # noqa: E402
import role_growth  # noqa: E402
import server  # noqa: E402
import store  # noqa: E402


class GrowthBase(unittest.TestCase):
    def setUp(self):
        self.dir = ROOT / "data" / f"tests-tmp-growth-{uuid.uuid4().hex[:8]}"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "groups.json"
        self.ws = self.dir / "ws"
        self.ws.mkdir()
        store.save(self.path, store.default_doc())
        self.group = store.create_group(
            self.path, "成长测试", str(self.ws), root=str(self.dir)
        )
        self.gid = self.group["id"]

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def load(self):
        return store.load(self.path)


class AutoDraft(GrowthBase):
    def test_qa_failure_creates_one_pending_proposal_per_event(self):
        task = {"id": "t-9", "owner": "backend", "title": "修复连接失败提示", "kind": "implementation"}
        store.mutate(self.path, lambda d: governance.capture_qa_failure(d, task, ["提示被核心已断开覆盖"]))
        growth = role_growth.view(self.load())
        self.assertEqual(growth["counts"]["pending"], 1)
        proposal = growth["pending"][0]
        self.assertEqual(proposal["roleId"], "backend")
        self.assertEqual(proposal["source"], "qa_failure")
        self.assertEqual(proposal["sourceRef"], "t-9")
        self.assertEqual(proposal["evidence"], ["t-9"])
        self.assertIn("提示被核心已断开覆盖", proposal["body"])
        self.assertIn("QA 验收失败", proposal["sourceLabel"])
        self.assertEqual(proposal["status"], "pending")
        # 草稿不是生效条目：实践手册为空、提示词里没有它
        self.assertNotIn("backend", growth["profiles"])
        self.assertNotIn("岗位实践手册", governance.learning_context(self.load(), "backend", "修复连接失败提示"))

        # 同一事件重复捕获不重复起草
        store.mutate(self.path, lambda d: governance.capture_qa_failure(d, task, ["提示被核心已断开覆盖"]))
        again = role_growth.view(self.load())
        self.assertEqual([p["id"] for p in again["pending"]], [proposal["id"]])
        self.assertEqual(again["pending"][0]["revision"], 1)

        # 同一任务再次失败并带来新缺陷：仍是一条草稿，但内容合并、revision 增加
        store.mutate(self.path, lambda d: governance.capture_qa_failure(d, task, ["重连后状态没有复位"]))
        merged = role_growth.view(self.load())["pending"][0]
        self.assertEqual(merged["id"], proposal["id"])
        self.assertEqual(merged["revision"], 2)
        self.assertIn("提示被核心已断开覆盖", merged["body"])
        self.assertIn("重连后状态没有复位", merged["body"])

        # 新任务 = 新事件 = 新草稿
        task2 = {"id": "t-10", "owner": "backend", "title": "补连接状态回归", "kind": "implementation"}
        store.mutate(self.path, lambda d: governance.capture_qa_failure(d, task2, ["没有回归用例"]))
        self.assertEqual(role_growth.view(self.load())["counts"]["pending"], 2)

    def test_approved_review_creates_pending_growth_for_author(self):
        payload = {
            "groupId": self.gid, "type": "requirements", "title": "需求规格说明书",
            "author": "pm", "content": "# v1\n目标：交付。",
        }
        doc_id = store.mutate(self.path, lambda d: governance.create_document(d, payload))["id"]
        store.mutate(self.path, lambda d: governance.submit_document(d, doc_id, "pm"))
        store.mutate(self.path, lambda d: governance.cast_vote(d, doc_id, "cto", "changes", ["缺少验收标准"]))
        store.mutate(self.path, lambda d: governance.cast_vote(d, doc_id, "dev-manager", "changes", ["错误码没写清"]))
        store.mutate(self.path, lambda d: governance.copy_document(d, doc_id, "pm"))
        store.mutate(self.path, lambda d: governance.update_version(d, doc_id, None, "# v2\n已补充验收标准与错误码"))
        store.mutate(self.path, lambda d: governance.submit_document(d, doc_id, "pm"))
        store.mutate(self.path, lambda d: governance.cast_vote(d, doc_id, "cto", "approve"))
        store.mutate(self.path, lambda d: governance.cast_vote(d, doc_id, "dev-manager", "approve"))
        doc = self.load()
        pending = role_growth.view(doc)["pending"]
        mine = [p for p in pending if p["roleId"] == "pm"]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["source"], "document_review")
        self.assertIn("需求规格说明书评审经验", mine[0]["title"])
        self.assertIn("验收标准", mine[0]["body"])
        self.assertIn("错误码没写清", mine[0]["body"])
        self.assertIn(doc_id, mine[0]["evidence"])
        # 角色卡正文仍保持干净（成长层独立）
        self.assertNotIn("错误码没写清", str(store.role_card(doc, "pm")))
        self.assertNotIn(mine[0]["title"], str(store.role_card(doc, "pm")))
        # 草稿阶段不注入
        self.assertNotIn("岗位实践手册", governance.learning_context(doc, "pm", "需求规格说明书评审"))

    def test_backfill_existing_skills_is_idempotent(self):
        doc = self.load()
        doc["skills"] = [
            {"id": "s-1", "roleId": "frontend", "title": "QA 缺陷经验：报警页", "body": "- 改报警页同步看配置页",
             "tags": ["QA缺陷"], "source": "qa_failure", "evidence": ["t-99"], "status": "active"},
            {"id": "s-2", "roleId": "frontend", "title": "手动技能", "body": "- 不应自动起草",
             "tags": [], "source": "manual", "evidence": [], "status": "active"},
        ]
        created = role_growth.backfill_from_skills(doc)
        self.assertEqual(created, ["gp-1"])
        self.assertEqual(len(role_growth.view(doc)["pending"]), 1)
        self.assertEqual(role_growth.view(doc)["pending"][0]["roleId"], "frontend")
        self.assertEqual(role_growth.backfill_from_skills(doc), [])
        self.assertEqual(len(role_growth.view(doc)["pending"]), 1)


class ReviewFlow(GrowthBase):
    def _manual(self, role="frontend", title="报警页改动检查配置页", body="- 改报警页时同步检查配置页\n- 提交前附两页截图"):
        doc = self.load()
        proposal = role_growth.propose_manual(doc, {
            "roleId": role, "title": title, "body": body, "tags": ["QA缺陷", "报警页"], "evidence": ["t-99", "t-160"],
        })
        store.save(self.path, doc)
        return proposal["id"]

    def test_accept_is_versioned_append_only_and_reaches_prompt_and_markdown(self):
        first_id = self._manual()
        doc = self.load()
        first = role_growth.accept_proposal(doc, first_id, "user", note="真实缺陷，采纳")
        self.assertEqual(first["entry"]["id"], "pg-1")
        self.assertEqual(first["entry"]["version"], 1)
        self.assertEqual(first["entry"]["addedBy"], "user")
        self.assertEqual(first["profile"]["version"], 1)
        self.assertEqual(first["proposal"]["status"], "accepted")
        self.assertEqual(first["proposal"]["finalTitle"], "报警页改动检查配置页")
        self.assertEqual(first["reviewerLabel"], "BOSS")
        # 待审草稿不生效
        pending_id = role_growth.propose_manual(doc, {
            "roleId": "frontend", "title": "还没确认的草稿", "body": "- 不应出现在提示词或角色说明",
        })["id"]
        store.save(self.path, doc)
        doc = self.load()
        ctx = governance.learning_context(doc, "frontend", "修改报警页和配置页")
        self.assertIn("岗位实践手册", ctx)
        self.assertIn("报警页改动检查配置页", ctx)
        self.assertIn("改报警页时同步检查配置页", ctx)
        self.assertNotIn("还没确认的草稿", ctx)
        md = role_docs.role_document(doc, "frontend")["markdown"]
        self.assertIn("## 实践手册（v1）", md)
        self.assertIn("### pg-1 · 报警页改动检查配置页", md)
        self.assertIn("确认人：BOSS", md)
        self.assertIn("证据：t-99、t-160", md)
        self.assertNotIn("还没确认的草稿", md)

        # 修订后采纳 + 第二版：旧条目不变，只追加
        doc = self.load()
        snapshot = dict(doc["roleGrowth"]["profiles"]["frontend"]["entries"][0])
        second = role_growth.accept_proposal(
            doc, pending_id, "cto", title="已修订标题", body="- 修订后的做法", note="改短一点"
        )
        self.assertEqual(second["entry"]["id"], "pg-2")
        self.assertEqual(second["entry"]["version"], 2)
        self.assertEqual(second["entry"]["addedBy"], "cto")
        self.assertEqual(second["proposal"]["finalTitle"], "已修订标题")
        history = doc["roleGrowth"]["profiles"]["frontend"]["history"]
        self.assertEqual([h["version"] for h in history], [1, 2])
        self.assertTrue(history[1]["edited"])
        self.assertEqual(history[1]["note"], "改短一点")
        self.assertEqual(doc["roleGrowth"]["profiles"]["frontend"]["entries"][0], snapshot)
        store.save(self.path, doc)
        md2 = role_docs.role_document(self.load(), "frontend")["markdown"]
        self.assertIn("## 实践手册（v2）", md2)
        self.assertIn("### pg-1 · 报警页改动检查配置页", md2)
        self.assertIn("### pg-2 · 已修订标题", md2)
        self.assertIn("确认人：CTO", md2)
        ctx2 = governance.learning_context(self.load(), "frontend", "顶栏样式")
        self.assertIn("岗位实践手册", ctx2)
        # 最多注入 3 条
        self.assertLessEqual(ctx2.count(" · 实践 v"), 3)

    def test_only_cto_or_boss_can_decide_and_decisions_are_final(self):
        pid = self._manual()
        for bad in ("backend", "qa", "hr", ""):
            doc = self.load()
            with self.assertRaises(store.StoreError) as caught:
                role_growth.accept_proposal(doc, pid, bad)
            self.assertEqual(caught.exception.code, "REVIEWER_NOT_ALLOWED")
            self.assertEqual(role_growth.view(self.load())["pending"][0]["id"], pid)
        # 别名 boss → user；确认后不可重复处理
        doc = self.load()
        result = role_growth.accept_proposal(doc, pid, "boss")
        self.assertEqual(result["by"], "user")
        with self.assertRaises(store.StoreError) as caught:
            role_growth.accept_proposal(doc, pid, "cto")
        self.assertEqual(caught.exception.code, "PROPOSAL_ALREADY_DECIDED")
        store.save(self.path, doc)
        # 已驳回的不能再次采纳/驳回
        doc = self.load()
        pid2 = role_growth.propose_manual(doc, {"roleId": "qa", "title": "重复跑全量", "body": "- 每次都全量回归"})["id"]
        rejected = role_growth.reject_proposal(doc, pid2, "cto", note="成本太高，先不采纳")
        self.assertEqual(rejected["proposal"]["status"], "rejected")
        self.assertEqual(rejected["proposal"]["decidedBy"], "cto")
        for func in (role_growth.accept_proposal, role_growth.reject_proposal):
            with self.assertRaises(store.StoreError) as caught:
                func(doc, pid2, "user")
            self.assertEqual(caught.exception.code, "PROPOSAL_ALREADY_DECIDED")
        view = role_growth.view(doc)
        self.assertEqual(view["counts"]["accepted"], 1)
        self.assertEqual(view["counts"]["rejected"], 1)
        self.assertEqual(view["counts"]["pending"], 0)
        self.assertEqual(view["profiles"]["frontend"]["version"], 1)
        self.assertNotIn("qa", view["profiles"])
        self.assertNotIn("重复跑全量", governance.learning_context(doc, "qa", "回归"))

    def test_validation_and_duplicate_titles_keep_proposal_pending(self):
        pid = self._manual()
        doc = self.load()
        for bad_title, bad_body in (("", None), ("   ", None), (None, ""), (None, " \n - \n"), ("标" * 121, None), (None, "长" * 2001)):
            kwargs = {}
            if bad_title is not None:
                kwargs["title"] = bad_title
            if bad_body is not None:
                kwargs["body"] = bad_body
            with self.assertRaises(store.StoreError) as caught:
                role_growth.accept_proposal(doc, pid, "user", **kwargs)
            self.assertEqual(caught.exception.code, "GROWTH_FIELD_INVALID")
        role_growth.accept_proposal(doc, pid, "user")
        dup = role_growth.propose_manual(doc, {"roleId": "frontend", "title": "  报警页改动检查配置页  ", "body": "- 重复内容"})["id"]
        with self.assertRaises(store.StoreError) as caught:
            role_growth.accept_proposal(doc, dup, "user")
        self.assertEqual(caught.exception.code, "ENTRY_EXISTS")
        self.assertEqual(role_growth.view(doc)["pending"][0]["id"], dup)
        for payload in (
            {"roleId": "ghost", "title": "x", "body": "- y"},
            {"roleId": "user", "title": "x", "body": "- y"},
            {"roleId": "frontend", "title": "", "body": "- y"},
            {"roleId": "frontend", "title": "x", "body": ""},
        ):
            with self.assertRaises(store.StoreError):
                role_growth.propose_manual(doc, payload)
        with self.assertRaises(store.StoreError) as caught:
            role_growth.accept_proposal(doc, "gp-999", "user")
        self.assertEqual(caught.exception.code, "PROPOSAL_NOT_FOUND")

    def test_body_is_normalized_to_bullets(self):
        doc = self.load()
        p = role_growth.propose_manual(doc, {
            "roleId": "backend", "title": "  接口改动  先查调用方 ", "body": "第一行\r\n• 第二行\n\n- 第三行",
        })
        self.assertEqual(p["title"], "接口改动 先查调用方")
        self.assertEqual(p["body"], "- 第一行\n- 第二行\n- 第三行")

    def test_ui_and_api_contract_present(self):
        self.assertEqual(server.ROUTES.get(("GET", "/api/role-growth")), "api_role_growth")
        self.assertEqual(server.ROUTES.get(("POST", "/api/role-growth/accept")), "api_role_growth_accept")
        self.assertEqual(server.ROUTES.get(("POST", "/api/role-growth/reject")), "api_role_growth_reject")
        self.assertEqual(server.ROUTES.get(("POST", "/api/role-growth/propose")), "api_role_growth_propose")
        html = (APP / "index.html").read_text(encoding="utf-8")
        js = (APP / "app.js").read_text(encoding="utf-8")
        css = (APP / "styles.css").read_text(encoding="utf-8")
        server_src = (APP / "server.py").read_text(encoding="utf-8")
        self.assertIn('id="btn-gov-growth"', html)
        self.assertIn("角色成长", html)
        for marker in ("renderGrowthBody", "/api/role-growth/accept", "/api/role-growth/reject",
                       "data-growth-accept", "data-growth-reject", "待确认提案", "实践手册"):
            self.assertIn(marker, js)
        self.assertIn(".growth-item", css)
        self.assertIn("payload[\"roleGrowth\"] = role_growth.view(doc)", server_src)


if __name__ == "__main__":
    unittest.main()
