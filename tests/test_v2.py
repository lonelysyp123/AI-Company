"""虚拟公司 M1 回归（结构层 + HTTP 层）。"""

import json
import shutil
import subprocess
import sys
import time
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
TMP_ROOT = ROOT / "data" / "tests-tmp"
WS_ROOT = ROOT
PY = sys.executable
sys.path.insert(0, str(APP))
import store  # noqa: E402

# 整套测试会跑上百次角色运行：把每分钟额度上限调高，别被 27 次/分钟卡住
import runtime as _runtime  # noqa: E402

_runtime.set_quota_limit(100_000)


def new_db(tag="m1"):
    d = TMP_ROOT / f"{tag}-{uuid.uuid4().hex[:10]}"
    d.mkdir(parents=True)
    path = d / "groups.json"
    store.save(path, store.default_doc())
    return d, path


def http(port, method, path, body=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data, {"Content-Type": "application/json"}, method=method
    )
    try:
        with urllib.request.urlopen(req, timeout=6) as res:
            return res.status, res.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")


class GroupStore(unittest.TestCase):
    def setUp(self):
        self.dir, self.path = new_db()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_project_group_has_seven_members(self):
        g = store.create_group(self.path, "项目A", str(self.dir / "ws"), root=str(self.dir))
        self.assertEqual(len(g["members"]), len(store.ROLES))
        self.assertEqual([m["role"] for m in g["members"]], list(store.ROLES))
        self.assertEqual(g["kind"], "project")
        self.assertTrue(Path(g["workspace"]).is_dir(), "绑定工作区应被创建")

    def test_temp_group_only_boss_and_cto(self):
        g = store.create_group(
            self.path, "聊聊", str(self.dir / "ws2"), kind="temp", root=str(self.dir)
        )
        self.assertEqual([m["role"] for m in g["members"]], ["user", "cto"])

    def test_workspace_must_be_inside_root(self):
        outside = Path("C:/Windows")
        with self.assertRaises(store.StoreError) as ctx:
            store.create_group(self.path, "越界", str(outside), root=str(self.dir))
        self.assertEqual(ctx.exception.code, "WORKSPACE_OUT_OF_ROOT")

    def test_workspace_required_and_absolute(self):
        with self.assertRaises(store.StoreError) as ctx:
            store.create_group(self.path, "空", "", root=str(self.dir))
        self.assertEqual(ctx.exception.code, "WORKSPACE_REQUIRED")
        with self.assertRaises(store.StoreError) as ctx2:
            store.create_group(self.path, "相对", "some/dir", root=str(self.dir))
        self.assertEqual(ctx2.exception.code, "WORKSPACE_NOT_ABSOLUTE")

    def test_user_message_is_assigned_to_cto(self):
        gid = store.create_group(self.path, "项目", str(self.dir / "ws"), root=str(self.dir))["id"]
        msg = store.append_message(self.path, gid, "user", None, "登录页点不动")
        self.assertEqual(msg["assignedTo"], "cto")
        group = store.find_group(store.load(self.path), gid)
        cto = next(m for m in group["members"] if m["role"] == "cto")
        # 状态由真实运行驱动：消息落库本身不再假装「思考中」（否则自动派工失败会永远卡住）
        self.assertEqual(cto["state"], "idle")

    def test_cto_can_address_a_role(self):
        gid = store.create_group(self.path, "项目", str(self.dir / "ws"), root=str(self.dir))["id"]
        msg = store.append_message(self.path, gid, "cto", "backend", "查一下接口 500", tag="ASK")
        self.assertEqual(msg["to"], "backend")
        self.assertEqual(msg["tag"], "ASK")

    def test_member_state_and_validation(self):
        gid = store.create_group(self.path, "项目", str(self.dir / "ws"), root=str(self.dir))["id"]
        member = store.set_member_state(self.path, gid, "frontend", "working", "T-12 改样式")
        self.assertEqual(member["state"], "working")
        self.assertEqual(member["currentTask"], "T-12 改样式")
        with self.assertRaises(store.StoreError) as ctx:
            store.set_member_state(self.path, gid, "frontend", "dancing")
        self.assertEqual(ctx.exception.code, "STATE_INVALID")

    def test_member_step_progress_and_task_trace(self):
        """M3.3：角色显示第 N/M 步；消息带 task 便于时间线。"""
        gid = store.create_group(self.path, "进度", str(self.dir / "ws"), root=str(self.dir))["id"]
        member = store.set_member_state(
            self.path, gid, "frontend", "working", "T-3 第 2 步", step=2, max_steps=14
        )
        self.assertEqual((member["step"], member["maxSteps"]), (2, 14))
        assign = store.append_message(
            self.path, gid, "cto", "frontend", "T-3 改样式", tag="ASSIGN"
        )
        store.bind_role_session(self.path, gid, "frontend", "session-progress", "headless")
        message = store.append_message(
            self.path, gid, "frontend", "cto", "改了 app.js", tag="ACTION",
            via="session-progress", task=assign["id"],
        )
        self.assertEqual(message["task"], assign["id"])
        doc = store.load(self.path)
        group = store.find_group(doc, gid)
        traced = [m for m in group["messages"] if m.get("task") == assign["id"]]
        self.assertEqual(len(traced), 1)
        idle = store.set_member_state(self.path, gid, "frontend", "idle", None)
        self.assertIsNone(idle.get("step"), "空闲时应清掉步数")

    def test_role_message_requires_assigned_task(self):
        """M3.4 签名：角色发言必须挂在派给自己的 ASSIGN 任务上。"""
        gid = store.create_group(self.path, "签名", str(self.dir / "ws2"), root=str(self.dir))["id"]
        store.bind_role_session(self.path, gid, "pm", "session-pm-sign", "headless")
        with self.assertRaises(store.StoreError) as ctx:
            store.append_message(
                self.path, gid, "pm", "cto", "我理解了", tag="UNDERSTAND", via="session-pm-sign"
            )
        self.assertEqual(ctx.exception.code, "TASK_REQUIRED")

        assign = store.append_message(
            self.path, gid, "cto", "pm", "写需求基线", tag="ASSIGN"
        )
        ok = store.append_message(
            self.path, gid, "pm", "cto", "我理解了", tag="UNDERSTAND",
            via="session-pm-sign", task=assign["id"],
        )
        self.assertEqual(ok["task"], assign["id"])
        wrong = store.append_message(
            self.path, gid, "cto", "qa", "跑回归", tag="ASSIGN"
        )
        with self.assertRaises(store.StoreError) as ctx3:
            store.append_message(
                self.path, gid, "pm", "cto", "我理解了", tag="UNDERSTAND",
                via="session-pm-sign", task=wrong["id"],
            )
        self.assertEqual(ctx3.exception.code, "TASK_NOT_ASSIGNED")

    def test_audit_and_task_markdown(self):
        """M3.4：审计日志与任务回放导出。"""
        gid = store.create_group(self.path, "审计", str(self.dir / "ws3"), root=str(self.dir))["id"]
        assign = store.append_message(
            self.path, gid, "cto", "backend", "修接口 500", tag="ASSIGN"
        )
        store.append_audit(self.path, {"event": "run", "role": "backend", "task": assign["id"]})
        events = store.read_audit(self.path)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event"], "run")
        md = store.task_markdown(store.load(self.path), gid, assign["id"])
        self.assertIn("修接口 500", md)
        self.assertIn("## 时间线", md)

    def test_closed_group_rejects_messages(self):
        gid = store.create_group(self.path, "项目", str(self.dir / "ws"), root=str(self.dir))["id"]
        store.set_group_status(self.path, gid, "closed")
        with self.assertRaises(store.StoreError) as ctx:
            store.append_message(self.path, gid, "user", None, "还能说吗")
        self.assertEqual((ctx.exception.status, ctx.exception.code), (409, "GROUP_CLOSED"))


