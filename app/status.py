"""项目事实快照。

给 CTO 直接回答「项目现在怎么样」用：不派活、不读代码，先看这份事实。
同时把它写进工作区的 docs/company/项目状态.md，BOSS 随时能翻。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

STATUS_REL = Path("docs") / "company" / "项目状态.md"

STATUS_LABELS = {
    "draft": "草稿", "queued": "排队", "running": "进行中", "blocked": "卡住",
    "review": "待复核", "qa": "待验收", "merge": "待合并", "conflict": "冲突",
    "done": "已完成", "failed": "失败", "paused": "暂停", "cancelled": "取消",
    "superseded": "已替代",
    "suspended": "已挂起",
}
ACTIVE_STATUSES = ("running", "queued", "review", "qa", "merge", "blocked", "conflict", "failed", "paused")


def _group(doc: dict[str, Any], group_id: str) -> dict[str, Any] | None:
    return next((g for g in doc.get("groups") or [] if g.get("id") == group_id), None)


def _tasks(doc: dict[str, Any], group_id: str) -> list[dict[str, Any]]:
    return [t for t in doc.get("tasks") or [] if t.get("groupId") == group_id]


def _short(text: Any, limit: int = 60) -> str:
    return " ".join(str(text or "").split())[:limit]


DECISION_TAGS = ("ASK", "CLARIFY", "ESCALATE")
RESOLVE_TAGS = ("RESULT", "ANSWER", "ACK", "ASSIGN", "ONBOARD")
STUCK_STATUSES = ("blocked", "paused")
RECENT_WINDOW = 15


def _pending_decisions(
    group: dict[str, Any], tasks: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """还在等 BOSS 表态的事项。

    判定：最近若干条消息里带 ASK/CLARIFY/ESCALATE 的，且之后既没有 BOSS 发言，
    也没有同一个人用 RESULT/ANSWER/ACK/ASSIGN 把话头接走（避免老问题一直挂着）。
    另外把卡住 / 暂停的任务一起列出来。
    """
    messages = (group.get("messages") or [])[-RECENT_WINDOW:]
    pending: list[dict[str, Any]] = []
    for index, message in enumerate(messages):
        if message.get("tag") not in DECISION_TAGS:
            continue
        later = messages[index + 1:]
        if any(item.get("from") == "user" for item in later):
            continue
        if any(
            item.get("from") == message.get("from") and item.get("tag") in RESOLVE_TAGS
            for item in later
        ):
            continue
        pending.append(message)
    stuck = [t for t in tasks if str(t.get("status") or "") in STUCK_STATUSES][-5:]
    return pending[-5:], stuck


def facts(doc: dict[str, Any], group_id: str) -> dict[str, Any]:
    group = _group(doc, group_id)
    if group is None:
        return {}
    tasks = _tasks(doc, group_id)
    counts: dict[str, int] = {}
    for task in tasks:
        status = str(task.get("status") or "unknown")
        counts[status] = counts.get(status, 0) + 1
    active = [t for t in tasks if t.get("status") in ACTIVE_STATUSES]
    messages = group.get("messages") or []
    results = [m for m in messages if m.get("tag") in ("RESULT", "ANSWER")][-3:]
    escalations = [m for m in messages if m.get("tag") == "ESCALATE"][-2:]
    busy = [
        (m.get("role"), m.get("currentTask") or "")
        for m in group.get("members") or []
        if m.get("state") in ("working", "thinking")
    ]
    waiting, stuck = _pending_decisions(group, tasks)
    latest = ""
    for task in tasks:
        latest = max(latest, str(task.get("updatedAt") or ""))
    for message in messages:
        latest = max(latest, str(message.get("ts") or ""))
    return {
        "group": group,
        "tasks": tasks,
        "counts": counts,
        "active": active,
        "results": results,
        "escalations": escalations,
        "busy": busy,
        "waiting": waiting,
        "stuck": stuck,
        "latest": latest,
    }


def digest(doc: dict[str, Any], group_id: str, limit: int = 1400) -> str:
    """给 CTO 提示词用的紧凑事实，控制在 limit 字以内。"""
    data = facts(doc, group_id)
    if not data:
        return "（这个群还没有可用的项目事实）"
    group = data["group"]
    lines = [
        f"项目：{group.get('title')}（{group.get('id')}），工作区：{group.get('workspace') or '未绑定'}",
    ]
    counts = "、".join(
        f"{STATUS_LABELS.get(k, k)} {v}" for k, v in sorted(data["counts"].items())
    )
    lines.append(f"任务：共 {len(data['tasks'])} 个" + (f"（{counts}）" if counts else ""))
    if data["waiting"] or data["stuck"]:
        lines.append(f"待 BOSS 拍板：{len(data['waiting']) + len(data['stuck'])} 项")
        for message in data["waiting"]:
            lines.append(
                f"- [{message.get('seq')}] {message.get('from')}（{message.get('tag')}）："
                f"{_short(message.get('text'), 70)}"
            )
        for task in data["stuck"]:
            lines.append(
                f"- 任务「{_short(task.get('name') or task.get('title'), 26)}」"
                f" [{STATUS_LABELS.get(str(task.get('status')), task.get('status'))}]"
            )
    if data["active"]:
        lines.append("未收尾任务：")
        for task in data["active"][-8:]:
            status = STATUS_LABELS.get(str(task.get("status")), task.get("status"))
            owner = task.get("owner") or "未认领"
            lines.append(f"- {_short(task.get('name') or task.get('title'), 30)} [{status}] @{owner}")
    if data["busy"]:
        lines.append("当前在跑：" + "；".join(f"{role}（{_short(task, 40)}）" for role, task in data["busy"]))
    if data["results"]:
        lines.append("最近交付：")
        for message in data["results"]:
            lines.append(
                f"- [{message.get('seq')}] {message.get('from')}：{_short(message.get('text'), 70)}"
            )
    if data["escalations"]:
        lines.append("最近升级/卡点：")
        for message in data["escalations"]:
            lines.append(
                f"- [{message.get('seq')}] {message.get('from')}：{_short(message.get('text'), 70)}"
            )
    text = "\n".join(lines)
    return text[:limit]


def markdown(doc: dict[str, Any], group_id: str) -> str:
    data = facts(doc, group_id)
    if not data:
        return ""
    group = data["group"]
    lines = [
        f"# {group.get('title')} · 项目现状",
        "",
        "> 这份文档由虚拟公司编排器根据看板事实自动生成，每次有人干活/有任务变动就刷新；",
        "> CTO 回答 BOSS「项目怎么样了」时直接引用这里，不需要再派人去查。",
        "",
        f"- 群：`{group.get('id')}`",
        f"- 工作区：`{group.get('workspace') or '未绑定'}`",
        f"- 事实截至：{data['latest'] or '暂无记录'}",
        "",
        "## 待 BOSS 拍板",
        "",
    ]
    if not data["waiting"] and not data["stuck"]:
        lines.append("（没有待你拍板的事项）")
    for message in data["waiting"]:
        lines.append(
            f"- [{message.get('seq')}] {message.get('from')}（{message.get('tag')}）："
            f"{_short(message.get('text'), 140)}"
        )
    for task in data["stuck"]:
        lines.append(
            f"- 任务「{_short(task.get('name') or task.get('title'), 60)}」"
            f"：{STATUS_LABELS.get(str(task.get('status')), task.get('status'))}，等 BOSS 决定"
        )
    lines += ["", "## 任务", ""]
    if not data["tasks"]:
        lines.append("（还没有任务）")
    else:
        lines.append("| 任务 | 负责人 | 状态 | 认领文件 |")
        lines.append("| --- | --- | --- | --- |")
        for task in data["tasks"][-30:]:
            files = "、".join((task.get("files") or [])[:3])
            name = str(task.get("name") or task.get("title") or "").replace("|", "／")
            lines.append(
                f"| {_short(name, 60)} | "
                f"{task.get('owner') or '—'} | {STATUS_LABELS.get(str(task.get('status')), task.get('status'))} | {files or '—'} |"
            )
    if data["busy"]:
        lines += ["", "## 正在执行", ""]
        for role, task in data["busy"]:
            lines.append(f"- {role}：{task}")
    if data["results"]:
        lines += ["", "## 最近交付", ""]
        for message in data["results"]:
            lines.append(f"- [{message.get('seq')}] {message.get('from')}：{_short(message.get('text'), 160)}")
    if data["escalations"]:
        lines += ["", "## 最近升级 / 卡点", ""]
        for message in data["escalations"]:
            lines.append(f"- [{message.get('seq')}] {message.get('from')}：{_short(message.get('text'), 160)}")
    return "\n".join(lines) + "\n"


def refresh(workspace: str | None, doc: dict[str, Any], group_id: str) -> str | None:
    """把事实写进 <workspace>/docs/company/项目状态.md；内容没变就不动文件。"""
    if not workspace:
        return None
    try:
        base = Path(workspace)
        if not base.is_dir():
            return None
        # 只在已有 docs/company 的项目里落盘，避免把源码仓库弄脏（新项目由 PM/CTO 建目录后再写）
        if not (base / "docs" / "company").is_dir():
            return None
        content = markdown(doc, group_id)
        if not content:
            return None
        path = base / STATUS_REL
        if path.is_file() and path.read_text(encoding="utf-8", errors="ignore") == content:
            return str(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return str(path)
    except Exception:  # noqa: BLE001 - 状态文档写不出来不能影响角色干活
        return None
