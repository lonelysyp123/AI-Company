"""虚拟公司 v2 · HTTP 服务（M1：办公室）。

127.0.0.1:8850 · 标准库 · 数据落 data/groups.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import store
import org
import governance
import runtime
import talent
import tasks
import projects
import todos
import merge
import evidence
import runs
import guardrails
import conflicts
import attachments
import worktrees
import reconcile
import role_docs
import role_growth

BOARD = Path(__file__).resolve().parent
JSON_TYPE = "application/json; charset=utf-8"
TEXT_TYPE = "text/plain; charset=utf-8"
# 谁能写消息：页面只以 BOSS 身份发言；角色发言由编排器 / 人工代写（M2 起由调度器驱动）。
WRITABLE_ROLES = store.ROLES
STATIC_MAP = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
}
ROUTES = {
    ("GET", "/api/state"): "api_state",
    ("GET", "/api/pulse"): "api_pulse",
    ("GET", "/api/roles/doc"): "api_role_doc",
    ("POST", "/api/groups"): "api_create_group",
    ("POST", "/api/groups/delete"): "api_delete_group",
    ("PATCH", "/api/groups"): "api_group_status",
    ("POST", "/api/active"): "api_active",
    ("POST", "/api/messages"): "api_messages",
    ("POST", "/api/todos/reply"): "api_todo_reply",
    ("PATCH", "/api/members"): "api_member_state",
    ("POST", "/api/members/add"): "api_member_add",
    ("POST", "/api/members/remove"): "api_member_remove",
    ("PATCH", "/api/members/session"): "api_bind_session",
    ("POST", "/api/roles/run"): "api_role_run",
    ("PATCH", "/api/queue"): "api_queue",
    ("GET", "/api/audit"): "api_audit",
    ("GET", "/api/export"): "api_export_task",
    ("POST", "/api/scan"): "api_scan",
    ("PATCH", "/api/roles/model"): "api_role_model",
    ("PATCH", "/api/settings"): "api_settings",
    ("GET", "/api/pool"): "api_pool",
    ("GET", "/api/tasks"): "api_tasks_list",
    ("POST", "/api/tasks"): "api_tasks_create",
    ("POST", "/api/tasks/start"): "api_task_start",
    ("POST", "/api/tasks/release"): "api_task_release",
    ("POST", "/api/tasks/supersede"): "api_task_supersede",
    ("POST", "/api/tasks/suspend-request"): "api_task_suspend_request",
    ("GET", "/api/runs"): "api_runs_list",
    ("POST", "/api/tasks/review"): "api_task_review",
    ("POST", "/api/tasks/review-request"): "api_task_review_request",
    ("POST", "/api/tasks/qa-request"): "api_task_qa_request",
    ("POST", "/api/tasks/evidence"): "api_task_evidence",
    ("POST", "/api/tasks/evidence/auto"): "api_task_autocheck",
    ("POST", "/api/tasks/qa"): "api_task_qa",
    ("POST", "/api/tasks/conflict"): "api_conflict_report",
    ("POST", "/api/tasks/conflict/authorize"): "api_conflict_authorize",
    ("POST", "/api/tasks/conflict/submit"): "api_conflict_submit",
    ("GET", "/api/guardrails"): "api_guardrails_list",
    ("PATCH", "/api/guardrails"): "api_guardrails_set",
    ("POST", "/api/guardrails/exception"): "api_guardrails_exception",
    ("POST", "/api/attachments"): "api_attachments_upload",
    ("POST", "/api/tasks/merge-request"): "api_merge_request",
    ("POST", "/api/tasks/merge/approve"): "api_merge_approve",
    ("POST", "/api/merge/execute"): "api_merge_execute",
    ("GET", "/api/teams"): "api_teams_list",
    ("POST", "/api/teams"): "api_teams_create",
    ("PATCH", "/api/teams"): "api_teams_update",
    ("DELETE", "/api/teams"): "api_teams_delete",
    ("PATCH", "/api/ownership"): "api_ownership_set",
    ("GET", "/api/file-ownership"): "api_file_ownership_get",
    ("PATCH", "/api/file-ownership"): "api_file_ownership_patch",
    ("GET", "/api/worktrees"): "api_worktrees_list",
    ("POST", "/api/worktrees"): "api_worktrees_action",
    ("GET", "/api/projects"): "api_projects_get",
    ("PATCH", "/api/projects"): "api_projects_lifecycle",
    ("POST", "/api/projects/recon/start"): "api_recon_start",
    ("POST", "/api/projects/recon/complete"): "api_recon_complete",
    ("POST", "/api/talent/search"): "api_talent_search",
    ("GET", "/api/talent/center"): "api_talent_center_get",
    ("POST", "/api/talent/center"): "api_talent_center_post",
    ("POST", "/api/hire/accept"): "api_hire_accept",
    ("POST", "/api/hire/approve"): "api_hire_approve",
    ("GET", "/api/hires"): "api_hires",
    ("PATCH", "/api/roles/status"): "api_role_status",
    ("GET", "/api/org"): "api_org",
    ("POST", "/api/org/appoint"): "api_org_appoint",
    ("POST", "/api/org/layoff"): "api_org_layoff",
    ("POST", "/api/org/evaluate"): "api_org_evaluate",
    ("POST", "/api/org/pool/delete"): "api_org_pool_delete",
    ("GET", "/api/governance"): "api_governance",
    ("POST", "/api/docs"): "api_docs_create",
    ("POST", "/api/docs/copy"): "api_docs_copy",
    ("PATCH", "/api/docs/version"): "api_docs_update_version",
    ("POST", "/api/docs/submit"): "api_docs_submit",
    ("POST", "/api/docs/vote"): "api_docs_vote",
    ("POST", "/api/docs/arbitrate"): "api_docs_arbitrate",
    ("POST", "/api/docs/condition-check"): "api_docs_condition_check",
    ("POST", "/api/lessons"): "api_lessons_create",
    ("POST", "/api/skills/promote"): "api_skills_promote",
    ("GET", "/api/role-growth"): "api_role_growth",
    ("POST", "/api/role-growth/propose"): "api_role_growth_propose",
    ("POST", "/api/role-growth/accept"): "api_role_growth_accept",
    ("POST", "/api/role-growth/reject"): "api_role_growth_reject",
}


class Handler(BaseHTTPRequestHandler):
    server_version = "VirtualCompany/2.0"
    protocol_version = "HTTP/1.1"
    timeout = 60

    # ── 基础输出 ─────────────────────────────────────────────────────────
    def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, obj) -> None:
        self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"), JSON_TYPE)

    def _error(self, status: int, code: str, message: str) -> None:
        self._json(status, {"error": code, "message": message})

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length > 1_000_000:
            raise store.StoreError("请求体过大", 413, "TOO_LARGE")
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise store.StoreError("请求体不是合法 JSON", 400, "BAD_JSON") from exc
        if not isinstance(body, dict):
            raise store.StoreError("请求体必须是对象", 400, "BAD_JSON")
        return body

    def _read_multipart(self) -> tuple[dict[str, str], list[tuple[str, str, bytes]]]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            raise store.StoreError("缺少 multipart 请求体", 400, "MULTIPART_EMPTY")
        if length > 60 * 1024 * 1024:
            raise store.StoreError("上传体过大（上限 60MB）", 413, "TOO_LARGE")
        ctype = self.headers.get("Content-Type") or ""
        match = re.search(r"boundary=([^;]+)", ctype)
        if "multipart/form-data" not in ctype or not match:
            raise store.StoreError("需要 multipart/form-data", 400, "MULTIPART_INVALID")
        boundary = match.group(1).strip().strip('"')
        raw = self.rfile.read(length)
        fields: dict[str, str] = {}
        files: list[tuple[str, str, bytes]] = []
        for chunk in raw.split(b"--" + boundary.encode("utf-8"))[1:]:
            if chunk.startswith(b"--"):
                continue
            if chunk.startswith(b"\r\n"):
                chunk = chunk[2:]
            if chunk.endswith(b"\r\n"):
                chunk = chunk[:-2]
            if not chunk:
                continue
            head, _, body = chunk.partition(b"\r\n\r\n")
            headers: dict[str, str] = {}
            for line in head.split(b"\r\n"):
                key, _, value = line.partition(b":")
                if key:
                    headers[key.decode("utf-8", "ignore").strip().lower()] = (
                        value.decode("utf-8", "ignore").strip()
                    )
            disposition = headers.get("content-disposition", "")
            name_match = re.search(r'name="([^"]*)"', disposition)
            file_match = re.search(r'filename="([^"]*)"', disposition)
            if file_match:
                files.append((
                    name_match.group(1) if name_match else "files",
                    file_match.group(1),
                    body,
                ))
            elif name_match:
                fields[name_match.group(1)] = body.decode("utf-8", "replace")
        return fields, files

    @staticmethod
    def _require(body: dict, key: str) -> str:
        value = body.get(key)
        if not isinstance(value, str) or not value.strip():
            raise store.StoreError(f"缺少字段：{key}", 400, "FIELD_REQUIRED")
        return value.strip()

    def _data(self) -> Path:
        return Path(self.server.data_path)

    # ── 路由 ─────────────────────────────────────────────────────────────
    def _dispatch(self, method: str) -> None:
        path = urlsplit(self.path).path
        handler_name = ROUTES.get((method, path))
        if handler_name:
            try:
                getattr(self, handler_name)()
            except store.StoreError as exc:
                self._error(exc.status, exc.code, exc.message)
            except Exception:
                traceback.print_exc(file=sys.stderr)
                self._error(500, "INTERNAL_ERROR", "服务器内部错误")
            return
        if path.startswith("/api/attachments/"):
            attach_id = path[len("/api/attachments/"):].strip("/")
            if method == "GET" and attach_id and "/" not in attach_id:
                try:
                    self.api_attachment_get(attach_id)
                except store.StoreError as exc:
                    self._error(exc.status, exc.code, exc.message)
                return
            self._drain()
            self._send(405, b"Method Not Allowed", TEXT_TYPE, {"Allow": "GET"})
            return
        if path.startswith("/api/runs/"):
            run_id = path[len("/api/runs/"):].strip("/")
            if not run_id or "/" in run_id:
                self._drain()
                self._error(404, "RUN_NOT_FOUND", f"未知运行：{run_id}")
                return
            if method == "GET":
                try:
                    self.api_run_get(run_id)
                except store.StoreError as exc:
                    self._error(exc.status, exc.code, exc.message)
                return
            self._drain()
            self._send(405, b"Method Not Allowed", TEXT_TYPE, {"Allow": "GET"})
            return
        if path.startswith("/api/tasks/"):
            task_id = path[len("/api/tasks/"):].strip("/")
            if not task_id or "/" in task_id:
                self._drain()
                self._error(404, "TASK_NOT_FOUND", f"未知任务：{task_id}")
                return
            handler = {"GET": self.api_task_get, "PATCH": self.api_task_patch}.get(method)
            if handler is not None:
                try:
                    handler(task_id)
                except store.StoreError as exc:
                    self._error(exc.status, exc.code, exc.message)
                except Exception:
                    traceback.print_exc(file=sys.stderr)
                    self._error(500, "INTERNAL_ERROR", "服务器内部错误")
                return
            self._drain()
            self._send(405, b"Method Not Allowed", TEXT_TYPE, {"Allow": "GET, PATCH"})
            return
        if path in STATIC_MAP and method == "GET":
            name, ctype = STATIC_MAP[path]
            file_path = BOARD / name
            if file_path.is_file():
                self._send(200, file_path.read_bytes(), ctype)
            else:
                self._error(404, "NOT_FOUND", f"缺少静态文件：{name}")
            return
        if path in STATIC_MAP:
            self._send(405, b"Method Not Allowed", TEXT_TYPE, {"Allow": "GET"})
            return
        allow = sorted(m for (m, p) in ROUTES if p == path)
        if allow:
            self._drain()
            self._send(405, b"Method Not Allowed", TEXT_TYPE, {"Allow": ", ".join(allow)})
            return
        self._drain()
        self._error(404, "NOT_FOUND", f"未知接口：{method} {path}")

    def _drain(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        if 0 < length <= 1_000_000:
            self.rfile.read(length)

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PATCH(self) -> None:
        self._dispatch("PATCH")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    # ── API ──────────────────────────────────────────────────────────────
    def api_state(self) -> None:
        # 先取文件指纹再读盘：若读盘期间数据又更新了，下一次 pulse 会看到新指纹并触发刷新，
        # 不会出现「拿着旧状态却记下新版本号」而漏刷新。
        rev = self._store_rev()
        try:
            todos.sync(self._data())
        except Exception:
            pass
        doc = store.load(self._data())
        payload = store.state_view(doc)
        payload["rev"] = rev
        payload["quota"] = runtime.quota_state()
        payload["taxonomy"] = talent.taxonomy()
        payload["org"] = org.org_view(doc)
        payload["governance"] = governance.view(doc, include_content=False)
        payload["roleGrowth"] = role_growth.view(doc)
        payload["tasks"] = tasks.list_tasks(doc)
        payload["teams"] = projects.teams_of(doc)
        payload["projectBrain"] = doc.get("projectBrain") or {}
        payload["runs"] = runs.list_runs(doc, limit=50)
        payload["guardrails"] = guardrails.effective(doc)
        payload["bossTodos"] = todos.view(doc)
        payload["guardrailSuggestions"] = {
            key: guardrails.suggestion(doc, key)
            for key in guardrails.DEFAULTS
        }
        # 前端「新建群」的工作区默认值从这里来，不再写死某台机器的路径。
        payload["workspaceRoot"] = str(self.server.workspace_root or "")
        self._json(200, payload)

    def _store_rev(self) -> str:
        """数据文件指纹（修改时间 + 大小），供前端轮询增量判断是否值得拉全量状态。"""
        try:
            stat = self._data().stat()
        except OSError:
            return "missing"
        return f"{stat.st_mtime_ns}-{stat.st_size}"

    def api_pulse(self) -> None:
        """轻量心跳：只回数据版本与额度占用，不序列化几 MB 的群聊和任务。"""
        self._json(200, {"rev": self._store_rev(), "quota": runtime.quota_state()})

    def api_role_doc(self) -> None:
        """返回某个角色按当前角色卡 / 组织架构实时生成的 Markdown 角色说明。"""
        query = parse_qs(urlsplit(self.path).query)
        role_id = (query.get("roleId") or [""])[0].strip()
        if not role_id:
            raise store.StoreError("缺少 roleId", 400, "FIELD_REQUIRED")
        doc = store.load(self._data())
        self._json(200, role_docs.role_document(doc, role_id))

    def api_todo_reply(self) -> None:
        body = self._read_json()
        todo_id = self._require(body, "id")
        raw_selected = body.get("selected") or []
        if not isinstance(raw_selected, list) or not all(isinstance(item, str) for item in raw_selected):
            raise store.StoreError("selected 必须是选项 id 数组", 400, "TODO_SELECTION_INVALID")
        selected = list(dict.fromkeys(item.strip() for item in raw_selected if item.strip()))
        text = str(body.get("otherText") or body.get("text") or "").strip()
        doc = store.load(self._data())
        todo = todos.find(doc, todo_id)
        if todo.get("status") != "open":
            raise store.StoreError("这条待办已经处理过了", 409, "TODO_ALREADY_ANSWERED")
        options = {
            str(item.get("id")): str(item.get("label") or "")
            for item in todo.get("options") or []
        }
        unknown = [item for item in selected if item not in options]
        if unknown:
            raise store.StoreError(
                "不是这条待办的有效选项：" + "、".join(unknown[:5]),
                400, "TODO_SELECTION_INVALID",
            )
        if todo.get("selection") != "multi" and len(selected) > 1:
            raise store.StoreError("这条待办是单选，只能选一项", 400, "TODO_SINGLE_CHOICE")
        if not selected and not text:
            raise store.StoreError("请选择至少一个选项，或填写其他想法", 400, "TODO_REPLY_REQUIRED")
        labels = [options[item] for item in selected if options.get(item)]
        if text:
            labels.append("其他想法：" + text)
        reply = "；".join(labels)
        is_suspend_request = todo.get("kind") == "suspend-request"
        suspend_task_id = str(todo.get("taskId") or "") if is_suspend_request else ""
        if is_suspend_request:
            reply = f"关于任务 {suspend_task_id} 的挂起申请：{reply}"
        group_id = str(todo.get("groupId") or "")
        group = store.find_group(doc, group_id)
        message = store.append_message(
            self._data(), group_id, "user", None, reply,
        )
        store.mutate(
            self._data(),
            lambda fresh: todos.answer_in_doc(
                fresh, todo_id, reply, message.get("id"), selected
            ),
        )
        if is_suspend_request and "opt-approve" in selected:
            try:
                tasks.update_task(self._data(), suspend_task_id, {
                    "status": "suspended",
                    "by": "user",
                    "reason": "BOSS 通过待办批准挂起："
                              + str(todo.get("requestReason") or todo.get("summary") or "")[:300],
                })
            except store.StoreError:
                pass
        if group.get("status") != "closed":
            try:
                if is_suspend_request:
                    guidance = (
                        f"BOSS 对任务 {suspend_task_id} 的挂起申请答复：{reply}。"
                        + ("系统已把该任务状态置为 suspended，请通知相关成员停止该任务。"
                           if "opt-approve" in selected
                           else "请按 BOSS 的决定继续推进或调整计划。")
                    )
                else:
                    guidance = (
                        "BOSS 刚在群里说：\n" + reply
                        + "\n\n先判断这句话是哪一类：闲聊 / 问进度 / 问情况（→ 直接回答，别派活），"
                        "还是新需求（→ 按四步工作法派活）。"
                    )
                runtime.enqueue_chain(
                    self._data(), group_id, "cto", guidance,
                    message["id"], priority=0,
                )
            except Exception:
                pass
        self._json(200, {
            "message": message,
            "todos": todos.view(store.load(self._data())),
        })

    def api_create_group(self) -> None:
        body = self._read_json()
        title = self._require(body, "title")
        workspace = self._require(body, "workspace")
        kind = body.get("kind") or "project"
        roles = body.get("roles")
        if roles is not None:
            if not isinstance(roles, list) or not all(isinstance(r, str) for r in roles):
                raise store.StoreError("roles 必须是角色 id 数组", 400, "ROLES_INVALID")
            roles = [r for r in roles if r]
        group = store.create_group(
            self._data(), title, workspace, kind=kind, root=self.server.workspace_root,
            roles=roles, stage=("initiation" if kind == "project" and body.get("workflow") else None),
        )
        doc = store.load(self._data())
        self._json(200, {"group": store.group_view(group, doc)})

    def api_delete_group(self) -> None:
        body = self._read_json()
        group_id = self._require(body, "groupId")
        result = store.delete_group(self._data(), group_id)
        self._json(200, result)

    def api_group_status(self) -> None:
        body = self._read_json()
        group_id = self._require(body, "groupId")
        status = self._require(body, "status")
        self._json(200, store.set_group_status(self._data(), group_id, status))

    def api_active(self) -> None:
        body = self._read_json()
        group_id = self._require(body, "groupId")
        self._json(200, {"activeGroupId": store.set_active(self._data(), group_id)})

    def api_attachments_upload(self) -> None:
        fields, files = self._read_multipart()
        group_id = str(fields.get("groupId") or "").strip()
        if not group_id:
            raise store.StoreError("缺少 groupId", 400, "GROUP_ID_REQUIRED")
        if not files:
            raise store.StoreError("没有收到文件", 400, "ATTACHMENT_EMPTY")
        if len(files) > attachments.MAX_FILES:
            raise store.StoreError(
                f"一条消息最多 {attachments.MAX_FILES} 个附件", 400, "ATTACHMENT_COUNT_LIMIT"
            )
        total = sum(len(data) for _, _, data in files)
        if total > attachments.MAX_TOTAL:
            raise store.StoreError("附件总大小超过 50MB", 400, "ATTACHMENT_TOO_LARGE")
        saved = []
        for _, filename, data in files:
            saved.append(attachments.save_upload(self._data(), group_id, filename, data))
        self._json(200, {"attachments": saved})

    def api_attachment_get(self, attach_id: str) -> None:
        doc = store.load(self._data())
        record = attachments.find_attachment(doc, attach_id)
        path = Path(str(record.get("path") or ""))
        if not path.is_file():
            raise store.StoreError("附件文件丢失", 404, "ATTACHMENT_FILE_MISSING")
        disposition = "inline" if record.get("kind") == "image" else "attachment"
        raw_name = str(record.get("name") or "attachment")
        # HTTP 头只能是 latin-1；中文/非 ASCII 文件名按 RFC 5987 用 filename* 传 UTF-8，
        # 同时给不支持 filename* 的客户端留一个 ASCII 兜底名。
        ascii_name = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_name).strip("_") or "attachment"
        encoded_name = quote(raw_name, safe="")
        self._send(
            200,
            path.read_bytes(),
            str(record.get("mime") or "application/octet-stream"),
            {
                "Content-Disposition": (
                    f'{disposition}; filename="{ascii_name}"; '
                    f"filename*=UTF-8''{encoded_name}"
                ),
                "X-Content-Type-Options": "nosniff",
            },
        )

    def api_messages(self) -> None:
        body = self._read_json()
        group_id = self._require(body, "groupId")
        sender = self._require(body, "from")
        doc = store.load(self._data())
        if not store.is_role(doc, sender):
            raise store.StoreError(f"未知角色：{sender}", 400, "ROLE_INVALID")
        group = store.find_group(doc, group_id)
        target = body.get("to")
        if target is not None and not isinstance(target, str):
            raise store.StoreError("to 必须是角色 id", 400, "TARGET_INVALID")
        text = body.get("text")
        if text is not None and not isinstance(text, str):
            raise store.StoreError("text 必须是字符串", 400, "TEXT_INVALID")
        text = (text or "").strip()
        attach_ids = body.get("attachments") or []
        if not isinstance(attach_ids, list):
            raise store.StoreError("attachments 必须是数组", 400, "ATTACHMENTS_INVALID")
        views = attachments.views_for(doc, [str(item) for item in attach_ids], group_id) if attach_ids else []
        tag = body.get("tag")
        task = body.get("task")
        if task is not None and not isinstance(task, str):
            raise store.StoreError("task 必须是字符串", 400, "TASK_INVALID")
        message = store.append_message(
            self._data(), group_id, sender, target or None, text, tag,
            body.get("via"), task, views or None,
        )
        if attach_ids:
            attachments.link_message(self._data(), message["id"], [str(item) for item in attach_ids])
        content = text or "（见附件）"
        if sender == "user" and group.get("kind") == "hr":
            # 人才中心：先由 CTO 挖真实需求，再由 CTO 给 HR 专业招聘简报。
            try:
                runtime.enqueue_chain(
                    self._data(), group_id, "cto",
                    "BOSS 在人才中心说：\n" + content
                    + "\n\n这是招聘需求挖掘，不是普通任务：\n"
                    "1) 先用 CLARIFY 问清真实意图（要解决什么问题、行业/项目、必须会什么、约束、预算/编制）；每次不超过 2 问。\n"
                    "2) 信息够了，用 UNDERSTAND 复述你要找的人，然后 ASSIGN @hr: 专业招聘简报，"
                    "必须包含 行业 / 岗位 / 技能 / 职责 / 交付物 / 验收 / 约束。\n"
                    "3) 不要直接让 HR 猜 BOSS 的意思，也不要自己出 ROLE_CARD。",
                    message["id"], priority=0,
                )
            except store.StoreError:
                pass
        elif sender == "user" and not target and body.get("autoCto", True) is not False:
            # M2：BOSS 一说话，CTO 自动接单；A+B 方案：分步跑，禁止它自己派子代理/读代码库
            try:
                runtime.enqueue_chain(
                    self._data(), group_id, "cto",
                    "BOSS 刚在群里说：\n" + content
                    + "\n\n先判断这句话是哪一类：闲聊 / 问进度 / 问情况（→ 直接回答，别派活），"
                    "还是新需求（→ 按四步工作法派活）。",
                    message["id"],   # source_msg：这条 BOSS 消息的 id，CTO 的发言与步骤都挂在它下面
                    priority=0,
                )
            except store.StoreError:
                pass
        doc = store.load(self._data())
        group = store.find_group(doc, group_id)
        self._json(200, {"message": message, "group": store.group_view(group, doc)})

    def api_bind_session(self) -> None:
        body = self._read_json()
        group_id = self._require(body, "groupId")
        role = self._require(body, "role")
        session_id = body.get("sessionId")
        if session_id is not None and not isinstance(session_id, str):
            raise store.StoreError("sessionId 必须是字符串或 null", 400, "SESSION_INVALID")
        driver = body.get("driver")
        if driver is not None and not isinstance(driver, str):
            raise store.StoreError("driver 必须是字符串", 400, "DRIVER_INVALID")
        member = store.bind_role_session(
            self._data(), group_id, role, session_id or None, driver
        )
        self._json(200, {"member": member})

    def api_member_state(self) -> None:
        body = self._read_json()
        group_id = self._require(body, "groupId")
        role = self._require(body, "role")
        state = self._require(body, "state")
        task = body.get("currentTask")
        if task is not None and not isinstance(task, str):
            raise store.StoreError("currentTask 必须是字符串", 400, "TASK_INVALID")
        member = store.set_member_state(self._data(), group_id, role, state, task)
        self._json(200, {"member": member})

    def api_member_add(self) -> None:
        body = self._read_json()
        group_id = self._require(body, "groupId")
        role_id = self._require(body, "roleId")
        store.add_member(self._data(), group_id, role_id)
        doc = store.load(self._data())
        group = store.find_group(doc, group_id)
        self._json(200, {"group": store.group_view(group, doc)})

    def api_member_remove(self) -> None:
        body = self._read_json()
        group_id = self._require(body, "groupId")
        role_id = self._require(body, "roleId")
        store.remove_member(self._data(), group_id, role_id)
        doc = store.load(self._data())
        group = store.find_group(doc, group_id)
        self._json(200, {"group": store.group_view(group, doc)})

    def api_role_run(self) -> None:
        body = self._read_json()
        group_id = self._require(body, "groupId")
        role = self._require(body, "role")
        instruction = self._require(body, "instruction")
        task_id = body.get("taskId")
        if task_id is not None and not isinstance(task_id, str):
            raise store.StoreError("taskId 必须是字符串", 400, "TASK_INVALID")
        # 手动派活也要先有 ASSIGN（M3.4 签名：角色发言必须挂在一个派给自己的任务上）
        if role != "cto" and not task_id:
            doc_now = store.load(self._data())
            sender = runtime.hierarchy.assigner_of(doc_now, group_id, role)
            assign = store.append_message(
                self._data(), group_id, sender, role, instruction, tag="ASSIGN",
                system=True,
            )
            task_id = assign["id"]
        try:
            if bool(body.get("chain")):
                item = runtime.enqueue_chain(
                    self._data(), group_id, role, instruction, task_id or "手动任务", priority=2
                )
                self._json(202, {"accepted": True, "mode": "chain", "role": role, "queue": item})
                return
            item = runtime.enqueue_role(self._data(), group_id, role, instruction, task_id, priority=2)
            self._json(202, {"accepted": True, "mode": "role", "role": role, "queue": item})
        except store.StoreError:
            raise
        except RuntimeError as exc:
            raise store.StoreError(str(exc), 502, "ROLE_RUN_FAILED") from exc

    def api_audit(self) -> None:
        query = parse_qs(urlsplit(self.path).query)
        limit = int((query.get("limit") or ["100"])[0])
        role = (query.get("role") or [None])[0]
        self._json(200, {"events": store.read_audit(self._data(), limit, role)})

    def api_export_task(self) -> None:
        query = parse_qs(urlsplit(self.path).query)
        group_id = (query.get("groupId") or [None])[0]
        task_id = (query.get("task") or [None])[0]
        if not group_id or not task_id:
            raise store.StoreError("需要 groupId 与 task", 400, "EXPORT_PARAMS")
        doc = store.load(self._data())
        markdown = store.task_markdown(doc, group_id, task_id)
        label = store.task_display_name(doc, task_id)
        filename = re.sub(r'[\\/:*?"<>|]+', "_", label).strip() or "任务记录"
        body = markdown.encode("utf-8")
        self._send(
            200, body, "text/markdown; charset=utf-8",
            {
                "Content-Disposition": (
                    f"attachment; filename=\"task.md\"; "
                    f"filename*=UTF-8''{quote(filename + '.md')}"
                )
            },
        )

    def api_queue(self) -> None:
        body = self._read_json()
        action = self._require(body, "action")
        if action == "pause":
            store.append_audit(self._data(), {"event": "pause", "by": "boss"})
            self._json(200, {"settings": store.set_paused(self._data(), True)})
            return
        if action == "resume":
            store.append_audit(self._data(), {"event": "resume", "by": "boss"})
            settings = store.set_paused(self._data(), False)
            # 调度线程可能在重启后还没起过（它只在入队时启动）：点「继续」必须真的有人去取队列
            runtime.ensure_scheduler(self._data())
            self._json(200, {"settings": settings})
            return
        item_id = self._require(body, "itemId")
        if action == "bump":
            store.append_audit(self._data(), {"event": "bump", "item": item_id})
            self._json(200, {"queue": store.bump_queue(self._data(), item_id)})
            return
        if action == "cancel":
            store.append_audit(self._data(), {"event": "cancel", "item": item_id})
            self._json(200, store.cancel_queue(self._data(), item_id))
            return
        raise store.StoreError(f"未知队列动作：{action}", 400, "QUEUE_ACTION_INVALID")

    def api_scan(self) -> None:
        """建群后点「扫描项目」：CTO 派 PM 生成项目说明.md（CodeMap + 一页摘要）。"""
        body = self._read_json()
        group_id = self._require(body, "groupId")
        doc = store.load(self._data())
        group = store.find_group(doc, group_id)
        workspace = group.get("workspace")
        if not workspace or not Path(workspace).is_dir():
            raise store.StoreError("工作区不存在，无法扫描", 400, "WORKSPACE_MISSING")
        if any(item["groupId"] == group_id and item["role"] == "pm" for item in doc["queue"]):
            raise store.StoreError("PM 已经在扫这个项目了", 409, "SCAN_RUNNING")
        instruction = (
            "扫描这个项目并生成项目说明。步骤：\n"
            "① 调用 codemap_generate（零模型工具）为工作区生成代码地图；\n"
            "② 只读 .dsh/codemap 里的 overview / architecture 页面，不要读源码；\n"
            "③ 写 docs/company/项目说明.md：项目是什么、技术栈、目录结构、关键入口、"
            "核心流程、风险与坑、如何加新功能、常用命令；每条结论带 path:line；\n"
            "④ 常用命令必须在本机实测通过才写；没跑过的命令一律标注「未实测」；\n"
            "⑤ 没有 path:line 证据的结论必须标注「未验证」，禁止猜测；\n"
            "⑥ 用 RESULT 汇报文档路径、页数、实测过的命令与未验证项。\n"
            "禁止 glob **/*，禁止读二进制文件，禁止调用 subagent。"
        )
        assign = store.append_message(
            self._data(), group_id, "cto", "pm", instruction, tag="ASSIGN", system=True,
        )
        item = runtime.enqueue_chain(
            self._data(), group_id, "pm", instruction, assign["id"], priority=1
        )
        self._json(202, {"accepted": True, "task": assign["id"], "queue": item})

    # ── M5.1：任务实体 ──────────────────────────────────────────────────
    def api_tasks_list(self) -> None:
        query = parse_qs(urlsplit(self.path).query)
        group_id = (query.get("groupId") or [None])[0]
        status = (query.get("status") or [None])[0]
        owner = (query.get("owner") or [None])[0]
        doc = store.load(self._data())
        self._json(200, {"tasks": tasks.list_tasks(doc, group_id, status, owner)})

    def api_runs_list(self) -> None:
        query = parse_qs(urlsplit(self.path).query)
        group_id = (query.get("groupId") or [None])[0]
        task_id = (query.get("taskId") or [None])[0]
        try:
            limit = int((query.get("limit") or ["50"])[0])
        except ValueError:
            limit = 50
        doc = store.load(self._data())
        self._json(200, {"runs": runs.list_runs(doc, group_id, task_id, limit)})

    def api_run_get(self, run_id: str) -> None:
        doc = store.load(self._data())
        run = runs.find_run(doc, run_id)
        self._json(200, {"run": runs.run_view(run)})

    def api_tasks_create(self) -> None:
        body = self._read_json()
        result = tasks.create_task(self._data(), body)
        self._json(200, result)

    def api_task_start(self) -> None:
        body = self._read_json()
        task_id = self._require(body, "taskId")
        instruction = body.get("instruction")
        if instruction is not None and not isinstance(instruction, str):
            raise store.StoreError("instruction 必须是字符串", 400, "INSTRUCTION_INVALID")
        self._json(200, runtime.start_task(self._data(), task_id, instruction))

    def api_task_suspend_request(self) -> None:
        """角色申请挂起：不改任务状态，只生成 BOSS 待办由 BOSS 选择。"""
        body = self._read_json()
        task_id = self._require(body, "taskId")
        reason = str(body.get("reason") or "").strip()[:800]
        by = str(body.get("by") or "").strip() or "role"
        if by in ("user", "boss"):
            raise store.StoreError("BOSS 可直接把任务状态改为 suspended", 400, "TASK_USE_DIRECT")
        doc = store.load(self._data())
        task = tasks.find_task(doc, task_id)
        store.find_group(doc, task["groupId"])
        todo = store.mutate(
            self._data(),
            lambda fresh: todos.request_suspend_in_doc(fresh, task_id, reason, by),
        )
        store.append_audit(self._data(), {
            "event": "task.suspend_request", "task": task_id,
            "group": task.get("groupId"), "by": by, "todo": todo.get("id"),
        })
        self._json(200, {"todo": todo})

    def api_task_get(self, task_id: str) -> None:
        doc = store.load(self._data())
        task = tasks.find_task(doc, task_id)
        self._json(200, {"task": tasks.task_view(task)})

    def api_task_patch(self, task_id: str) -> None:
        body = self._read_json()
        result = tasks.update_task(self._data(), task_id, body)
        self._json(200, result)

    def api_task_release(self) -> None:
        """BOSS/后台释放整张或指定文件的认领（不改变任务状态）。"""
        body = self._read_json()
        task_id = self._require(body, "taskId")
        raw_files = body.get("files")
        files = None
        if raw_files is not None:
            if not isinstance(raw_files, list) or not all(isinstance(item, str) for item in raw_files):
                raise store.StoreError("files 必须是路径数组", 400, "TASK_CLAIM_RELEASE_INVALID")
            files = raw_files
        result = tasks.release_claims(
            self._data(), task_id,
            by=str(body.get("by") or "user"), note=str(body.get("note") or ""),
            files=files,
        )
        self._wake_after_claim_change(
            result["task"].get("groupId"), task_id,
            result["task"].get("claimsReleasedFiles") or result["task"].get("files") or [],
            "释放",
        )
        self._json(200, result)

    def api_task_supersede(self) -> None:
        body = self._read_json()
        task_id = self._require(body, "taskId")
        result = tasks.supersede_task(
            self._data(), task_id,
            by=str(body.get("by") or "user"),
            superseded_by=str(body.get("supersededBy") or "") or None,
            note=str(body.get("note") or ""),
        )
        self._wake_after_claim_change(
            result["task"].get("groupId"), task_id,
            result["task"].get("files") or [], "释放并替代",
        )
        self._json(200, result)

    def _wake_after_claim_change(
        self, group_id: str | None, task_id: str, files: list[str], action: str,
    ) -> None:
        """认领释放/任务替代后自动触发一次 CTO 续派，避免释放完仍无人恢复。"""
        if not group_id:
            return
        try:
            doc = store.load(self._data())
            group = store.find_group(doc, group_id)
            if group.get("status") == "closed":
                return
            shown = "、".join(str(item) for item in files[:10]) or "（无）"
            text = (
                f"后台已{action}任务 {task_id} 的文件认领：{shown}。"
                "请检查被认领阻塞的派工，能恢复的立即恢复；仍不能恢复的写清还需哪项授权。"
            )
            message = store.append_message(
                self._data(), group_id, "user", None, text,
            )
            runtime.enqueue_chain(
                self._data(), group_id, "cto",
                "BOSS 刚在群里说：\n" + text
                + "\n\n先判断这句话是哪一类：闲聊 / 问进度 / 问情况（→ 直接回答，别派活），"
                "还是新需求（→ 按四步工作法派活）。",
                message["id"], priority=0,
            )
        except Exception:
            pass

    # ── M5.3：评审 / 合并 ───────────────────────────────────────────────
    def api_task_review(self) -> None:
        body = self._read_json()
        task_id = self._require(body, "taskId")
        decision = self._require(body, "decision")
        comments = body.get("comments") if isinstance(body.get("comments"), list) else []
        by = str(body.get("by") or "lead").strip()
        self._json(200, tasks.review_task(self._data(), task_id, decision, comments, by))

    def api_task_review_request(self) -> None:
        body = self._read_json()
        task_id = self._require(body, "taskId")
        self._json(200, runtime.request_review(self._data(), task_id))

    def api_task_qa_request(self) -> None:
        body = self._read_json()
        task_id = self._require(body, "taskId")
        self._json(200, runtime.request_qa(self._data(), task_id))

    def api_task_evidence(self) -> None:
        body = self._read_json()
        task_id = self._require(body, "taskId")
        items = body.get("items")
        if items is None and "item" in body:
            items = [body["item"]]
        if not isinstance(items, list):
            raise store.StoreError("items 必须是数组", 400, "EVIDENCE_INVALID")
        produced_by = str(body.get("producedBy") or "agent").strip()
        source = str(body.get("source") or "agent").strip()
        self._json(200, evidence.add_evidence(
            self._data(), task_id, items, produced_by=produced_by, source=source
        ))

    def api_task_autocheck(self) -> None:
        body = self._read_json()
        task_id = self._require(body, "taskId")
        self._json(200, evidence.run_auto_checks(self._data(), task_id))

    def api_task_qa(self) -> None:
        body = self._read_json()
        task_id = self._require(body, "taskId")
        decision = self._require(body, "decision")
        comments = body.get("comments") if isinstance(body.get("comments"), list) else []
        by = str(body.get("by") or "qa").strip()
        self._json(200, evidence.qa_decide(self._data(), task_id, decision, comments, by))

    # ── M5.6：冲突 / 护栏 ───────────────────────────────────────────────
    def api_conflict_report(self) -> None:
        body = self._read_json()
        task_id = self._require(body, "taskId")
        files = body.get("files")
        if not isinstance(files, list):
            raise store.StoreError("files 必须是数组", 400, "CONFLICT_FILES_INVALID")
        summary = body.get("summary") if isinstance(body.get("summary"), str) else ""
        by = str(body.get("by") or "lead").strip()
        self._json(200, conflicts.report(self._data(), task_id, files, summary, by))

    def api_conflict_authorize(self) -> None:
        body = self._read_json()
        task_id = self._require(body, "taskId")
        approve = body.get("approve")
        if not isinstance(approve, bool):
            raise store.StoreError("approve 必须是 true/false", 400, "APPROVE_INVALID")
        note = body.get("note") if isinstance(body.get("note"), str) else ""
        self._json(200, conflicts.authorize(self._data(), task_id, approve, note))

    def api_conflict_submit(self) -> None:
        body = self._read_json()
        task_id = self._require(body, "taskId")
        summary = body.get("summary") if isinstance(body.get("summary"), str) else ""
        by = str(body.get("by") or "lead").strip()
        self._json(200, conflicts.submit(self._data(), task_id, summary, by))

    def api_guardrails_list(self) -> None:
        doc = store.load(self._data())
        self._json(200, {
            "guardrails": guardrails.effective(doc),
            "suggestions": {key: guardrails.suggestion(doc, key) for key in guardrails.DEFAULTS},
        })

    def api_guardrails_set(self) -> None:
        body = self._read_json()
        guardrail_id = self._require(body, "id")
        value = body.get("value")
        self._json(200, guardrails.set_value(self._data(), guardrail_id, value))

    def api_guardrails_exception(self) -> None:
        body = self._read_json()
        task_id = self._require(body, "taskId")
        action = self._require(body, "action")
        value = body.get("value")
        self._json(200, guardrails.resolve_pause(self._data(), task_id, action, value))

    def api_merge_request(self) -> None:
        body = self._read_json()
        task_id = self._require(body, "taskId")
        self._json(200, merge.request_merge(self._data(), task_id, body))

    def api_merge_approve(self) -> None:
        body = self._read_json()
        task_id = self._require(body, "taskId")
        approve = body.get("approve")
        if not isinstance(approve, bool):
            raise store.StoreError("approve 必须是 true/false", 400, "APPROVE_INVALID")
        note = body.get("note") if isinstance(body.get("note"), str) else ""
        self._json(200, merge.approve_merge(self._data(), task_id, approve, note))

    def api_merge_execute(self) -> None:
        body = self._read_json()
        token = self._require(body, "token")
        self._json(200, merge.execute_merge(self._data(), token))

    # ── M5.2：团队 / 项目阶段 / recon ───────────────────────────────────
    def api_teams_list(self) -> None:
        query = parse_qs(urlsplit(self.path).query)
        group_id = (query.get("groupId") or [None])[0]
        doc = store.load(self._data())
        self._json(200, {"teams": projects.teams_of(doc, group_id)})

    def api_teams_create(self) -> None:
        body = self._read_json()
        team = projects.create_team(self._data(), body)
        self._json(200, {"team": team})

    def api_teams_update(self) -> None:
        body = self._read_json()
        team_id = self._require(body, "teamId")
        team = projects.update_team(self._data(), team_id, body)
        self._json(200, {"team": team})

    def api_teams_delete(self) -> None:
        body = self._read_json()
        team_id = self._require(body, "teamId")
        self._json(200, projects.delete_team(self._data(), team_id))

    def api_ownership_set(self) -> None:
        """兼容入口：把旧的 {路径: owner} 映射写入新的 fileOwnership 表。"""
        body = self._read_json()
        group_id = self._require(body, "groupId")
        ownership = body.get("ownership")
        if not isinstance(ownership, dict):
            raise store.StoreError("ownership 必须是对象", 400, "TEAM_OWNERSHIP_INVALID")
        for path, owners in ownership.items():
            items = owners if isinstance(owners, list) else [owners]
            for owner in items:
                if owner:
                    store.set_file_owner(
                        self._data(), group_id, str(path), str(owner),
                        by="user", source="boss-override",
                    )
        self._json(200, {
            "groupId": group_id,
            "fileOwnership": store.ownership_table(store.load(self._data()), group_id),
        })

    def api_file_ownership_get(self) -> None:
        query = parse_qs(urlsplit(self.path).query)
        group_id = (query.get("groupId") or [None])[0]
        if not group_id:
            raise store.StoreError("需要 groupId", 400, "GROUP_ID_REQUIRED")
        doc = store.load(self._data())
        self._json(200, {
            "groupId": group_id,
            "fileOwnership": store.ownership_table(doc, group_id),
        })

    def api_file_ownership_patch(self) -> None:
        """后台配置：BOSS 强制设置/清除某路径归属（审计并通知原 owner）。"""
        body = self._read_json()
        group_id = self._require(body, "groupId")
        path = str(body.get("path") or "").strip()
        owner = str(body.get("owner") or "").strip()
        if not path:
            raise store.StoreError("需要 path", 400, "FILE_OWNER_PATH_INVALID")
        doc = store.load(self._data())
        previous, _ = store.owner_for_path(doc, group_id, path)
        if not owner:
            store.remove_file_owner(self._data(), group_id, path, by="user")
            result = None
        else:
            result = store.set_file_owner(
                self._data(), group_id, path, owner,
                by="user", source="boss-override",
            )
            if previous and previous != owner:
                try:
                    store.append_message(
                        self._data(), group_id, "cto", previous,
                        f"BOSS 已将 {path} 的归属从你改为 {owner}（后台配置，已审计）。",
                        tag="ACTION", system=True,
                    )
                except Exception:
                    pass
        self._json(200, {
            "groupId": group_id, "path": path, "owner": owner, "record": result,
            "previousOwner": previous,
        })

    # ── 方案 B：每个组员一个 worktree ───────────────────────────────────
    def _worktree_members(self, doc: dict, group: dict) -> list[str]:
        roles: list[str] = []
        for team in doc.get("teams", []):
            if not (team.get("scope") == "company"
                    or team.get("groupId") in (group["id"], None, "")):
                continue
            for role in team.get("members") or []:
                if role != team.get("leadId") and role not in roles:
                    roles.append(role)
        return roles

    def api_worktrees_list(self) -> None:
        query = parse_qs(urlsplit(self.path).query)
        group_id = (query.get("groupId") or [""])[0].strip()
        doc = store.load(self._data())
        group = store.find_group(doc, group_id)
        workspace = str(group.get("workspace") or "")
        members = self._worktree_members(doc, group)
        mode = group.get("worktreeMode")
        if mode == "task":
            rows = []
            for task in (doc.get("tasks") or [])[-50:]:
                if task.get("groupId") != group["id"]:
                    continue
                if task.get("kind") not in ("implementation", "resolve"):
                    continue
                rows.append(worktrees.status_task(workspace, str(task["id"]), str(task.get("owner") or "")))
            worktree_rows = rows[-30:]
        else:
            worktree_rows = [worktrees.status(workspace, role) for role in members]
        self._json(200, {
            "groupId": group["id"],
            "enabled": bool(group.get("worktreeMode")),
            "mode": "task" if mode == "task" else ("role" if mode else "off"),
            "workspace": workspace,
            "isGit": worktrees.is_repo(workspace),
            "hasCommit": worktrees.has_commit(workspace) if worktrees.is_repo(workspace) else False,
            "baseBranch": worktrees.base_branch(workspace) if worktrees.is_repo(workspace) else "",
            "root": str(worktrees.worktree_root(workspace)),
            "worktrees": worktree_rows,
        })

    def api_worktrees_action(self) -> None:
        body = self._read_json()
        group_id = self._require(body, "groupId")
        action = self._require(body, "action")
        doc = store.load(self._data())
        group = store.find_group(doc, group_id)
        workspace = str(group.get("workspace") or "")
        members = self._worktree_members(doc, group)
        if action in ("enable", "disable"):
            if action == "enable":
                if not worktrees.is_repo(workspace):
                    raise store.StoreError("工作区不是 git 仓库，不能开 worktree", 400, "WORKSPACE_NOT_GIT")
                if not worktrees.has_commit(workspace):
                    raise store.StoreError(
                        "仓库还没有任何提交，先在主工作区提交一次", 409, "WORKSPACE_NO_COMMIT"
                    )
            new_mode = "task" if action == "enable" else False
            store.set_group_worktree_mode(self._data(), group_id, new_mode)
            created: list[dict] = []
            if action == "enable":
                created.append({
                    "ok": True,
                    "mode": "task",
                    "note": "任务级 worktree：起实现任务时按任务创建独立 worktree/分支。",
                })
            store.append_audit(self._data(), {
                "event": f"worktree.{action}", "group": group_id, "members": members,
            })
            self._json(200, {
                "groupId": group_id, "enabled": action == "enable",
                "members": members, "created": created,
            })
            return
        if action == "reset":
            if group.get("worktreeMode") == "task":
                task_id = self._require(body, "taskId")
                path = worktrees.reset_task(workspace, task_id)
                store.append_audit(self._data(), {
                    "event": "worktree.reset", "group": group_id, "task": task_id,
                })
                self._json(200, {"groupId": group_id, "taskId": task_id, "path": str(path)})
                return
            role = self._require(body, "role")
            if role not in members:
                raise store.StoreError(f"{role} 不是这个群的组员", 400, "WORKTREE_ROLE_INVALID")
            path = worktrees.reset(workspace, role)
            store.append_audit(self._data(), {
                "event": "worktree.reset", "group": group_id, "role": role,
            })
            self._json(200, {"groupId": group_id, "role": role, "path": str(path)})
            return
        raise store.StoreError(f"未知 worktree 动作：{action}", 400, "WORKTREE_ACTION_INVALID")

    def api_projects_get(self) -> None:
        query = parse_qs(urlsplit(self.path).query)
        group_id = (query.get("groupId") or [None])[0]
        if not group_id:
            raise store.StoreError("需要 groupId", 400, "GROUP_ID_REQUIRED")
        doc = store.load(self._data())
        self._json(200, {"project": projects.project_view(doc, group_id)})

    def api_projects_lifecycle(self) -> None:
        body = self._read_json()
        group_id = self._require(body, "groupId")
        lifecycle = self._require(body, "lifecycle")
        self._json(200, projects.set_lifecycle(self._data(), group_id, lifecycle))

    def api_recon_start(self) -> None:
        body = self._read_json()
        self._json(200, projects.start_recon(self._data(), body))

    def api_recon_complete(self) -> None:
        body = self._read_json()
        self._json(200, projects.complete_recon(self._data(), body))

    # ── M4：人才池 / 招聘 ────────────────────────────────────────────────
    def api_pool(self) -> None:
        doc = store.load(self._data())
        payload = store.pool_view(doc)
        payload["taxonomy"] = talent.taxonomy()
        self._json(200, payload)

    def api_talent_search(self) -> None:
        body = self._read_json()
        brief = body.get("brief") or ""
        if not isinstance(brief, str):
            raise store.StoreError("brief 必须是字符串", 400, "BRIEF_INVALID")
        need_raw = body.get("need") if isinstance(body.get("need"), dict) else None
        need, missing = talent.parse_need(brief, need_raw)
        try:
            limit = int(body.get("limit") or 5)
        except (TypeError, ValueError):
            limit = 5
        doc = store.load(self._data())
        roles = {row["roleId"]: row for row in store.pool_view(doc)["roles"]}
        self._json(200, {
            "matches": talent.search(roles, need, max(1, min(20, limit))),
            "threshold": 70,
            "need": need,
            "missing": missing,
        })

    def api_talent_center_get(self) -> None:
        doc = store.load(self._data())
        group = store.find_hr_group(doc)
        if group is None:
            raise store.StoreError("还没有人才中心，先创建一个", 404, "CENTER_NOT_FOUND")
        self._json(200, {"group": store.group_view(group, doc)})

    def api_talent_center_post(self) -> None:
        workspace = str(BOARD.parent / "docs" / "company" / "roles")
        group = store.ensure_hr_group(self._data(), workspace)
        doc = store.load(self._data())
        fresh = store.find_group(doc, group["id"])
        self._json(200, {"group": store.group_view(fresh, doc)})

    def api_hire_accept(self) -> None:
        body = self._read_json()
        role_id = self._require(body, "roleId")
        target = self._require(body, "targetGroupId")
        result = store.accept_recommendation(self._data(), role_id, target)
        if result["added"]:
            runtime.onboard_role(
                self._data(), target, role_id, "由人才池推荐采纳。"
            )
            store.append_audit(self._data(), {
                "event": "hire.accept", "role": role_id, "group": target,
            })
        self._json(200, result)

    def api_hire_approve(self) -> None:
        body = self._read_json()
        hire_id = self._require(body, "hireId")
        approve = body.get("approve")
        if not isinstance(approve, bool):
            raise store.StoreError("approve 必须是 true/false", 400, "APPROVE_INVALID")
        target = body.get("targetGroupId")
        if target is not None and not isinstance(target, str):
            raise store.StoreError("targetGroupId 必须是字符串", 400, "TARGET_INVALID")
        note = body.get("note") if isinstance(body.get("note"), str) else ""
        result = store.decide_hire(self._data(), hire_id, approve, target, note)
        if approve and not result.get("idempotent"):
            runtime.onboard_role(
                self._data(), result["groupId"], result["role"]["id"], "由 BOSS 批准入职。"
            )
            store.append_audit(self._data(), {
                "event": "hire.approve", "hire": hire_id,
                "role": result["role"]["id"], "group": result["groupId"],
            })
        elif not approve:
            store.append_audit(self._data(), {"event": "hire.reject", "hire": hire_id})
        self._json(200, result)

    def api_hires(self) -> None:
        query = parse_qs(urlsplit(self.path).query)
        group_id = (query.get("groupId") or [None])[0]
        state = (query.get("state") or [None])[0]
        doc = store.load(self._data())
        rows = list(doc.get("hires") or [])
        if group_id:
            rows = [row for row in rows if row.get("groupId") == group_id]
        if state:
            rows = [row for row in rows if row.get("state") == state]
        self._json(200, {"hires": rows})

    def api_role_status(self) -> None:
        body = self._read_json()
        role_id = self._require(body, "roleId")
        active = body.get("active")
        if not isinstance(active, bool):
            raise store.StoreError("active 必须是 true/false", 400, "ACTIVE_INVALID")
        role = store.set_role_active(self._data(), role_id, active)
        store.append_audit(self._data(), {
            "event": "role.retire" if not active else "role.resume",
            "role": role_id,
        })
        self._json(200, {"role": role})

    # ── 组织人事：员工、岗位任命、裁员、人才池档案 ─────────────────────────
    def api_org(self) -> None:
        doc = store.load(self._data())
        self._json(200, org.org_view(doc))

    def api_org_appoint(self) -> None:
        body = self._read_json()
        role_id = self._require(body, "roleId")
        position_id = self._require(body, "positionId")
        view = store.mutate(self._data(), lambda doc: org.appoint(doc, role_id, position_id))
        store.append_audit(self._data(), {
            "event": "employee.appoint", "role": role_id,
            "position": position_id, "by": "boss",
        })
        self._json(200, {"org": view})

    def api_org_layoff(self) -> None:
        body = self._read_json()
        role_id = self._require(body, "roleId")
        note = body.get("note") if isinstance(body.get("note"), str) else ""
        view = store.mutate(self._data(), lambda doc: org.layoff(doc, role_id, note))
        store.append_audit(self._data(), {
            "event": "employee.layoff", "role": role_id, "by": "boss",
            "note": note[:200],
        })
        self._json(200, {"org": view})

    def api_org_evaluate(self) -> None:
        body = self._read_json()
        role_id = self._require(body, "roleId")
        probability = body.get("probability")
        note = body.get("note") if isinstance(body.get("note"), str) else ""
        view = store.mutate(
            self._data(), lambda doc: org.evaluate(doc, role_id, probability, note)
        )
        store.append_audit(self._data(), {
            "event": "talent.evaluate", "role": role_id, "probability": probability,
            "by": "hr",
        })
        self._json(200, {"org": view})

    def api_org_pool_delete(self) -> None:
        body = self._read_json()
        role_id = self._require(body, "roleId")
        view = store.mutate(self._data(), lambda doc: org.delete_pool_entry(doc, role_id))
        store.append_audit(self._data(), {
            "event": "talent.pool_delete", "role": role_id, "by": "hr",
        })
        self._json(200, {"org": view})

    # ── 评审档案 / 版本副本 / 技能规则 / 测试报告门禁 ─────────────────────
    def api_governance(self) -> None:
        doc = store.load(self._data())
        self._json(200, governance.view(doc, include_content=True))

    def api_docs_create(self) -> None:
        body = self._read_json()
        view = store.mutate(self._data(), lambda doc: governance.create_document(doc, body))
        store.append_audit(self._data(), {
            "event": "document.create", "document": view.get("id"),
            "type": view.get("type"), "group": view.get("groupId"),
            "version": view.get("currentVersion"), "file": view.get("currentFile"),
        })
        self._json(200, {"document": view})

    def api_docs_copy(self) -> None:
        body = self._read_json()
        doc_id = self._require(body, "docId")
        by = body.get("by") if isinstance(body.get("by"), str) else None
        view = store.mutate(self._data(), lambda doc: governance.copy_document(doc, doc_id, by))
        store.append_audit(self._data(), {
            "event": "document.copy", "document": doc_id,
            "version": view.get("currentVersion"), "file": view.get("currentFile"),
        })
        self._json(200, {"document": view})

    def api_docs_update_version(self) -> None:
        body = self._read_json()
        doc_id = self._require(body, "docId")
        version_id = body.get("versionId") if isinstance(body.get("versionId"), str) else None
        content = body.get("content")
        pass_rate = body.get("passRate")
        view = store.mutate(
            self._data(),
            lambda doc: governance.update_version(doc, doc_id, version_id, content, pass_rate),
        )
        store.append_audit(self._data(), {
            "event": "document.version.update", "document": doc_id,
            "version": view.get("currentVersion"),
        })
        self._json(200, {"document": view})

    def api_docs_submit(self) -> None:
        body = self._read_json()
        doc_id = self._require(body, "docId")
        by = body.get("by") if isinstance(body.get("by"), str) else None
        view = store.mutate(self._data(), lambda doc: governance.submit_document(doc, doc_id, by))
        store.append_audit(self._data(), {
            "event": "document.submit", "document": doc_id,
            "version": view.get("currentVersion"), "outcome": view.get("outcome"),
            "status": view.get("status"),
        })
        self._json(200, {"document": view})

    def api_docs_vote(self) -> None:
        body = self._read_json()
        doc_id = self._require(body, "docId")
        reviewer = self._require(body, "reviewer")
        verdict = self._require(body, "verdict")
        comments = body.get("comments")
        blocking = body.get("blocking")
        if blocking is not None and not isinstance(blocking, bool):
            raise store.StoreError("blocking 必须是 true/false", 400, "BLOCKING_INVALID")
        view = store.mutate(
            self._data(),
            lambda doc: governance.cast_vote(doc, doc_id, reviewer, verdict, comments, blocking),
        )
        store.append_audit(self._data(), {
            "event": "document.vote", "document": doc_id,
            "reviewer": reviewer, "verdict": verdict,
            "status": view.get("status"),
        })
        self._json(200, {"document": view})

    def api_docs_arbitrate(self) -> None:
        body = self._read_json()
        doc_id = self._require(body, "docId")
        decider = self._require(body, "decider")
        decision = self._require(body, "decision")
        note = body.get("note") if isinstance(body.get("note"), str) else ""
        conditions = body.get("conditions")
        content = body.get("content") if isinstance(body.get("content"), str) else None
        view = store.mutate(
            self._data(),
            lambda doc: governance.arbitrate(
                doc, doc_id, decider, decision, note, conditions, content
            ),
        )
        store.append_audit(self._data(), {
            "event": "document.arbitrate", "document": doc_id,
            "decider": decider, "decision": decision,
        })
        self._json(200, {"document": view})

    def api_docs_condition_check(self) -> None:
        body = self._read_json()
        doc_id = self._require(body, "docId")
        by = self._require(body, "by")
        passed = body.get("passed")
        if not isinstance(passed, bool):
            raise store.StoreError("passed 必须是 true/false", 400, "PASSED_INVALID")
        note = body.get("note") if isinstance(body.get("note"), str) else ""
        view = store.mutate(
            self._data(),
            lambda doc: governance.condition_check(doc, doc_id, by, passed, note),
        )
        store.append_audit(self._data(), {
            "event": "document.condition_check", "document": doc_id,
            "by": by, "passed": passed,
        })
        self._json(200, {"document": view})

    def api_lessons_create(self) -> None:
        body = self._read_json()
        role_id = self._require(body, "roleId")
        title = self._require(body, "title")
        observation = str(body.get("observation") or "")
        tags = body.get("tags") if isinstance(body.get("tags"), list) else []
        source = str(body.get("source") or "manual")
        evidence = body.get("evidence") if isinstance(body.get("evidence"), list) else []
        lesson = store.mutate(
            self._data(),
            lambda doc: governance.record_lesson(
                doc, role_id, title, observation, tags, source, evidence
            ),
        )
        store.append_audit(self._data(), {
            "event": "lesson.create", "role": role_id, "lesson": lesson.get("id"),
        })
        self._json(200, {"lesson": lesson})

    def api_skills_promote(self) -> None:
        body = self._read_json()
        lesson_id = self._require(body, "lessonId")
        by = self._require(body, "by")
        as_rule = bool(body.get("asRule"))
        scope = body.get("scope") if isinstance(body.get("scope"), str) else None
        item = store.mutate(
            self._data(),
            lambda doc: governance.promote_lesson(doc, lesson_id, by, as_rule, scope),
        )
        store.append_audit(self._data(), {
            "event": "lesson.promote", "lesson": lesson_id, "by": by,
            "asRule": as_rule, "result": item.get("id"),
        })
        self._json(200, {"rule" if as_rule else "skill": item})

    # ── 角色成长档案：草稿 → 确认 → 追加实践手册（append-only） ─────────────
    def api_role_growth(self) -> None:
        doc = store.load(self._data())
        self._json(200, role_growth.view(doc))

    def api_role_growth_propose(self) -> None:
        body = self._read_json()
        def fn(doc):
            return role_growth.propose_manual(doc, body)
        proposal = store.mutate(self._data(), fn)
        store.append_audit(self._data(), {
            "event": "role_growth.propose", "proposal": proposal.get("id"),
            "role": proposal.get("roleId"), "source": proposal.get("source"),
        })
        self._json(200, {
            "proposal": proposal,
            "growth": role_growth.view(store.load(self._data())),
        })

    def api_role_growth_accept(self) -> None:
        body = self._read_json()
        proposal_id = self._require(body, "proposalId")
        by = self._require(body, "by")
        title = body.get("title") if "title" in body else None
        content = body.get("body") if "body" in body else None
        note = body.get("note") or ""
        result = store.mutate(
            self._data(),
            lambda doc: role_growth.accept_proposal(
                doc, proposal_id, by, title=title, body=content, note=note
            ),
        )
        entry = result["entry"]
        store.append_audit(self._data(), {
            "event": "role_growth.accept", "proposal": proposal_id,
            "role": entry.get("roleId"), "entry": entry.get("id"),
            "version": entry.get("version"), "by": result["by"],
        })
        try:
            # 角色说明 Markdown 随确认即时刷新（实践手册 + 版本）；生成失败不影响已落库的采纳结果。
            role_docs.export_all(store.load(self._data()), role_docs.default_out_dir())
        except Exception:
            traceback.print_exc(file=sys.stderr)
        self._json(200, {
            "result": result,
            "growth": role_growth.view(store.load(self._data())),
        })

    def api_role_growth_reject(self) -> None:
        body = self._read_json()
        proposal_id = self._require(body, "proposalId")
        by = self._require(body, "by")
        note = body.get("note") or ""
        result = store.mutate(
            self._data(),
            lambda doc: role_growth.reject_proposal(doc, proposal_id, by, note=note),
        )
        store.append_audit(self._data(), {
            "event": "role_growth.reject", "proposal": proposal_id,
            "by": result["by"], "note": str(note)[:160],
        })
        self._json(200, {
            "result": result,
            "growth": role_growth.view(store.load(self._data())),
        })

    def api_role_model(self) -> None:
        """M6：设置/清除某个角色的模型（传空字符串恢复角色卡默认值）。"""
        body = self._read_json()
        role = self._require(body, "role")
        model = body.get("model")
        if model == "":
            model = None
        effort = body.get("reasoningEffort")
        result = store.set_role_model(self._data(), role, model, effort)
        store.append_audit(self._data(), {
            "event": "role_model", "role": role,
            "model": result["model"], "reasoningEffort": result["reasoningEffort"],
        })
        self._json(200, result)

    def api_settings(self) -> None:
        body = self._read_json()
        limit = body.get("limit")
        keep = body.get("keep")
        routing = body.get("modelRouting")
        delegation = body.get("delegation")
        max_requests = body.get("maxRequestsPerTask")
        for name, value in (("limit", limit), ("keep", keep),
                            ("maxRequestsPerTask", max_requests)):
            if value is not None and not isinstance(value, int):
                raise store.StoreError(f"{name} 必须是整数", 400, "SETTINGS_INVALID")
        settings = store.update_settings(
            self._data(), limit, keep, routing, delegation, max_requests
        )
        try:
            runtime.set_quota_limit(int((settings or {}).get("quotaSafety", 200)))
        except Exception:
            pass
        self._json(200, {"settings": settings})

    def log_message(self, fmt: str, *args: object) -> None:
        if getattr(self.server, "verbose", False):
            sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))


class Server(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = False

    def handle_error(self, request, client_address) -> None:
        """浏览器关页/刷新会主动掐断 keep-alive 连接；这不是服务故障，不往 stderr 刷 traceback。"""
        error = sys.exc_info()[1]
        if isinstance(error, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)

    def __init__(
        self,
        addr: tuple[str, int],
        data_path: Path,
        workspace_root: str | None,
        verbose: bool = False,
    ):
        self.data_path = Path(data_path)
        self.workspace_root = workspace_root
        self.verbose = verbose
        super().__init__(addr, Handler)


def probe_port(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def recover_after_restart(data_path: Path) -> dict:
    """重启恢复：中断的活重新排队（不丢），调度器暂停，等 BOSS 点「继续」。

    - 还在队列里的任务：原样保留；
    - 已经出队、跑一半被中断的链路：按成员上的链路上下文重新入队，点「继续」即续跑；
    - 没有链路上下文的中断角色（老数据 / 手动改的状态）：只能标「卡住了」，需重新派活；
    - 上一进程留下的 running 运行记录：标记为中断，并清理可能还活着的角色子进程
      （否则重新排队后新旧两条链路会同时改同一批文件）。
    """
    groups_hit: list[str] = []
    to_enqueue: list[tuple[str, str, str, dict]] = []
    lost: list[str] = []
    stale_pids: list[int] = []
    worktree_groups: list[tuple[str, str]] = []

    def fn(doc: dict) -> None:
        for group in doc["groups"]:
            if group.get("worktreeMode") and group.get("workspace"):
                worktree_groups.append((group["id"], str(group["workspace"])))
        for run in doc.get("runs", []):
            if run.get("status") == "running":
                run["status"] = "interrupted"
                run["state"] = "crashed"
                run["error"] = "服务重启中断"
                run["finishedAt"] = store.now_iso()
                if run.get("pid"):
                    stale_pids.append(int(run["pid"]))
        existing = {
            (
                item["groupId"], item["role"], item["kind"],
                (item.get("payload") or {}).get("source")
                or (item.get("payload") or {}).get("taskId"),
            )
            for item in doc.get("queue", [])
        }
        queued_roles = {(item["groupId"], item["role"]) for item in doc.get("queue", [])}
        for group in doc["groups"]:
            hit = False
            for member in group["members"]:
                if member.get("state") not in ("working", "thinking", "queued"):
                    continue
                hit = True
                chain = member.get("chain") or {}
                kind = str(chain.get("kind") or "chain")
                text = chain.get("text")
                source = chain.get("source")
                if not text:
                    # 没有链路上下文：队列里还有这个角色的活就保持排队，否则只能重新派活
                    if (group["id"], member["role"]) in queued_roles:
                        member["state"] = "queued"
                        member["note"] = "服务重启，队列里有它的任务，点「继续」开跑"
                        member["currentTask"] = None
                    else:
                        member["state"] = "blocked"
                        member["note"] = "服务重启中断，需重新派活"
                        member["currentTask"] = None
                        lost.append(f"{group['id']}:{member['role']}")
                    continue
                key = (group["id"], member["role"], kind, source)
                if key not in existing:
                    existing.add(key)
                    to_enqueue.append((group["id"], member["role"], kind, chain))
                member["state"] = "queued"
                member["note"] = "服务重启中断，已重新排队，点「继续」开跑"
                member["currentTask"] = f"{source} 排队中（重启后重新排队）"
                member.pop("chain", None)
            if hit:
                groups_hit.append(group["id"])
        return None

    store.mutate(data_path, fn)

    # 方案 B：清掉失效的 worktree 登记；主工作区若停在半路 cherry-pick 上，撤销掉重新来
    for gid, workspace in worktree_groups:
        try:
            worktrees.prune(workspace)
            if worktrees.cherry_pick_in_progress(workspace):
                worktrees.cherry_pick_abort(workspace)
                store.append_message(
                    data_path, gid, "cto", "user",
                    "服务重启时主工作区还有一次没解完的合并冲突，已撤销；请重新请求合并。",
                    tag="ESCALATE",
                )
        except Exception:
            pass

    requeued = 0
    for group_id, role, kind, chain in to_enqueue:
        try:
            if kind == "role":
                store.enqueue(
                    data_path, group_id, role, "role",
                    {"instruction": chain["text"], "taskId": chain.get("taskId")}, 2,
                )
            else:
                store.enqueue(
                    data_path, group_id, role, "chain",
                    {"text": chain["text"], "source": chain.get("source"),
                     "taskId": chain.get("taskId")}, 1,
                )
            requeued += 1
        except store.StoreError:
            lost.append(f"{group_id}:{role}")

    killed = runtime.reap_orphans(stale_pids)
    queued = len(store.load(data_path).get("queue", []))
    interrupted = requeued + len(lost)
    if interrupted or queued:
        store.set_paused(data_path, True)
        for gid in groups_hit:
            try:
                store.append_message(
                    data_path, gid, "cto", "user",
                    f"服务重启：{requeued} 个中断任务已重新排队，{len(lost)} 个需重新派活，"
                    f"队列里共 {queued} 个。调度器已暂停，确认后点「继续」再跑。",
                    tag="ESCALATE",
                )
            except Exception:
                pass
    if requeued or lost or killed:
        try:
            store.append_audit(data_path, {
                "event": "restart.recover", "requeued": requeued, "lost": lost,
                "killed": killed, "queued": queued,
            })
        except Exception:
            pass
    return {
        "interrupted": interrupted, "requeued": requeued, "lost": lost,
        "queued": queued, "groups": groups_hit, "killed": killed,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="虚拟公司看板 M1")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8850)
    ap.add_argument("--data", default=str(BOARD.parent / "data" / "groups.json"))
    ap.add_argument(
        "--root", default=None,
        help="允许绑定的工作区根目录（也可用环境变量 VC_WORKSPACE_ROOT 指定）",
    )
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args(argv)

    data_path = Path(args.data).resolve()
    data_path.parent.mkdir(parents=True, exist_ok=True)
    root = str(Path(
        args.root or os.environ.get("VC_WORKSPACE_ROOT") or str(
            Path.home() / "Documents" / "deepseek-harness" / "default-workspace"
        )
    ).expanduser().resolve())

    # 重启恢复：上一进程里在跑/排队的任务一律重新排队，队列保留但不自动开跑（避免没人看着烧额度）
    recovered = recover_after_restart(data_path)
    try:
        runtime.set_quota_limit(store.merge_settings(store.load(data_path)).get("quotaSafety", 200))
    except Exception:
        pass
    try:
        reconcile.reconcile(data_path)
    except Exception:
        pass
    # 调度线程必须先起来：它只在「有人入队」时启动，重启后队列里可能还留着活。
    # 不补这一下，BOSS 点「继续」只会改一个标志位，没人去取队列。
    runtime.ensure_scheduler(data_path)
    if recovered["interrupted"] or recovered["queued"]:
        print(
            f"重启恢复：{recovered['requeued']} 个中断任务已重新排队，"
            f"{len(recovered['lost'])} 个需重新派活，队列共 {recovered['queued']} 个；"
            "调度器默认暂停，点「继续」才开跑。",
            flush=True,
        )

    if probe_port(args.host, args.port):
        print(f"启动失败：{args.host}:{args.port} 已被占用。换个 --port，或先停掉旧实例。", file=sys.stderr)
        return 2
    try:
        httpd = Server((args.host, args.port), data_path, root, args.verbose)
    except OSError as exc:
        print(f"启动失败：无法绑定 {args.host}:{args.port}（{exc}）", file=sys.stderr)
        return 2
    print(f"虚拟公司看板：http://{args.host}:{args.port}", flush=True)
    print(f"数据：{data_path}", flush=True)
    print(f"工作区根：{root}", flush=True)
    print("停止：在这个窗口按 Ctrl+C。", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        stopped = runtime.shutdown()
        print(f"\n收到 Ctrl+C：已停掉 {stopped} 个在跑的角色，服务退出。"
              "中断的链路下次启动会重新排队，点「继续」续跑。", flush=True)
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