class DeleteGroup(unittest.TestCase):
    def setUp(self):
        self.dir, self.path = new_db("delete")
        self.first = store.create_group(
            self.path, "第一个", str(self.dir / "ws1"), root=str(self.dir)
        )
        self.second = store.create_group(
            self.path, "第二个", str(self.dir / "ws2"), root=str(self.dir)
        )
        store.set_active(self.path, self.second["id"])

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_delete_removes_group_and_picks_next_active(self):
        result = store.delete_group(self.path, self.second["id"])
        self.assertEqual(result["title"], "第二个")
        self.assertEqual(result["remaining"], 1)
        doc = store.load(self.path)
        self.assertEqual([g["id"] for g in doc["groups"]], [self.first["id"]])
        self.assertEqual(doc["activeGroupId"], self.first["id"], "删掉当前群后应切到下一个")

    def test_delete_keeps_workspace_files(self):
        ws = Path(self.second["workspace"])
        (ws / "keep.txt").write_text("别删我", encoding="utf-8")
        store.delete_group(self.path, self.second["id"])
        self.assertTrue((ws / "keep.txt").is_file(), "删除群聊不得动工作区文件")

    def test_delete_last_group_leaves_no_active(self):
        store.delete_group(self.path, self.first["id"])
        store.delete_group(self.path, self.second["id"])
        doc = store.load(self.path)
        self.assertEqual(doc["groups"], [])
        self.assertIsNone(doc["activeGroupId"])

    def test_delete_unknown_group(self):
        with self.assertRaises(store.StoreError) as ctx:
            store.delete_group(self.path, "g-999")
        self.assertEqual((ctx.exception.status, ctx.exception.code), (404, "GROUP_NOT_FOUND"))

    def test_cto_step_tags_accepted(self):
        """CTO 四步流程用 tag 表达：UNDERSTAND / CLARIFY / PLAN / RESULT。"""
        gid = store.create_group(self.path, "步骤", str(self.dir / "ws"), root=str(self.dir))["id"]
        for tag in ("UNDERSTAND", "CLARIFY", "PLAN", "RESULT", "ASSIGN", "ACTION", "OBJECT"):
            with self.subTest(tag=tag):
                msg = store.append_message(
                    self.path, gid, "cto", "user", f"第 {tag} 步", tag=tag
                )
                self.assertEqual(msg["tag"], tag)
        with self.assertRaises(store.StoreError) as ctx:
            store.append_message(self.path, gid, "cto", "user", "x", tag="DANCE")
        self.assertEqual(ctx.exception.code, "TAG_INVALID")


