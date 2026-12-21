"""BOSS 待办：把需要 BOSS 拍板的消息收敛成可逐条答复的卡片。

规则：
- 只从「有活跃任务的项目群」提取，避免把历史群聊和已收尾项目翻出来；
- 只取 BOSS 最后一次发言之后的消息；
- 只取发给 BOSS 且带决策请求的消息；
- 每个群只保留一条待办，详情里聚合本轮多条待拍板消息；
- BOSS 在群里发言，或通过待办输入框答复后，自动关闭对应待办。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import store

_BOSS_REQUEST = re.compile(
    r"((请|需|待|由|要).{0,8}(您|你|BOSS)"
    r"|(您|你|BOSS).{0,12}(决定|裁定|确认|批准|授权|拍板|关单|安排|放行|选择|审批))",
    re.IGNORECASE,
)
_TERMINAL = {"done", "cancelled", "superseded"}
SUSPEND_OPTIONS = [
    {"id": "opt-approve", "label": "批准挂起"},
    {"id": "opt-continue", "label": "继续执行"},
    {"id": "opt-adjust", "label": "调整计划后再执行"},
]


def _short(text: Any, limit: int = 120) -> str:
    value = re.sub(r"\s+", " ", str(text or "")).strip()
    return value[:limit] + ("…" if len(value) > limit else "")


def _decision_options(text: str) -> tuple[str, list[dict[str, str]]]:
    """根据决策内容生成少量候选选项；没有明确选项时给通用选项。"""
    sound = bool(re.search(r"声光|声卡|实机|声音|可闻", text))
    deploy = bool(re.search(r"t-104|部署补验|干净机|Inno\s*Setup|ISCC|GATE\s*FAIL", text, re.I))
    labels: list[str] = []
    if sound:
        labels += [
            "提供声卡/实机环境，继续声光验证",
            "批准声光实机项按现有证据有条件验收",
        ]
    if deploy:
        labels += [
            "提供 Win10/Win11 干净机与 Inno Setup 6，继续部署补验",
            "批准 t-104 按现有证据有条件验收关单",
        ]
    if sound or deploy:
        labels.append("继续等待环境，暂不关单")
    else:
        labels = ["同意当前建议", "先暂缓，等待更多信息", "要求补充方案/返工"]
    labels = list(dict.fromkeys(labels))
    multi = bool(re.search(r"多选|可多选|分别选择|多项|各自", text))
    single = bool(re.search(r"单选|二选一|三选一|任选其一|选择其一", text))
    selection = "multi" if multi or (sound and deploy and not single) else "single"
    return selection, [
        {"id": f"opt-{index}", "label": label}
        for index, label in enumerate(labels, start=1)
    ]


def _needs_boss(message: dict[str, Any]) -> bool:
    if message.get("from") == "user" or message.get("to") != "user":
        return False
    text = str(message.get("text") or "")
    tag = message.get("tag")
    if tag in ("ASK", "CLARIFY"):
        return True
    if tag in ("ESCALATE", "BLOCKED", "RESULT", "ACTION", "ANSWER", "REVIEW", "PLAN"):
        return bool(_BOSS_REQUEST.search(text))
    return False


def _has_active_tasks(doc: dict[str, Any], group_id: str) -> bool:
    return any(
        task.get("groupId") == group_id and task.get("status") not in _TERMINAL
        for task in doc.get("tasks") or []
    )


def _next_id(todos: list[dict[str, Any]]) -> str:
    used = {str(item.get("id") or "") for item in todos}
    n = 1
    while f"todo-{n}" in used:
        n += 1
    return f"todo-{n}"


def sync_in_doc(doc: dict[str, Any]) -> bool:
    todos = doc.setdefault("bossTodos", [])
    scan = doc.setdefault("bossTodoScan", {})
    initialized = bool(doc.get("bossTodoInitialized"))
    changed = False
    task_status = {
        str(task.get("id")): str(task.get("status") or "")
        for task in doc.get("tasks") or []
    }
    # 挂起申请对应的任务已经收口/已被挂起 → 申请自动失效
    for item in todos:
        if item.get("status") != "open" or item.get("kind") != "suspend-request":
            continue
        state = task_status.get(str(item.get("taskId") or ""))
        if state in ("done", "cancelled", "superseded", "suspended") or state is None:
            item["status"] = "closed"
            item["closedAt"] = store.now_iso()
            item["closedReason"] = "task_terminal"
            changed = True
    for group in doc.get("groups") or []:
        gid = str(group.get("id") or "")
        messages = group.get("messages") or []
        last_seq = max((int(m.get("seq") or 0) for m in messages), default=0)
        last_user_seq = max(
            (int(m.get("seq") or 0) for m in messages if m.get("from") == "user"),
            default=0,
        )

        # BOSS 已在群里回复：此前的待办视为已处理。
        open_rows = [
            item for item in todos
            if item.get("groupId") == gid and item.get("status") == "open"
            and item.get("kind") != "suspend-request"
        ]
        for item in open_rows:
            if int(item.get("sourceSeq") or 0) <= last_user_seq:
                item["status"] = "answered"
                item["answeredAt"] = store.now_iso()
                item["answerSource"] = "group-reply"
                changed = True
        open_rows = [
            item for item in todos
            if item.get("groupId") == gid and item.get("status") == "open"
            and item.get("kind") != "suspend-request"
        ]
        if not initialized and not open_rows and not _has_active_tasks(doc, gid):
            scan[gid] = last_seq
            continue

        if initialized and not open_rows:
            floor = max(last_user_seq, int(scan.get(gid) or 0))
        else:
            floor = last_user_seq
        candidates = [
            message for message in messages
            if int(message.get("seq") or 0) > floor and _needs_boss(message)
        ]
        scan[gid] = last_seq
        if not candidates:
            continue
        latest = candidates[-1]
        detail = "\n\n".join(
            f"【{message.get('seq')}】{message.get('from')} → 你：\n{message.get('text') or ''}"
            for message in candidates[-5:]
        )[:6000]
        selection, options = _decision_options(detail)
        existing = next(
            (
                item for item in todos
                if item.get("groupId") == gid and item.get("status") == "open"
                and item.get("kind") != "suspend-request"
            ),
            None,
        )
        source_id = str(latest.get("id") or "")
        if existing is not None:
            if (
                existing.get("sourceMessageId") != source_id
                or existing.get("detail") != detail
                or existing.get("selection") != selection
                or existing.get("options") != options
            ):
                existing.update({
                    "sourceMessageId": source_id,
                    "sourceSeq": int(latest.get("seq") or 0),
                    "title": f"{group.get('title') or gid} · 需要你拍板",
                    "summary": _short(latest.get("text")),
                    "detail": detail,
                    "selection": selection,
                    "options": options,
                    "updatedAt": store.now_iso(),
                })
                changed = True
            continue
        item = {
            "id": _next_id(todos),
            "groupId": gid,
            "groupTitle": str(group.get("title") or gid),
            "sourceMessageId": source_id,
            "sourceSeq": int(latest.get("seq") or 0),
            "title": f"{group.get('title') or gid} · 需要你拍板",
            "summary": _short(latest.get("text")),
            "detail": detail,
            "selection": selection,
            "options": options,
            "createdAt": store.now_iso(),
            "updatedAt": store.now_iso(),
            "status": "open",
        }
        todos.append(item)
        changed = True
    if not initialized:
        doc["bossTodoInitialized"] = True
        changed = True
    return changed


def request_suspend_in_doc(
    doc: dict[str, Any], task_id: str, reason: str, by: str,
) -> dict[str, Any]:
    """角色申请挂起：不改变任务状态，只给 BOSS 生成一条可选择的待办。"""
    task = next((t for t in doc.get("tasks") or [] if t.get("id") == task_id), None)
    if task is None:
        raise store.StoreError(f"任务不存在：{task_id}", 404, "TASK_NOT_FOUND")
    state = str(task.get("status") or "")
    if state in ("done", "cancelled", "superseded"):
        raise store.StoreError("任务已经收口，不需要申请挂起", 409, "TASK_ALREADY_CLOSED")
    if state == "suspended":
        raise store.StoreError("任务已经挂起", 409, "TASK_ALREADY_SUSPENDED")
    todos = doc.setdefault("bossTodos", [])
    group = next(
        (g for g in doc.get("groups") or [] if g.get("id") == task.get("groupId")), None
    )
    group_title = str((group or {}).get("title") or task.get("groupId") or "")
    summary = f"{by} 申请挂起：{reason or '未填写理由'}"
    existing = next(
        (
            item for item in todos
            if item.get("kind") == "suspend-request"
            and item.get("taskId") == task_id
            and item.get("status") == "open"
        ),
        None,
    )
    if existing is not None:
        existing.update({
            "summary": _short(summary),
            "detail": f"任务 {task_id}「{task.get('name') or task.get('title') or task_id}」\n"
                      f"申请人：{by}\n理由：{reason or '未填写'}\n"
                      f"当前状态：{state}",
            "requestReason": reason,
            "updatedAt": store.now_iso(),
        })
        return existing
    todo = {
        "id": _next_id(todos),
        "kind": "suspend-request",
        "groupId": str(task.get("groupId") or ""),
        "groupTitle": group_title,
        "taskId": task_id,
        "title": f"挂起申请：{task.get('name') or task.get('title') or task_id}",
        "summary": _short(summary),
        "detail": f"任务 {task_id}「{task.get('name') or task.get('title') or task_id}」\n"
                  f"申请人：{by}\n理由：{reason or '未填写'}\n"
                  f"当前状态：{state}",
        "requestedBy": by,
        "requestReason": reason,
        "selection": "single",
        "options": [dict(item) for item in SUSPEND_OPTIONS],
        "createdAt": store.now_iso(),
        "updatedAt": store.now_iso(),
        "status": "open",
    }
    todos.append(todo)
    return todo


def sync(path: str | Path) -> bool:
    doc = store.load(path)
    if not sync_in_doc(doc):
        return False

    def fn(fresh: dict[str, Any]) -> None:
        sync_in_doc(fresh)
        return None

    store.mutate(path, fn)
    return True


def view(doc: dict[str, Any]) -> list[dict[str, Any]]:
    rows = [item for item in doc.get("bossTodos") or [] if item.get("status") == "open"]
    rows.sort(key=lambda item: (item.get("updatedAt") or "", item.get("createdAt") or ""), reverse=True)
    return rows


def find(doc: dict[str, Any], todo_id: str) -> dict[str, Any]:
    for item in doc.get("bossTodos") or []:
        if item.get("id") == todo_id:
            return item
    raise store.StoreError(f"待办不存在：{todo_id}", 404, "TODO_NOT_FOUND")


def answer_in_doc(
    doc: dict[str, Any], todo_id: str, reply: str, message_id: str | None = None,
    selected: list[str] | None = None,
) -> dict[str, Any]:
    todo = find(doc, todo_id)
    if todo.get("status") != "open":
        raise store.StoreError("这条待办已经处理过了", 409, "TODO_ALREADY_ANSWERED")
    todo["status"] = "answered"
    todo["reply"] = reply
    todo["selectedOptions"] = list(selected or [])
    todo["replyMessageId"] = message_id
    todo["answeredAt"] = store.now_iso()
    todo["answerSource"] = "todo-card"
    return todo