class QueueStore(unittest.TestCase):
    """M3.1：队列、优先级、暂停、取消。"""

    def setUp(self):
        self.dir, self.path = new_db("queue")
        self.gid = store.create_group(
            self.path, "队列", str(self.dir / "ws"), root=str(self.dir)
        )["id"]

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_enqueue_and_priority_order(self):
        low = store.enqueue(self.path, self.gid, "frontend", "chain", {"text": "低优"}, 2)
        high = store.enqueue(self.path, self.gid, "backend", "chain", {"text": "高优"}, 0)
        first = store.dequeue_next(self.path)
        self.assertEqual(first["id"], high["id"], "优先级高的先出队")
        second = store.dequeue_next(self.path)
        self.assertEqual(second["id"], low["id"])
        self.assertIsNone(store.dequeue_next(self.path))

    def test_enqueue_validation(self):
        with self.assertRaises(store.StoreError) as ctx:
            store.enqueue(self.path, self.gid, "user", "chain", {"text": "x"})
        self.assertEqual(ctx.exception.code, "ROLE_INVALID")
        with self.assertRaises(store.StoreError) as ctx2:
            store.enqueue(self.path, self.gid, "qa", "chain", {})
        self.assertEqual(ctx2.exception.code, "PAYLOAD_REQUIRED")

    def test_pause_bump_cancel(self):
        item = store.enqueue(self.path, self.gid, "qa", "chain", {"text": "回归"})
        settings = store.set_paused(self.path, True)
        self.assertTrue(settings["schedulerPaused"])
        bumped = store.bump_queue(self.path, item["id"])
        self.assertEqual(bumped["priority"], 0)
        cancelled = store.cancel_queue(self.path, item["id"])
        self.assertTrue(cancelled["cancelled"])
        self.assertEqual(store.load(self.path)["queue"], [])

    def test_state_exposes_queue_and_paused(self):
        store.enqueue(self.path, self.gid, "pm", "role", {"instruction": "写需求"})
        store.set_paused(self.path, True)
        view = store.state_view(store.load(self.path))
        self.assertEqual(len(view["queue"]), 1)
        self.assertTrue(view["paused"])
        self.assertEqual(view["queue"][0]["role"], "pm")

    def test_not_before_holds_back_off_item(self):
        """M3.2：限流退避的任务在 notBefore 之前不得出队。"""
        import time

        future = store.enqueue(
            self.path, self.gid, "qa", "chain", {"text": "退避中"},
            priority=0, not_before=time.time() + 120,
        )
        ready = store.enqueue(self.path, self.gid, "pm", "chain", {"text": "现在就能跑"}, priority=2)
        first = store.dequeue_next(self.path)
        self.assertEqual(first["id"], ready["id"], "到点的一项先出队，哪怕优先级低")
        self.assertIsNone(store.dequeue_next(self.path), "未到点的必须留在队列")
        self.assertEqual(store.load(self.path)["queue"][0]["id"], future["id"])

    def test_rate_limit_requeues_with_backoff(self):
        """M3.2：模型报 429 时不判失败，按退避时间重新入队。"""
        import time
        import runtime

        key = f"{self.gid}:qa"
        original = runtime._execute

        def boom(*args, **kwargs):
            raise RuntimeError("429 Too Many Requests")

        runtime._execute = boom
        try:
            runtime._chain_run(self.path, self.gid, "qa", "跑回归", "m-1", key, attempts=1)
        finally:
            runtime._execute = original
        doc = store.load(self.path)
        self.assertEqual(len(doc["queue"]), 1)
        item = doc["queue"][0]
        self.assertEqual(item["attempts"], 2)
        self.assertGreater(item["notBefore"], time.time())
        qa = next(m for m in doc["groups"][0]["members"] if m["role"] == "qa")
        self.assertEqual(qa["state"], "queued")


class StaticContract(unittest.TestCase):
    """防止再出现「页面永远加载中」：入口函数与连接状态必须在。"""

    def test_app_has_render_entry(self):
        src = (APP / "app.js").read_text(encoding="utf-8")
        self.assertIn("function render()", src, "缺少 render() 入口：refresh 会抛 render is not defined")
        self.assertIn("function renderShell()", src, "缺少未连接时的兜底渲染")
        self.assertIn("setConn(", src, "缺少连接状态显示")
        self.assertIn("AbortController", src, "缺少请求超时保护")

    def test_page_has_connection_status(self):
        html = (APP / "index.html").read_text(encoding="utf-8")
        for marker in ('id="conn-status"', 'id="team-grid"', 'id="group-list"', 'id="drawer"'):
            self.assertIn(marker, html)

    def test_css_hides_hidden_attribute(self):
        """modal/drawer 有 display 覆盖，必须显式保证 [hidden] 生效——否则弹窗关不掉。"""
        css = (APP / "styles.css").read_text(encoding="utf-8")
        self.assertRegex(css, r"\[hidden\]\s*\{\s*display:\s*none\s*(!important)?\s*;?\s*\}")
        self.assertIn(".modal", css)
        self.assertIn(".drawer", css)

    def test_delete_group_ui_present(self):
        html = (APP / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="btn-delete-group"', html)
        src = (APP / "app.js").read_text(encoding="utf-8")
        self.assertIn("/api/groups/delete", src)
        self.assertIn("window.confirm", src, "删除必须二次确认")

    def test_send_button_is_generic(self):
        """按钮文案不特指某个角色（BOSS 要求）。"""
        html = (APP / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="btn-send" class="btn btn-send">发送</button>', html)
        self.assertNotIn("发送给 CTO", html)
        src = (APP / "app.js").read_text(encoding="utf-8")
        self.assertNotIn("已发给 CTO", src)

    def test_cto_step_strip_present(self):
        html = (APP / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="cto-steps"', html)
        src = (APP / "app.js").read_text(encoding="utf-8")
        self.assertIn("function renderCtoSteps", src)
        self.assertIn('id="msg-filter"', html)
        self.assertIn("TAG_LABELS", src)
        for tag in ("UNDERSTAND", "CLARIFY", "PLAN", "ASSIGN", "ACTION", "OBJECT"):
            self.assertIn(tag, src, f"步骤条缺少 {tag}")

    def test_theme_switch_contract(self):
        """T-5：亮暗主题切换（由前端独立会话实现）。"""
        html = (APP / "index.html").read_text(encoding="utf-8")
        css = (APP / "styles.css").read_text(encoding="utf-8")
        src = (APP / "app.js").read_text(encoding="utf-8")
        self.assertIn('id="btn-theme"', html, "缺少主题按钮")
        self.assertRegex(css, r'\[data-theme="?dark"?\]', "缺少暗色主题覆盖")
        self.assertIn("vc-theme", src, "缺少主题持久化 key")
        self.assertIn("prefers-color-scheme", src, "缺少跟随系统")
        self.assertIn("aria-pressed", src, "按钮状态没有同步")
        self.assertIn("--bg:", css, "色值没有收敛成变量")

    def test_export_minutes_contract(self):
        """T-6：导出纪要（CTO 兜底实现）。"""
        html = (APP / "index.html").read_text(encoding="utf-8")
        src = (APP / "app.js").read_text(encoding="utf-8")
        self.assertIn('id="btn-export"', html, "缺少导出按钮")
        self.assertIn("function exportMinutes", src, "缺少导出函数")
        self.assertIn("text/markdown", src, "导出类型不是 Markdown")
        self.assertIn("交付与结果", src, "纪要缺少结论段")
        self.assertIn("异议与待确认", src, "纪要缺少分歧段")
        self.assertIn("关键动作", src, "纪要缺少关键动作段")

    def test_drawer_has_no_inner_scroll(self):
        """T-7：角色抽屉不许出现内部滚动条，两栏排版。"""
        import re

        css = (APP / "styles.css").read_text(encoding="utf-8")
        block = re.search(r"\.drawer-card\s*\{([^}]*)\}", css)
        self.assertIsNotNone(block, "找不到 .drawer-card 规则")
        body = block.group(1)
        self.assertNotIn("overflow", body, "卡片不应再有 overflow（内部滚动条来源）")
        self.assertNotIn("max-height", body, "卡片不应限制高度，否则内容会被裁")
        self.assertIn(".drawer-grid", css, "缺少两栏排版容器")
        html = (APP / "index.html").read_text(encoding="utf-8")
        self.assertIn('class="drawer-grid"', html)

    def test_queue_panel_contract(self):
        """M3.1：排队面板与暂停按钮。"""
        html = (APP / "index.html").read_text(encoding="utf-8")
        src = (APP / "app.js").read_text(encoding="utf-8")
        for marker in ('id="queue-list"', 'id="queue-count"', 'id="btn-pause"'):
            self.assertIn(marker, html)
        self.assertIn("renderQueue", src)
        self.assertIn("/api/queue", src)

    def test_progress_and_timeline_contract(self):
        """M3.3：头像步数进度 + 任务时间线。"""
        html = (APP / "index.html").read_text(encoding="utf-8")
        src = (APP / "app.js").read_text(encoding="utf-8")
        for marker in ('id="timeline-modal"', 'id="timeline-list"', 'id="btn-close-timeline"'):
            self.assertIn(marker, html)
        self.assertIn("function openTimeline", src)
        self.assertIn("task-chip", src)
        self.assertIn("member-bar", src)
        self.assertIn("maxSteps", src)

    def test_audit_and_replay_contract(self):
        """M3.4：任务回放导出按钮 + 审计接口调用。"""
        html = (APP / "index.html").read_text(encoding="utf-8")
        src = (APP / "app.js").read_text(encoding="utf-8")
        self.assertIn('id="btn-export-task"', html)
        self.assertIn("/api/export", src)
        server = (APP / "server.py").read_text(encoding="utf-8")
        self.assertIn("/api/audit", server)
        self.assertIn("task_markdown", server)

    def test_enqueue_chain_requires_source_message(self):
        """回归：BOSS 发言后 autoCto 必须带 source_msg，否则 TypeError（旧服务曾因此挂掉）。"""
        import runtime

        tmp, path = new_db("chain")
        try:
            gid = store.create_group(path, "链", str(tmp / "ws"), root=str(tmp))["id"]
            item = runtime.enqueue_chain(path, gid, "cto", "测试", "m-1", priority=0)
            self.assertEqual(item["kind"], "chain")
            self.assertEqual(item["role"], "cto")
            self.assertEqual(item["payload"]["source"], "m-1")
            store.cancel_queue(path, item["id"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_scan_flow_contract(self):
        """M5：建群后弹「扫描项目」，PM 生成 项目说明.md。"""
        html = (APP / "index.html").read_text(encoding="utf-8")
        src = (APP / "app.js").read_text(encoding="utf-8")
        server = (APP / "server.py").read_text(encoding="utf-8")
        runtime_src = (APP / "runtime.py").read_text(encoding="utf-8")
        for marker in ('id="scan-modal"', 'id="btn-scan-yes"', 'id="btn-scan-skip"'):
            self.assertIn(marker, html)
        self.assertIn("openScanModal", src)
        self.assertIn("/api/scan", src)
        self.assertIn('"/api/scan"', server)
        self.assertIn("项目说明.md", server)
        self.assertIn("_project_hint", runtime_src)

    def test_rescan_and_pm_template_guards(self):
        """已有群可重扫；PM 模板要求命令实测、无证据标未验证。"""
        html = (APP / "index.html").read_text(encoding="utf-8")
        src = (APP / "app.js").read_text(encoding="utf-8")
        server = (APP / "server.py").read_text(encoding="utf-8")
        self.assertIn('id="btn-rescan"', html)
        self.assertIn("btn-rescan", src)
        self.assertIn("未实测", server)
        self.assertIn("未验证", server)

    def test_project_hint_mentions_map(self):
        import runtime
        from pathlib import Path

        # 工作区内的临时目录：Windows 沙箱里 tempfile 的 0700 清理会 chmod 失败
        tmp = TMP_ROOT / f"hint-{uuid.uuid4().hex[:8]}"
        tmp.mkdir(parents=True, exist_ok=True)
        try:
            group = {"workspace": str(tmp)}
            self.assertIn("还没有代码地图", runtime._project_hint(group))
            (tmp / "docs" / "company").mkdir(parents=True)
            (tmp / "docs" / "company" / "项目说明.md").write_text("x", encoding="utf-8")
            self.assertIn("项目说明.md 已存在", runtime._project_hint(group))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_role_cards_declare_model(self):
        """M6：角色卡带 model 字段，BOSS 没有模型。"""
        for role in ("cto", "pm", "backend", "frontend", "electrical", "qa"):
            self.assertIn("model", store.ROLE_CARDS[role], role)
            self.assertEqual(store.card_model(role), "JAI-WORK")
        self.assertEqual(store.role_model({}, "user"), "")
        self.assertEqual(store.role_model({}, "qa"), "JAI-WORK")

    def test_role_model_override_and_validation(self):
        """M6：BOSS 覆盖优先；非法模型名/角色被拒；清空恢复角色卡默认。"""
        tmp, path = new_db("model")
        try:
            doc = {"settings": {"roleModels": {"qa": "JAI-FAST"}}}
            self.assertEqual(store.role_model(doc, "qa"), "JAI-FAST")
            self.assertEqual(store.role_model(doc, "pm"), "JAI-WORK")

            result = store.set_role_model(path, "backend", "JAI-STRONG")
            self.assertEqual(result["model"], "JAI-STRONG")
            self.assertEqual(result["cardModel"], "JAI-WORK")
            self.assertEqual(store.role_model(store.load(path), "backend"), "JAI-STRONG")

            with self.assertRaises(store.StoreError) as ctx:
                store.set_role_model(path, "backend", "有 空格")
            self.assertEqual(ctx.exception.code, "MODEL_INVALID")
            with self.assertRaises(store.StoreError) as ctx2:
                store.set_role_model(path, "user", "JAI-X")
            self.assertEqual(ctx2.exception.code, "ROLE_INVALID")
            with self.assertRaises(store.StoreError) as ctx3:
                store.set_role_model(path, "backend", "JAI-X", "ultra")
            self.assertEqual(ctx3.exception.code, "EFFORT_INVALID")

            cleared = store.set_role_model(path, "backend", None)
            self.assertEqual(cleared["model"], "JAI-WORK")
            self.assertEqual(store.load(path)["settings"]["roleModels"], {})
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_member_view_exposes_model(self):
        tmp, path = new_db("modelview")
        try:
            store.create_group(path, "模型", str(tmp / "ws9"), root=str(tmp))
            store.set_role_model(path, "qa", "JAI-FAST")
            view = store.state_view(store.load(path))
            members = {m["role"]: m for m in view["groups"][0]["members"]}
            self.assertEqual(members["qa"]["model"], "JAI-FAST")
            self.assertEqual(members["pm"]["model"], "JAI-WORK")
            self.assertEqual(members["user"]["model"], "")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_runtime_overlay_and_launch_args(self):
        """M6：按角色模型生成 --patch 覆盖，并真的带进启动命令。"""
        import tempfile
        import runtime

        real_home = runtime.DSH_HOME
        real_popen = runtime.subprocess.Popen
        captured = {}

        class FakeProc:
            returncode = 0

            def __init__(self, args, **kwargs):
                captured["args"] = args
                out = kwargs.get("stdout")
                out.write(json.dumps({"type": "session", "sessionId": "session-x"}) + "\n")
                out.write(json.dumps({"type": "final", "sessionId": "session-x", "text": "ok"}) + "\n")
                out.flush()

            def communicate(self, input=None, timeout=None):
                return (b"", b"")

            def kill(self):
                pass

        # 覆盖文件写进工作区临时目录，别污染真实的 .dsh-home/model-overlays
        tmp = TMP_ROOT / f"overlay-{uuid.uuid4().hex[:8]}"
        tmp.mkdir(parents=True, exist_ok=True)
        runtime.DSH_HOME = tmp
        runtime.subprocess.Popen = FakeProc
        try:
            overlay = runtime.model_overlay("JAI-FAST", "off")
            body = overlay.read_text(encoding="utf-8")
            self.assertIn("model: JAI-FAST", body)
            self.assertIn("reasoningEffort: off", body)
            self.assertIn("provider: jai", body)
            self.assertEqual(overlay.parent.name, "model-overlays")

            result = runtime._run_process(
                {"workspace": str(ROOT)}, "qa", "ping", None, 5, "JAI-FAST", "off"
            )
        finally:
            runtime.subprocess.Popen = real_popen
            runtime.DSH_HOME = real_home
            shutil.rmtree(tmp, ignore_errors=True)

        self.assertIn("--patch", captured["args"])
        self.assertLess(
            captured["args"].index("--patch"),
            captured["args"].index("--json"),
            "--patch 是启动器选项，必须排在 --json 之前",
        )
        self.assertEqual(result["model"], "JAI-FAST")
        self.assertEqual(result["text"], "ok")


class RuntimeUnit(unittest.TestCase):
    """角色运行时里的纯逻辑（不联网、不起真实会话）。"""

    def test_parse_answer_tags(self):
        import runtime

        self.assertEqual(runtime._parse_answer("UNDERSTAND: 我理解了\n正文")[:1][0], "UNDERSTAND")
        tag, body = runtime._parse_answer("CLARIFY：需要确认两点：A 还是 B？")
        self.assertEqual(tag, "CLARIFY")
        self.assertIn("A 还是 B", body)
        self.assertEqual(runtime._parse_answer("RESULT: 完成，证据 25/25")[0], "RESULT")
        tag, body = runtime._parse_answer("没有标签的一段话")
        self.assertIsNone(tag)
        self.assertEqual(body, "没有标签的一段话")

    def test_prompt_contains_role_and_rules(self):
        import runtime

        group = {
            "title": "测试群",
            "messages": [{"seq": 1, "from": "user", "to": None, "text": "做个看板", "tag": None}],
        }
        prompt = runtime._prompt(group, "frontend", "先自我介绍", "T-9")
        self.assertIn("前端", prompt)
        self.assertIn("T-9", prompt)
        self.assertIn("UNDERSTAND", prompt)
        self.assertIn("CLARIFY", prompt)
        self.assertIn("先自我介绍", prompt)

    def test_cto_prompt_bans_subagents_and_is_stepwise(self):
        """A+B：CTO 不许派子代理、只做协议；分步上限 3 步。"""
        import runtime

        group = {
            "title": "测试群",
            "messages": [{"seq": 1, "from": "user", "to": None, "text": "分析 EMS 代码", "tag": None}],
        }
        prompt = runtime._prompt(group, "cto", "分析这份代码", None)
        self.assertIn("禁止调用 subagent", prompt)
        self.assertIn("ASSIGN", prompt)
        self.assertEqual(runtime.CTO_MAX_STEPS, 3)
        self.assertLess(runtime.CTO_MAX_STEPS, runtime.MAX_STEPS)

    def test_server_runs_cto_as_chain(self):
        """B：BOSS 发言后 CTO 走分步链，而不是一次长跑。"""
        server_src = (APP / "server.py").read_text(encoding="utf-8")
        self.assertIn("runtime.enqueue_chain", server_src)
        self.assertIn("禁止调用 subagent", server_src)

    def test_quota_counter(self):
        import runtime

        before = runtime.quota_state()["used"]
        runtime._consume_quota()
        self.assertEqual(runtime.quota_state()["used"], before + 1)

    def test_quota_accounts_real_requests(self):
        """M3.2：一次 run 可能消耗多次请求，按真实 step_start 计数。"""
        import runtime

        with runtime._lock:
            runtime._stamps.clear()
        runtime.set_quota_limit(3)
        try:
            runtime._consume_quota()
            runtime._account_requests(2)          # 这次 run 实际 3 次请求
            self.assertEqual(runtime.quota_state()["used"], 3)
            self.assertEqual(runtime._quota_left(), 0)
            with self.assertRaises(runtime.RuntimeErrorBusy):
                runtime._consume_quota()
            state = runtime.quota_state()
            self.assertEqual(state["limit"], 3)
            self.assertGreater(state["resetIn"], 0)
        finally:
            with runtime._lock:
                runtime._stamps.clear()
            runtime.set_quota_limit(27)

    def test_per_task_request_budget_is_bounded(self):
        import runtime

        self.assertEqual(runtime.MAX_REQUESTS_PER_TASK, 40)
        self.assertEqual(runtime.MAX_STEPS, 14)
        self.assertGreaterEqual(runtime.BACKOFF_BASE, 10)

    def test_role_timeouts_by_role(self):
        """BOSS 要求：员工角色 1 小时；CTO/HR 只做协议，但要写长 JSON + 大上下文，给 10 分钟。"""
        import runtime

        self.assertEqual(runtime.RUN_TIMEOUT, 3600)
        self.assertEqual(runtime.STEP_TIMEOUT, 3600)
        self.assertEqual(runtime.CTO_TIMEOUT, 600)
        self.assertEqual(runtime._role_timeout("backend"), 3600)
        self.assertEqual(runtime._role_timeout("qa"), 3600)
        self.assertEqual(runtime._role_timeout("cto"), 600)
        self.assertEqual(runtime._role_timeout("hr"), 600)


class HttpM1(unittest.TestCase):
    PORT = 8896

    @classmethod
    def setUpClass(cls):
        cls.dir, cls.db = new_db("http-m1")
        cls.proc = subprocess.Popen(
            [PY, str(APP / "server.py"), "--port", str(cls.PORT), "--data", str(cls.db),
             "--root", str(WS_ROOT)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        for _ in range(60):
            try:
                if http(cls.PORT, "GET", "/api/state")[0] == 200:
                    return
            except OSError:
                pass
            time.sleep(0.15)
        raise AssertionError("server 启动超时")

    @classmethod
    def tearDownClass(cls):
        if cls.proc and cls.proc.poll() is None:
            cls.proc.terminate()
            try:
                cls.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                cls.proc.kill()
        shutil.rmtree(cls.dir, ignore_errors=True)

    def test_state_and_static(self):
        status, body = http(self.PORT, "GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertIn("groups", json.loads(body))
        for path in ("/", "/app.js", "/styles.css"):
            status, body = http(self.PORT, "GET", path)
            self.assertEqual(status, 200, path)
        status, body = http(self.PORT, "GET", "/")
        for marker in ('id="team-grid"', 'id="group-list"', 'id="drawer"', 'id="new-group-modal"'):
            self.assertIn(marker, body)

    def test_create_group_and_send(self):
        status, body = http(self.PORT, "POST", "/api/groups",
                            {"title": "HTTP 项目", "workspace": str(ROOT / "data" / "http-ws"),
                             "kind": "project"})
        self.assertEqual(status, 200, body)
        group = json.loads(body)["group"]
        self.assertEqual(len(group["members"]), len(store.ROLES))
        status, body = http(self.PORT, "POST", "/api/messages",
                            {"groupId": group["id"], "from": "user", "text": "点不动", "autoCto": False})
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["message"]["assignedTo"], "cto")

    def test_boss_message_enqueues_cto_chain(self):
        """回归：BOSS 发言（autoCto 默认开）必须 200 并把 CTO 分步链入队。

        曾因 enqueue_chain 漏传 source_msg 抛 TypeError → 500，消息已落库但 CTO 永不接单。
        先暂停调度器，避免测试里真的拉起角色会话。
        """
        http(self.PORT, "PATCH", "/api/queue", {"action": "pause"})
        status, body = http(self.PORT, "POST", "/api/groups",
                            {"title": "CTO 接单", "workspace": str(ROOT / "data" / "http-ws8"),
                             "kind": "project"})
        self.assertEqual(status, 200, body)
        gid = json.loads(body)["group"]["id"]

        status, body = http(self.PORT, "POST", "/api/messages",
                            {"groupId": gid, "from": "user", "text": "登录页在手机上点不动"})
        self.assertEqual(status, 200, body)
        message = json.loads(body)["message"]

        status, body = http(self.PORT, "GET", "/api/state")
        self.assertEqual(status, 200, body)
        state = json.loads(body)
        self.assertTrue(state["paused"])
        items = [q for q in state["queue"] if q["groupId"] == gid and q["role"] == "cto"]
        self.assertEqual(len(items), 1, state["queue"])
        self.assertEqual(items[0]["kind"], "chain")
        self.assertEqual(items[0]["priority"], 0)
        self.assertEqual(items[0]["payload"]["source"], message["id"])

        http(self.PORT, "PATCH", "/api/queue", {"action": "cancel", "itemId": items[0]["id"]})

    def test_roles_can_post_but_unknown_role_rejected(self):
        """角色只能用自己绑定的会话发言；未绑定 409，未知角色 400。"""
        status, body = http(self.PORT, "POST", "/api/groups",
                            {"title": "角色发言", "workspace": str(ROOT / "data" / "http-ws5")})
        gid = json.loads(body)["group"]["id"]

        status, body = http(self.PORT, "POST", "/api/messages",
                            {"groupId": gid, "from": "pm", "to": "cto",
                             "text": "我理解 T-1 的验收标准", "tag": "UNDERSTAND"})
        self.assertEqual(status, 409, body)
        self.assertIn("NO_ROLE_SESSION", body)

        session = "session-pm-test"
        status, body = http(self.PORT, "PATCH", "/api/members/session",
                            {"groupId": gid, "role": "pm", "sessionId": session,
                             "driver": "headless"})
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["member"]["sessionId"], session)

        status, body = http(self.PORT, "POST", "/api/messages",
                            {"groupId": gid, "from": "cto", "to": "pm",
                             "text": "写需求基线", "tag": "ASSIGN"})
        self.assertEqual(status, 200, body)
        task_id = json.loads(body)["message"]["id"]

        status, body = http(self.PORT, "POST", "/api/messages",
                            {"groupId": gid, "from": "pm", "to": "cto", "via": session,
                             "task": task_id,
                             "text": "我理解 T-1 的验收标准", "tag": "UNDERSTAND"})
        self.assertEqual(status, 200, body)

        status, body = http(self.PORT, "POST", "/api/messages",
                            {"groupId": gid, "from": "pm", "to": "cto", "via": "session-other",
                             "task": task_id, "text": "冒充"})
        self.assertEqual(status, 403, body)
        self.assertIn("SESSION_MISMATCH", body)

        status, body = http(self.PORT, "POST", "/api/messages",
                            {"groupId": gid, "from": "ghost", "text": "x"})
        self.assertEqual(status, 400, body)
        self.assertIn("ROLE_INVALID", body)

    def test_member_state_endpoint(self):
        status, body = http(self.PORT, "POST", "/api/groups",
                            {"title": "状态", "workspace": str(ROOT / "data" / "http-ws2")})
        gid = json.loads(body)["group"]["id"]
        status, body = http(self.PORT, "PATCH", "/api/members",
                            {"groupId": gid, "role": "qa", "state": "working", "currentTask": "T-1"})
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["member"]["state"], "working")

    def test_group_status_endpoint(self):
        status, body = http(self.PORT, "POST", "/api/groups",
                            {"title": "归档", "workspace": str(ROOT / "data" / "http-ws3")})
        gid = json.loads(body)["group"]["id"]
        status, body = http(self.PORT, "PATCH", "/api/groups", {"groupId": gid, "status": "closed"})
        self.assertEqual(status, 200, body)
        status, body = http(self.PORT, "POST", "/api/messages",
                            {"groupId": gid, "from": "user", "text": "还说", "autoCto": False})
        self.assertEqual(status, 409, body)

    def test_delete_group_endpoint(self):
        status, body = http(self.PORT, "POST", "/api/groups",
                            {"title": "待删", "workspace": str(ROOT / "data" / "http-ws4")})
        self.assertEqual(status, 200, body)
        gid = json.loads(body)["group"]["id"]
        status, body = http(self.PORT, "POST", "/api/groups/delete", {"groupId": gid})
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["id"], gid)
        status, body = http(self.PORT, "POST", "/api/groups/delete", {"groupId": gid})
        self.assertEqual(status, 404, body)
        status, body = http(self.PORT, "GET", "/api/state")
        ids = [g["id"] for g in json.loads(body)["groups"]]
        self.assertNotIn(gid, ids)

    def test_audit_and_task_export_endpoints(self):
        status, body = http(self.PORT, "POST", "/api/groups",
                            {"title": "审计导出", "workspace": str(ROOT / "data" / "http-ws6")})
        gid = json.loads(body)["group"]["id"]
        status, body = http(self.PORT, "POST", "/api/messages",
                            {"groupId": gid, "from": "cto", "to": "qa",
                             "text": "跑回归", "tag": "ASSIGN"})
        self.assertEqual(status, 200, body)
        task_id = json.loads(body)["message"]["id"]

        status, body = http(self.PORT, "GET", f"/api/export?groupId={gid}&task={task_id}")
        self.assertEqual(status, 200, body)
        self.assertIn("回放", body)
        self.assertIn("跑回归", body)

        status, body = http(self.PORT, "PATCH", "/api/queue", {"action": "pause"})
        self.assertEqual(status, 200, body)
        status, body = http(self.PORT, "GET", "/api/audit?limit=10")
        self.assertEqual(status, 200, body)
        events = json.loads(body)["events"]
        self.assertTrue(any(e.get("event") == "pause" for e in events), events)

    def test_scan_endpoint_enqueues_pm(self):
        """M5：/api/scan 派 PM 扫描，先落一条 ASSIGN，再入队。"""
        http(self.PORT, "PATCH", "/api/queue", {"action": "pause"})
        status, body = http(self.PORT, "POST", "/api/groups",
                            {"title": "扫描测试", "workspace": str(ROOT / "data" / "http-ws7")})
        gid = json.loads(body)["group"]["id"]
        status, body = http(self.PORT, "POST", "/api/scan", {"groupId": gid})
        self.assertEqual(status, 202, body)
        payload = json.loads(body)
        self.assertTrue(payload["accepted"])
        self.assertEqual(payload["queue"]["role"], "pm")

        status, body = http(self.PORT, "GET", "/api/state")
        group = next(g for g in json.loads(body)["groups"] if g["id"] == gid)
        assign = [m for m in group["messages"] if m["tag"] == "ASSIGN"]
        self.assertEqual(len(assign), 1)
        self.assertEqual(assign[0]["to"], "pm")
        self.assertIn("项目说明.md", assign[0]["text"])

        http(self.PORT, "PATCH", "/api/queue", {"action": "cancel", "itemId": payload["queue"]["id"]})

    def test_role_model_endpoint(self):
        """M6：PATCH /api/roles/model 设置、校验与清空。"""
        status, body = http(self.PORT, "PATCH", "/api/roles/model",
                            {"role": "qa", "model": "JAI-FAST"})
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["model"], "JAI-FAST")

        status, body = http(self.PORT, "PATCH", "/api/roles/model",
                            {"role": "qa", "model": "bad name"})
        self.assertEqual(status, 400, body)
        self.assertIn("MODEL_INVALID", body)

        status, body = http(self.PORT, "PATCH", "/api/roles/model",
                            {"role": "qa", "model": ""})
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["model"], "JAI-WORK")

        status, body = http(self.PORT, "GET", "/api/state")
        members = {m["role"]: m for m in json.loads(body)["groups"][0]["members"]}
        self.assertEqual(members["qa"]["model"], "JAI-WORK")
        self.assertEqual(members["cto"]["model"], "JAI-WORK")


if __name__ == "__main__":
    unittest.main(verbosity=2)
