"""评审档案、版本副本、技能/规则/经验库、测试报告通过率门禁。

规则：
- 需要评审的文档，每个版本都在项目工作区 `docs/archive/<中文类型>/` 留一份带版次和
  时间戳的文件（如 `需求规格说明书_v002_20261216-112530.md`）；
- 已提交/已归档版本不能被修改；要修改必须先从当前版本复制出新版本，在副本上改；
- 每轮评审最多 3 轮；3 轮后仍未全票通过，进入一次性裁决（CTO 技术 / BOSS 范围）；
- 测试报告不走评审，通过率 100% 才能通过并归档；
- 评审中被采纳的修改意见、QA 验收失败，会自动沉淀为角色卡技能（Lesson/Skill），
  不写进角色卡大段正文；技能按当前任务检索后少量注入提示词。
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime
from pathlib import Path
from typing import Any

import org
import role_growth
import store

MAX_ROUNDS = 3
TEST_PASS_RATE = 100.0

DOCUMENT_TYPES: dict[str, dict[str, Any]] = {
    "charter": {
        "label": "立项文档",
        "reviewerSeats": ("cto", "rd_manager"),
        "decider": "boss",
        "needsReview": True,
    },
    "requirements": {
        "label": "需求规格说明书",
        "reviewerSeats": ("cto", "rd_manager"),
        "decider": "boss",
        "needsReview": True,
    },
    "design": {
        "label": "方案设计文档",
        "reviewerSeats": ("cto", "pm"),
        "decider": "cto",
        "needsReview": True,
    },
    "test_cases": {
        "label": "测试用例",
        "reviewerSeats": ("pm", "rd_manager", "quality_manager"),
        "decider": "cto",
        "needsReview": True,
    },
    "closeout": {
        "label": "结项材料",
        "reviewerSeats": ("cto", "rd_manager"),
        "decider": "boss",
        "needsReview": True,
    },
    "test_report": {
        "label": "测试报告",
        "reviewerSeats": (),
        "decider": "cto",
        "needsReview": False,
        "autoPassRate": TEST_PASS_RATE,
    },
    "other": {
        "label": "其他评审文档",
        "reviewerSeats": ("cto", "pm", "rd_manager"),
        "decider": "cto",
        "needsReview": True,
    },
}

DECISIONS = ("approved", "approved_with_conditions", "scope_reduced", "rejected", "terminated")
STAGE_ORDER = ("initiation", "requirements", "design", "development", "testing", "closeout", "closed")
DEVELOPMENT_REQUIRED_DOCS = ("charter", "requirements", "design")
MEETING_BUSY_STATES = ("working", "thinking", "queued", "blocked", "in_meeting")


def document_types() -> list[dict[str, Any]]:
    return [
        {
            "id": key,
            "label": spec["label"],
            "reviewerSeats": list(spec.get("reviewerSeats") or ()),
            "decider": spec.get("decider") or "cto",
            "needsReview": bool(spec.get("needsReview", True)),
        }
        for key, spec in DOCUMENT_TYPES.items()
    ]


# ── 基础读取 ─────────────────────────────────────────────────────────────


def _docs(doc: dict[str, Any]) -> list[dict[str, Any]]:
    return doc.setdefault("documents", [])


def _find(doc: dict[str, Any], doc_id: str) -> dict[str, Any]:
    found = next((item for item in _docs(doc) if item.get("id") == doc_id), None)
    if found is None:
        raise store.StoreError(f"评审文档不存在：{doc_id}", 404, "DOCUMENT_NOT_FOUND")
    return found


def _current_version(doc_obj: dict[str, Any]) -> dict[str, Any]:
    version = next(
        (item for item in doc_obj.get("versions") or [] if item.get("id") == doc_obj.get("currentVersionId")),
        None,
    )
    if version is None:
        raise store.StoreError("文档没有当前版本", 409, "DOCUMENT_NO_VERSION")
    return version


def _now_slug() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _slug(title: str) -> str:
    text = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", str(title or ""), flags=re.UNICODE).strip("_")
    return (text or "document")[:28]


def _seat_list(doc_obj: dict[str, Any], raw: Any) -> list[str]:
    if raw is None:
        raw = DOCUMENT_TYPES.get(doc_obj.get("type") or "", {}).get("reviewerSeats") or ()
    if not isinstance(raw, (list, tuple)):
        raise store.StoreError("reviewers 必须是岗位数组", 400, "REVIEWERS_INVALID")
    seats: list[str] = []
    for seat in raw:
        text = str(seat or "").strip()
        if text and text not in seats:
            if text not in org.POSITIONS:
                raise store.StoreError(f"未知评审岗位：{text}", 400, "REVIEWER_POSITION_INVALID")
            seats.append(text)
    return seats


# ── 阶段门禁与评审会 ────────────────────────────────────────────────────


def _group_members(doc: dict[str, Any], group_id: str) -> dict[str, dict[str, Any]]:
    group = store.find_group(doc, group_id)
    return {str(member.get("role")): member for member in group.get("members") or []}


def _approved_types(doc: dict[str, Any], group_id: str) -> set[str]:
    return {
        str(item.get("type"))
        for item in (doc.get("documents") or [])
        if item.get("groupId") == group_id and item.get("status") == "approved"
    }


def development_gate(doc: dict[str, Any], group_id: str) -> dict[str, Any]:
    """项目启用工作流后，开发门禁 = 立项/需求/方案三份评审文档已通过并归档。"""
    group = store.find_group(doc, group_id)
    stage = str(group.get("stage") or "").strip()
    if not stage:
        return {"enabled": False, "ready": True, "stage": None, "missing": [], "reason": ""}
    approved = _approved_types(doc, group_id)
    missing = [item for item in DEVELOPMENT_REQUIRED_DOCS if item not in approved]
    reason = ""
    if missing:
        labels = [DOCUMENT_TYPES.get(item, {}).get("label", item) for item in missing]
        reason = (
            f"当前项目阶段「{stage}」未通过开发门禁：仍缺少已评审并归档的"
            f" {'、'.join(labels)}；禁止创建/启动实现任务。"
        )
    return {
        "enabled": True,
        "ready": not missing,
        "stage": stage,
        "missing": missing,
        "reason": reason,
    }


def require_development_gate(doc: dict[str, Any], group_id: str) -> None:
    gate = development_gate(doc, group_id)
    if gate.get("enabled") and not gate.get("ready"):
        raise store.StoreError(gate["reason"], 409, "STAGE_GATE_BLOCKED")


def _advance_group_stage(doc: dict[str, Any], doc_obj: dict[str, Any]) -> None:
    group = store.find_group(doc, doc_obj["groupId"])
    stage = str(group.get("stage") or "").strip()
    if not stage:
        return
    approved = _approved_types(doc, doc_obj["groupId"])
    transitions = {
        "initiation": ("charter", "requirements"),
        "requirements": ("requirements", "design"),
        "design": ("design", "development"),
        "testing": ("test_report", "closeout"),
        "closeout": ("closeout", "closed"),
    }
    changed = True
    while changed and stage in transitions:
        doc_type, next_stage = transitions[stage]
        if doc_type not in approved:
            break
        stage = next_stage
        changed = True
    group["stage"] = stage


def _seat_occupants(doc: dict[str, Any], group_id: str, seats: list[str]) -> list[dict[str, str | None]]:
    employees = org.org_view(doc).get("employees") or []
    occupants: list[dict[str, str | None]] = []
    for seat in seats:
        role_id = next(
            (
                str(row.get("roleId"))
                for row in employees
                if row.get("positionId") == seat and row.get("status") == "active"
            ),
            None,
        )
        occupants.append({"seat": seat, "roleId": role_id})
    return occupants


def _notify(doc: dict[str, Any], group_id: str, text: str, target: str | None = None) -> None:
    try:
        group = store.find_group(doc, group_id)
    except store.StoreError:
        return
    seq = store.last_seq(group) + 1
    now = store.now_iso()
    message = {
        "id": f"m-{seq}",
        "seq": seq,
        "from": "cto",
        "to": target,
        "text": text[:4000],
        "tag": "MEETING",
        "ts": now,
        "via": None,
        "task": None,
        "system": True,
    }
    group["messages"].append(message)
    group["updatedAt"] = now


def _busy_participants(doc: dict[str, Any], group_id: str,
                       participants: list[dict[str, str | None]]) -> list[str]:
    members = _group_members(doc, group_id)
    busy: list[str] = []
    for participant in participants:
        role_id = participant.get("roleId")
        if not role_id:
            continue
        member = members.get(role_id)
        if member is None or str(member.get("state") or "idle") in MEETING_BUSY_STATES:
            busy.append(role_id)
    return busy


def _start_meeting(doc: dict[str, Any], doc_obj: dict[str, Any], session: dict[str, Any]) -> bool:
    meeting = session.setdefault("meeting", {})
    participants = meeting.get("participants") or []
    if any(not item.get("roleId") for item in participants):
        return False
    group_id = doc_obj["groupId"]
    busy = _busy_participants(doc, group_id, participants)
    if busy:
        return False
    members = _group_members(doc, group_id)
    previous: dict[str, Any] = {}
    for participant in participants:
        role_id = str(participant["roleId"])
        member = members[role_id]
        previous[role_id] = {
            "state": member.get("state") or "idle",
            "currentTask": member.get("currentTask"),
            "note": member.get("note"),
            "step": member.get("step"),
            "maxSteps": member.get("maxSteps"),
        }
        member["state"] = "in_meeting"
        member["currentTask"] = f"评审会：{doc_obj.get('title')} 第{session.get('round')}轮"
        member["note"] = None
        member["lastActiveAt"] = store.now_iso()
    now = store.now_iso()
    session["status"] = "open"
    meeting["status"] = "in_session"
    meeting["startedAt"] = now
    meeting["previous"] = previous
    names = "、".join(f"@{item['roleId']}" for item in participants)
    _notify(
        doc, group_id,
        f"评审会开始：{doc_obj.get('title')}（{DOCUMENT_TYPES.get(str(doc_obj.get('type') or ''), {}).get('label', doc_obj.get('type'))}）"
        f"第 {session.get('round')}/{MAX_ROUNDS} 轮；必选评委全部到齐：{names}。"
        "会议期间评委状态为“会议中”，会后恢复原工作。",
    )
    return True


def _finish_meeting(doc: dict[str, Any], doc_obj: dict[str, Any], session: dict[str, Any],
                    outcome: str) -> None:
    meeting = session.get("meeting") or {}
    if not meeting:
        return
    group_id = doc_obj["groupId"]
    members = _group_members(doc, group_id)
    for role_id, previous in (meeting.get("previous") or {}).items():
        member = members.get(str(role_id))
        if member is None:
            continue
        member["state"] = previous.get("state") or "idle"
        member["currentTask"] = previous.get("currentTask")
        member["note"] = previous.get("note")
        if "step" in previous:
            member["step"] = previous.get("step")
        if "maxSteps" in previous:
            member["maxSteps"] = previous.get("maxSteps")
        member["lastActiveAt"] = store.now_iso()
    meeting["status"] = "ended"
    meeting["endedAt"] = store.now_iso()
    meeting["outcome"] = outcome
    _notify(
        doc, group_id,
        f"评审会结束：{doc_obj.get('title')} 第 {session.get('round')} 轮，结论 {outcome}；"
        "评委已回到原工作。",
    )


def activate_ready_meetings_in_doc(doc: dict[str, Any]) -> list[str]:
    started: list[str] = []
    for doc_obj in doc.get("documents") or []:
        for session in doc_obj.get("sessions") or []:
            if session.get("status") != "waiting":
                continue
            meeting = session.get("meeting") or {}
            seats = list(session.get("requiredSeats") or [])
            participants = _seat_occupants(doc, doc_obj["groupId"], seats)
            if any(not item.get("roleId") for item in participants):
                continue
            meeting["participants"] = participants
            if _start_meeting(doc, doc_obj, session):
                started.append(str(session.get("id")))
    return started


def activate_ready_meetings(path: str | Path) -> list[str]:
    return store.mutate(path, lambda doc: activate_ready_meetings_in_doc(doc))


def _write_version_file(
    doc: dict[str, Any], doc_obj: dict[str, Any], version_no: int, content: str,
    suffix: str = ".md",
) -> dict[str, Any]:
    group = store.find_group(doc, doc_obj["groupId"])
    workspace = str(group.get("workspace") or "")
    if not workspace:
        raise store.StoreError("项目没有工作区，无法归档评审文件", 409, "WORKSPACE_MISSING")
    type_label = DOCUMENT_TYPES.get(str(doc_obj.get("type") or ""), {}).get("label") or "其他评审文档"
    root = Path(workspace) / "docs" / "archive" / type_label
    root.mkdir(parents=True, exist_ok=True)
    base = f"{_slug(doc_obj.get('title') or '')}_v{version_no:03d}_{_now_slug()}"
    path = root / f"{base}{suffix}"
    index = 2
    while path.exists():
        path = root / f"{base}-{index}{suffix}"
        index += 1
    data = str(content or "")
    path.write_text(data, encoding="utf-8")
    try:
        relative = str(path.resolve().relative_to(Path(workspace).resolve())).replace("\\", "/")
    except ValueError:
        relative = str(path)
    return {
        "file": relative,
        "absPath": str(path),
        "sha256": hashlib.sha256(data.encode("utf-8")).hexdigest(),
        "size": len(data.encode("utf-8")),
    }


def _new_version(
    doc: dict[str, Any], doc_obj: dict[str, Any], content: str,
    by: str | None = None, source_version: dict[str, Any] | None = None,
    pass_rate: float | None = None,
) -> dict[str, Any]:
    versions = doc_obj.setdefault("versions", [])
    number = max([int(item.get("version") or 0) for item in versions] + [0]) + 1
    file_info = _write_version_file(doc, doc_obj, number, content)
    version = {
        "id": f"{doc_obj['id']}-v{number}",
        "version": number,
        "file": file_info["file"],
        "absPath": file_info["absPath"],
        "sha256": file_info["sha256"],
        "size": file_info["size"],
        "status": "draft",
        "content": str(content or ""),
        "sourceVersionId": (source_version or {}).get("id"),
        "createdAt": store.now_iso(),
        "createdBy": by or doc_obj.get("author") or "system",
        "passRate": pass_rate,
    }
    versions.append(version)
    doc_obj["currentVersionId"] = version["id"]
    doc_obj["updatedAt"] = store.now_iso()
    return version


# ── 文档生命周期 ─────────────────────────────────────────────────────────


def create_document(doc: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    group_id = str(payload.get("groupId") or "").strip()
    if not group_id:
        raise store.StoreError("缺少 groupId", 400, "FIELD_REQUIRED")
    store.find_group(doc, group_id)
    doc_type = str(payload.get("type") or "").strip()
    if doc_type not in DOCUMENT_TYPES:
        raise store.StoreError(f"未知文档类型：{doc_type}", 400, "DOCUMENT_TYPE_INVALID")
    title = str(payload.get("title") or "").strip()
    if not title:
        raise store.StoreError("缺少文档标题", 400, "FIELD_REQUIRED")
    author = str(payload.get("author") or "pm").strip()
    if not store.is_role(doc, author):
        raise store.StoreError(f"作者不存在：{author}", 404, "AUTHOR_NOT_FOUND")
    content = payload.get("content")
    if not isinstance(content, str):
        raise store.StoreError("content 必须是字符串", 400, "CONTENT_INVALID")
    spec = DOCUMENT_TYPES[doc_type]
    doc_id = f"d-{len(_docs(doc)) + 1}"
    while any(item.get("id") == doc_id for item in _docs(doc)):
        doc_id = f"d-{int(doc_id.split('-')[-1]) + 1}"
    seats = _seat_list({"type": doc_type}, payload.get("reviewers"))
    if not spec.get("needsReview"):
        seats = []
    elif not seats:
        raise store.StoreError("需要评审的文档必须至少有一个评审岗位", 400, "REVIEWERS_REQUIRED")
    doc_obj = {
        "id": doc_id,
        "groupId": group_id,
        "type": doc_type,
        "title": title,
        "author": author,
        "status": "draft",
        "cycle": 1,
        "reviewerSeats": seats,
        "decider": spec.get("decider") or "cto",
        "versions": [],
        "sessions": [],
        "arbitrations": [],
        "createdAt": store.now_iso(),
        "updatedAt": store.now_iso(),
    }
    pass_rate = None
    if doc_type == "test_report" and payload.get("passRate") is not None:
        pass_rate = _parse_pass_rate(payload.get("passRate"))
    _docs(doc).append(doc_obj)
    _new_version(doc, doc_obj, content, by=author, pass_rate=pass_rate)
    return document_view(doc_obj, doc)


def _parse_pass_rate(raw: Any) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise store.StoreError("通过率必须是 0-100 的数字", 400, "PASS_RATE_INVALID") from exc
    if value < 0 or value > 100:
        raise store.StoreError("通过率必须在 0-100 之间", 400, "PASS_RATE_INVALID")
    return round(value, 2)


def copy_document(doc: dict[str, Any], doc_id: str, by: str | None = None) -> dict[str, Any]:
    doc_obj = _find(doc, doc_id)
    current = _current_version(doc_obj)
    status = str(doc_obj.get("status") or "")
    if status == "conditions_pending":
        target_status = "conditions_pending"
    elif status in ("approved", "interim"):
        doc_obj["cycle"] = int(doc_obj.get("cycle") or 1) + 1
        target_status = "draft"
    elif status == "changes_requested":
        target_status = "draft"
    elif status == "draft":
        raise store.StoreError("当前已有未提交的副本，请直接修改或提交", 409, "DOCUMENT_DRAFT_EXISTS")
    elif status == "escalated":
        raise store.StoreError("文档等待裁决，裁决完成前不能创建修改副本", 409, "DOCUMENT_ESCALATED")
    else:
        raise store.StoreError(f"当前状态 {status} 不能创建修改副本", 409, "DOCUMENT_STATE_INVALID")
    version = _new_version(
        doc, doc_obj, current.get("content") or "", by=by,
        source_version=current, pass_rate=current.get("passRate"),
    )
    doc_obj["status"] = target_status
    doc_obj["updatedAt"] = store.now_iso()
    result = document_view(doc_obj, doc)
    result["createdVersion"] = version["id"]
    return result


def update_version(doc: dict[str, Any], doc_id: str, version_id: str | None,
                   content: str | None = None, pass_rate: Any = None) -> dict[str, Any]:
    doc_obj = _find(doc, doc_id)
    current = _current_version(doc_obj)
    if version_id and version_id != current.get("id"):
        raise store.StoreError("只能修改当前副本；已提交版本不能修改", 409, "VERSION_IMMUTABLE")
    if current.get("status") != "draft":
        raise store.StoreError("只有草稿副本可以修改；已提交版本只能复制新版本", 409, "VERSION_IMMUTABLE")
    if content is not None:
        if not isinstance(content, str):
            raise store.StoreError("content 必须是字符串", 400, "CONTENT_INVALID")
        # 只改“当前副本”自己的文件；此前版本的文件保持原样，绝不回写旧版。
        path = Path(str(current.get("absPath") or ""))
        if not str(current.get("absPath") or "") or not path.parent.exists():
            file_info = _write_version_file(doc, doc_obj, int(current.get("version") or 0), content)
            current["file"] = file_info["file"]
            current["absPath"] = file_info["absPath"]
        else:
            path.write_text(content, encoding="utf-8")
            file_info = {
                "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                "size": len(content.encode("utf-8")),
            }
        current.update({
            "content": content,
            "sha256": file_info["sha256"],
            "size": file_info["size"],
        })
    if pass_rate is not None:
        current["passRate"] = _parse_pass_rate(pass_rate)
    current["updatedAt"] = store.now_iso()
    doc_obj["updatedAt"] = store.now_iso()
    return document_view(doc_obj, doc)


def _resolve_seat(doc: dict[str, Any], seats: list[str], actor: str) -> str | None:
    if not actor:
        return None
    try:
        view = org.org_view(doc)
    except Exception:
        return None
    for row in view.get("employees") or []:
        if row.get("roleId") == actor and row.get("positionId") in seats:
            return str(row["positionId"])
    return None


def _normalize_comments(comments: Any, blocking: bool = True) -> list[dict[str, Any]]:
    if comments is None:
        return []
    if isinstance(comments, str):
        comments = [comments]
    if not isinstance(comments, list):
        raise store.StoreError("comments 必须是字符串数组", 400, "COMMENTS_INVALID")
    result: list[dict[str, Any]] = []
    for item in comments[:10]:
        if isinstance(item, dict):
            text = str(item.get("text") or "").strip()
            flag = item.get("blocking")
            flag = True if flag is None else bool(flag)
        else:
            text = str(item or "").strip()
            flag = bool(blocking)
        if text:
            result.append({"text": text[:500], "blocking": flag})
    return result


def _verdict(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    if text in ("approve", "approved", "通过", "同意"):
        return "approve"
    if text in ("changes", "change", "needs_changes", "修改", "需修改", "退回修改"):
        return "changes"
    if text in ("reject", "否决", "反对", "驳回"):
        return "reject"
    raise store.StoreError("verdict 只能是 approve / changes / reject", 400, "VERDICT_INVALID")


def submit_document(doc: dict[str, Any], doc_id: str, by: str | None = None) -> dict[str, Any]:
    doc_obj = _find(doc, doc_id)
    current = _current_version(doc_obj)
    if current.get("status") != "draft":
        raise store.StoreError("只有草稿副本可以提交", 409, "VERSION_IMMUTABLE")
    doc_type = doc_obj.get("type")
    if doc_type == "test_report":
        rate = current.get("passRate")
        if rate is None:
            raise store.StoreError("测试报告提交前必须填写通过率", 400, "PASS_RATE_REQUIRED")
        if float(rate) == TEST_PASS_RATE:
            _approve_version(doc, doc_obj, current, by=by or "system")
            doc_obj["status"] = "approved"
            result = document_view(doc_obj, doc)
            result["outcome"] = "approved"
            return result
        current["status"] = "interim"
        doc_obj["status"] = "interim"
        doc_obj["updatedAt"] = store.now_iso()
        result = document_view(doc_obj, doc)
        result["outcome"] = "interim"
        return result

    if doc_obj.get("status") in ("escalated", "rejected", "terminated", "conditions_pending"):
        raise store.StoreError(f"文档处于 {doc_obj.get('status')}，不能进入普通评审", 409, "DOCUMENT_STATE_INVALID")
    sessions = doc_obj.setdefault("sessions", [])
    cycle = int(doc_obj.get("cycle") or 1)
    used = len([item for item in sessions if int(item.get("cycle") or 1) == cycle])
    if used >= MAX_ROUNDS:
        raise store.StoreError("评审已满 3 轮，不能再提交第 4 轮；请走裁决", 409, "REVIEW_ROUNDS_EXHAUSTED")
    round_no = used + 1
    seats = list(doc_obj.get("reviewerSeats") or [])
    participants = _seat_occupants(doc, doc_obj["groupId"], seats)
    session = {
        "id": f"{doc_obj['id']}-r{cycle}-{round_no}",
        "round": round_no,
        "cycle": cycle,
        "versionId": current["id"],
        "requiredSeats": seats,
        "votes": [],
        "status": "waiting",
        "meeting": {
            "status": "waiting",
            "participants": participants,
            "missingSeats": [item["seat"] for item in participants if not item.get("roleId")],
            "waitingFor": [],
            "startedAt": None,
            "endedAt": None,
        },
        "startedAt": store.now_iso(),
        "finishedAt": None,
    }
    sessions.append(session)
    current["status"] = "in_review"
    doc_obj["status"] = "in_review"
    doc_obj["updatedAt"] = store.now_iso()
    title = f"{doc_obj.get('title')}（v{current.get('version')}）"
    if session["meeting"]["missingSeats"]:
        _notify(
            doc, doc_obj["groupId"],
            f"评审会等待：{title} 缺少必选评委岗位 "
            + "、".join(session["meeting"]["missingSeats"])
            + "；岗位补齐前不能开会/投票。",
        )
    else:
        busy = _busy_participants(doc, doc_obj["groupId"], participants)
        if busy:
            session["meeting"]["waitingFor"] = busy
            members = _group_members(doc, doc_obj["groupId"])
            for role_id in busy:
                member = members.get(role_id)
                if member is not None:
                    member["meetingPending"] = session["id"]
                _notify(
                    doc, doc_obj["groupId"],
                    f"评审会邀请：{title} 第 {round_no}/{MAX_ROUNDS} 轮。"
                    f"@{role_id} 当前在忙，请完成当前工作后参加评审会；"
                    "全体必选评委到齐才开始，评审时状态显示“会议中”，结束后回到原工作。",
                    target=role_id,
                )
        else:
            _start_meeting(doc, doc_obj, session)
    result = document_view(doc_obj, doc)
    result["session"] = session
    return result


def cast_vote(
    doc: dict[str, Any], doc_id: str, reviewer: str, verdict: Any,
    comments: Any = None, blocking: bool | None = None,
) -> dict[str, Any]:
    doc_obj = _find(doc, doc_id)
    session = next(
        (item for item in reversed(doc_obj.get("sessions") or []) if item.get("status") == "open"),
        None,
    )
    if session is None:
        waiting = next(
            (item for item in reversed(doc_obj.get("sessions") or []) if item.get("status") == "waiting"),
            None,
        )
        if waiting is not None:
            raise store.StoreError(
                "评审会尚未开始（必选评委未到齐），当前不能投票",
                409, "MEETING_NOT_STARTED",
            )
        raise store.StoreError("没有进行中的评审轮次", 409, "REVIEW_NOT_OPEN")
    if session.get("status") != "open":
        raise store.StoreError(
            "评审会尚未开始（评委未到齐）或已结束，当前不能投票",
            409, "MEETING_NOT_STARTED",
        )
    seats = list(session.get("requiredSeats") or [])
    seat = _resolve_seat(doc, seats, str(reviewer or "").strip())
    if seat is None:
        raise store.StoreError("该角色不是本轮评审岗位的在岗人员", 403, "REVIEWER_NOT_ALLOWED")
    if any(item.get("seat") == seat for item in session.get("votes") or []):
        raise store.StoreError("该评委本轮已经投过票", 409, "REVIEW_ALREADY_VOTED")
    current = _current_version(doc_obj)
    vote = {
        "seat": seat,
        "reviewer": str(reviewer),
        "verdict": _verdict(verdict),
        "comments": _normalize_comments(
            comments, blocking=True if blocking is None else bool(blocking)
        ),
        "at": store.now_iso(),
    }
    session.setdefault("votes", []).append(vote)
    if len(session["votes"]) >= len(seats):
        _finalize_session(doc, doc_obj, session, current)
    result = document_view(doc_obj, doc)
    result["vote"] = vote
    return result


def _finalize_session(
    doc: dict[str, Any], doc_obj: dict[str, Any], session: dict[str, Any], version: dict[str, Any]
) -> None:
    votes = session.get("votes") or []
    all_approve = all(item.get("verdict") == "approve" for item in votes)
    session["finishedAt"] = store.now_iso()
    if all_approve:
        session["status"] = "approved"
        _approve_version(doc, doc_obj, version, by="review")
        doc_obj["status"] = "approved"
        _capture_document_learning(doc, doc_obj)
        _finish_meeting(doc, doc_obj, session, "approved")
        return
    if int(session.get("round") or 1) < MAX_ROUNDS:
        session["status"] = "changes_requested"
        version["status"] = "changes_requested"
        doc_obj["status"] = "changes_requested"
        doc_obj["updatedAt"] = store.now_iso()
        _finish_meeting(doc, doc_obj, session, "changes_requested")
        return
    session["status"] = "escalated"
    version["status"] = "escalated"
    doc_obj["status"] = "escalated"
    arbitration = {
        "id": f"{doc_obj['id']}-a{len(doc_obj.get('arbitrations') or []) + 1}",
        "status": "open",
        "decider": doc_obj.get("decider") or "cto",
        "sessionId": session["id"],
        "versionId": version["id"],
        "unresolved": [
            {
                "seat": item.get("seat"),
                "reviewer": item.get("reviewer"),
                "verdict": item.get("verdict"),
                "comments": item.get("comments") or [],
            }
            for item in votes if item.get("verdict") != "approve"
        ],
        "createdAt": store.now_iso(),
        "decidedAt": None,
    }
    doc_obj.setdefault("arbitrations", []).append(arbitration)
    doc_obj["activeArbitrationId"] = arbitration["id"]
    doc_obj["updatedAt"] = store.now_iso()
    _finish_meeting(doc, doc_obj, session, "escalated")


def _approve_version(
    doc: dict[str, Any], doc_obj: dict[str, Any], version: dict[str, Any], by: str = "review"
) -> None:
    version["status"] = "approved"
    version["archivedAt"] = store.now_iso()
    version["archivedBy"] = by
    doc_obj["status"] = "approved"
    doc_obj["approvedAt"] = store.now_iso()
    doc_obj["updatedAt"] = store.now_iso()
    try:
        _advance_group_stage(doc, doc_obj)
    except Exception:
        pass


def _open_arbitration(doc_obj: dict[str, Any]) -> dict[str, Any]:
    found = next(
        (item for item in doc_obj.get("arbitrations") or [] if item.get("status") == "open"),
        None,
    )
    if found is None:
        raise store.StoreError("没有待裁决的分歧", 409, "ARBITRATION_NOT_FOUND")
    return found


def arbitrate(
    doc: dict[str, Any], doc_id: str, decider: str, decision: str,
    note: str = "", conditions: Any = None, content: str | None = None,
) -> dict[str, Any]:
    doc_obj = _find(doc, doc_id)
    if doc_obj.get("status") != "escalated":
        raise store.StoreError("只有三轮评审仍未达成一致的文档才能裁决", 409, "ARBITRATION_NOT_READY")
    arbitration = _open_arbitration(doc_obj)
    decider = str(decider or "").strip()
    expected = str(doc_obj.get("decider") or "cto")
    allowed = {expected}
    if expected == "cto":
        allowed.add("boss")
    if decider not in allowed:
        raise store.StoreError(f"该文档的裁决岗位应为 {expected}", 403, "ARBITRATION_DECIDER_INVALID")
    decision = str(decision or "").strip()
    if decision not in DECISIONS:
        raise store.StoreError(
            "裁决结果只能是 approved / approved_with_conditions / scope_reduced / rejected / terminated",
            400, "ARBITRATION_DECISION_INVALID",
        )
    if decision == "approved_with_conditions":
        conditions = _normalize_comments(conditions)
        if not conditions:
            raise store.StoreError("附条件通过必须给出条件", 400, "CONDITIONS_REQUIRED")
    else:
        conditions = _normalize_comments(conditions) if conditions else []
    current = _current_version(doc_obj)
    now = store.now_iso()
    arbitration.update({
        "status": "decided",
        "decider": decider,
        "decision": decision,
        "note": (note or "")[:1000],
        "conditions": conditions,
        "decidedAt": now,
    })
    if decision == "approved":
        _approve_version(doc, doc_obj, current, by=decider)
    elif decision == "approved_with_conditions":
        current["status"] = "conditions_pending"
        doc_obj["status"] = "conditions_pending"
    elif decision == "scope_reduced":
        if not isinstance(content, str) or not content.strip():
            raise store.StoreError("缩范围通过必须提交删减争议内容后的副本内容", 400, "SCOPE_CONTENT_REQUIRED")
        reduced = _new_version(doc, doc_obj, content, by=doc_obj.get("author"), source_version=current)
        reduced["status"] = "approved"
        reduced["archivedAt"] = now
        reduced["archivedBy"] = decider
        doc_obj["currentVersionId"] = reduced["id"]
        doc_obj["status"] = "approved"
        doc_obj["approvedAt"] = now
        arbitration["reducedVersionId"] = reduced["id"]
        try:
            _advance_group_stage(doc, doc_obj)
        except Exception:
            pass
    elif decision == "rejected":
        current["status"] = "rejected"
        doc_obj["status"] = "rejected"
    elif decision == "terminated":
        current["status"] = "terminated"
        doc_obj["status"] = "terminated"
    doc_obj["updatedAt"] = now
    return document_view(doc_obj, doc)


def condition_check(
    doc: dict[str, Any], doc_id: str, by: str, passed: bool, note: str = ""
) -> dict[str, Any]:
    doc_obj = _find(doc, doc_id)
    if doc_obj.get("status") != "conditions_pending":
        raise store.StoreError("当前没有待核对的条件通过", 409, "CONDITION_CHECK_NOT_READY")
    arbitration = next(
        (item for item in reversed(doc_obj.get("arbitrations") or []) if item.get("decision") == "approved_with_conditions"),
        None,
    )
    if arbitration is None:
        raise store.StoreError("找不到附条件通过的裁决记录", 409, "ARBITRATION_NOT_FOUND")
    expected = str(arbitration.get("decider") or "cto")
    actor = str(by or "").strip()
    if actor != expected:
        raise store.StoreError(f"条件核对应由 {expected} 完成", 403, "CONDITION_CHECKER_INVALID")
    current = _current_version(doc_obj)
    if current.get("id") == arbitration.get("versionId"):
        raise store.StoreError("请先创建新副本并修改条件，再进行条件核对", 409, "CONDITION_COPY_REQUIRED")
    arbitration["conditionCheck"] = {
        "passed": bool(passed),
        "by": actor,
        "note": (note or "")[:500],
        "at": store.now_iso(),
    }
    if passed:
        _approve_version(doc, doc_obj, current, by=actor)
    else:
        current["status"] = "rejected"
        doc_obj["status"] = "rejected"
        doc_obj["updatedAt"] = store.now_iso()
    return document_view(doc_obj, doc)


# ── 经验、技能、规则 ─────────────────────────────────────────────────────


def _skills(doc: dict[str, Any]) -> list[dict[str, Any]]:
    return doc.setdefault("skills", [])


def _rules(doc: dict[str, Any]) -> list[dict[str, Any]]:
    return doc.setdefault("rules", [])


def _lessons(doc: dict[str, Any]) -> list[dict[str, Any]]:
    return doc.setdefault("lessons", [])


def _upsert_skill(
    doc: dict[str, Any], role_id: str, title: str, body: str, tags: list[str],
    evidence: list[str] | None = None, source: str = "learning",
) -> dict[str, Any]:
    skills = _skills(doc)
    existing = next(
        (item for item in skills if item.get("roleId") == role_id and item.get("title") == title),
        None,
    )
    if existing:
        old_lines = [line for line in str(existing.get("body") or "").splitlines() if line.strip()]
        new_lines = [line for line in str(body or "").splitlines() if line.strip()]
        merged: list[str] = []
        for line in old_lines + new_lines:
            key = line.lstrip("-• ").strip()
            if key and all(key not in item for item in merged):
                merged.append(line if line.startswith("-") else f"- {line}")
        existing["body"] = "\n".join(merged[:8])[:1200]
        existing["tags"] = sorted(set(existing.get("tags") or []) | set(tags))
        existing["version"] = int(existing.get("version") or 1) + 1
        existing["updatedAt"] = store.now_iso()
        existing.setdefault("evidence", [])
        existing["evidence"] = list(dict.fromkeys(existing["evidence"] + list(evidence or [])))[-12:]
        return existing
    skill = {
        "id": f"s-{len(skills) + 1}",
        "roleId": role_id,
        "title": title,
        "body": str(body or "")[:1200],
        "tags": list(dict.fromkeys(tags)),
        "status": "active",
        "version": 1,
        "source": source,
        "evidence": list(evidence or []),
        "createdAt": store.now_iso(),
        "updatedAt": store.now_iso(),
    }
    skills.append(skill)
    return skill


def _add_lesson(
    doc: dict[str, Any], role_id: str, title: str, observation: str,
    tags: list[str], source: str, evidence: list[str] | None = None,
) -> dict[str, Any]:
    lessons = _lessons(doc)
    lesson = {
        "id": f"l-{len(lessons) + 1}",
        "roleId": role_id,
        "title": title,
        "observation": str(observation or "")[:1200],
        "tags": list(dict.fromkeys(tags)),
        "source": source,
        "evidence": list(evidence or []),
        "status": "open",
        "createdAt": store.now_iso(),
    }
    lessons.append(lesson)
    return lesson


def _capture_document_learning(doc: dict[str, Any], doc_obj: dict[str, Any]) -> None:
    """评审通过后，把此前被采纳的修改意见沉淀为作者的技能（不追加到角色卡正文）。"""
    cycle = int(doc_obj.get("cycle") or 1)
    comments: list[str] = []
    session_ids: list[str] = []
    for session in doc_obj.get("sessions") or []:
        if int(session.get("cycle") or 1) != cycle:
            continue
        for vote in session.get("votes") or []:
            if vote.get("verdict") == "approve":
                continue
            for comment in vote.get("comments") or []:
                text = str(comment.get("text") or "").strip()
                if text and text not in comments:
                    comments.append(text)
        if session.get("round") and session.get("round") > 1:
            session_ids.append(str(session.get("id")))
    if not comments:
        return
    spec = DOCUMENT_TYPES.get(str(doc_obj.get("type") or ""), {})
    label = spec.get("label") or "评审"
    author = str(doc_obj.get("author") or "")
    if author and author != "user" and store.is_role(doc, author):
        title = f"{label}评审经验"
        body = "\n".join(f"- {item}" for item in comments[:8])
        tags = [str(doc_obj.get("type") or ""), label, "评审"]
        skill = _upsert_skill(
            doc, author, title, body, tags,
            evidence=[str(doc_obj.get("id")), *session_ids],
            source="document_review",
        )
        _add_lesson(
            doc, author, title, body, tags, "document_review",
            evidence=[str(doc_obj.get("id")), *session_ids],
        )
        try:
            # 成长草稿：评审采纳意见先进待审队列，CTO / BOSS 确认后才进实践手册。
            role_growth.propose_from_learning(
                doc, author, title, body, tags,
                source="document_review",
                source_ref=f"{doc_obj.get('id')}:{doc_obj.get('currentVersionId') or ''}",
                evidence=[str(doc_obj.get("id")), *session_ids],
            )
        except Exception:
            pass
        doc_obj["learnedSkillId"] = skill["id"]


def capture_qa_failure(
    doc: dict[str, Any], task: dict[str, Any], comments: list[str] | None,
    by: str = "qa",
) -> dict[str, Any] | None:
    """QA 验收失败后，把缺陷/验收意见沉淀为 owner 的角色技能。"""
    owner = str(task.get("owner") or "").strip()
    if not owner or owner == "user" or not store.is_role(doc, owner):
        return None
    text = "\n".join(f"- {str(item).strip()}" for item in (comments or []) if str(item).strip())
    if not text:
        text = "- QA 验收未通过，任务已退回返工；先看验收证据与失败点，再按同样标准自检。"
    title = f"QA 缺陷经验：{str(task.get('title') or task.get('id') or '任务')[:40]}"
    tags = [str(task.get("kind") or "implementation"), "QA缺陷", "返工"]
    evidence = [str(task.get("id") or "")]
    skill = _upsert_skill(doc, owner, title, text, tags, evidence=evidence, source="qa_failure")
    _add_lesson(
        doc, owner, title, text, tags, "qa_failure", evidence=evidence,
    )
    try:
        # 成长草稿：QA 缺陷先进待审队列，CTO / BOSS 确认后才进实践手册。
        role_growth.propose_from_learning(
            doc, owner, title, text, tags,
            source="qa_failure",
            source_ref=str(task.get("id") or title),
            evidence=evidence,
        )
    except Exception:
        pass
    return skill


def record_lesson(doc: dict[str, Any], role_id: str, title: str, observation: str,
                  tags: list[str] | None = None, source: str = "manual",
                  evidence: list[str] | None = None) -> dict[str, Any]:
    if not store.is_role(doc, str(role_id)):
        raise store.StoreError(f"角色不存在：{role_id}", 404, "ROLE_NOT_FOUND")
    return _add_lesson(
        doc, str(role_id), str(title or "经验")[:120], str(observation or ""),
        [str(item) for item in (tags or []) if str(item).strip()],
        source, evidence,
    )


def promote_lesson(
    doc: dict[str, Any], lesson_id: str, by: str, as_rule: bool = False,
    scope: str | None = None,
) -> dict[str, Any]:
    lessons = _lessons(doc)
    lesson = next((item for item in lessons if item.get("id") == lesson_id), None)
    if lesson is None:
        raise store.StoreError("经验记录不存在", 404, "LESSON_NOT_FOUND")
    if as_rule:
        rule = {
            "id": f"r-{len(_rules(doc)) + 1}",
            "scope": str(scope or "company"),
            "title": lesson.get("title"),
            "body": str(lesson.get("observation") or "")[:1200],
            "enforcement": "checklist",
            "approvedBy": str(by or "cto"),
            "sourceLessonId": lesson_id,
            "evidence": lesson.get("evidence") or [],
            "status": "active",
            "createdAt": store.now_iso(),
        }
        _rules(doc).append(rule)
        lesson["status"] = "promoted_rule"
        lesson["promotedTo"] = rule["id"]
        return rule
    skill = _upsert_skill(
        doc, lesson.get("roleId"), lesson.get("title"), lesson.get("observation"),
        lesson.get("tags") or [], evidence=lesson.get("evidence") or [], source=lesson.get("source") or "lesson",
    )
    lesson["status"] = "promoted_skill"
    lesson["promotedTo"] = skill["id"]
    return skill


def _rule_applies(scope: str, position_id: str, department_id: str) -> bool:
    return (
        scope == "company"
        or scope == f"position:{position_id}"
        or scope == f"department:{department_id}"
    )


def learning_context(doc: dict[str, Any] | None, role: str, query: str = "") -> str:
    """按岗位规则 + 当前任务相关技能，生成受控的提示词增量（不注入原始经验）。"""
    if not doc:
        return ""
    card = store.role_card(doc, role)
    if not card:
        return ""
    try:
        position = org.appointment_for(doc, role, card)["positionId"]
    except Exception:
        position = ""
    department = (org.POSITIONS.get(position) or {}).get("departmentId", "")
    lines: list[str] = []
    rules = [
        item for item in (doc.get("rules") or [])
        if item.get("status", "active") == "active"
        and _rule_applies(str(item.get("scope") or "company"), position, department)
    ]
    if rules:
        lines.append("岗位/公司规则（必须遵守；最多取前 5 条）：")
        for rule in rules[:5]:
            lines.append(f"- [{rule.get('id')}] {rule.get('title')}：{str(rule.get('body') or '')[:180]}")
    # 角色实践手册（成长层）：只取已复核采纳、当前角色、最多 3 条；未确认的草稿绝不注入。
    playbook = role_growth.prompt_entries(doc, role, query, limit=3)
    if playbook:
        lines.append("岗位实践手册（已复核采纳的角色级做法；与当前任务相关时优先照做，最多 3 条）：")
        for entry in playbook:
            body_text = "；".join(
                re.sub(r"^[-*•]\s*", "", part.strip()).strip()
                for part in str(entry.get("body") or "").splitlines()
                if part.strip()
            )
            lines.append(
                f"- [{entry.get('id')} · 实践 v{entry.get('version')}] "
                f"{entry.get('title')}：{body_text[:300]}"
            )
    q = str(query or "").lower()
    skills = [item for item in (doc.get("skills") or []) if item.get("roleId") == role and item.get("status", "active") == "active"]

    def score(skill: dict[str, Any]) -> int:
        value = 0
        for tag in skill.get("tags") or []:
            text = str(tag or "").lower()
            if text and text in q:
                value += 3
        hay = f"{skill.get('title') or ''} {skill.get('body') or ''}".lower()
        for word in re.findall(r"[a-z0-9_]{2,}", q):
            if word in hay:
                value += 1
        return value

    selected = sorted(
        [(score(item), item) for item in skills],
        key=lambda pair: (pair[0], str(pair[1].get("updatedAt") or "")),
        reverse=True,
    )
    picked = [item for value, item in selected if value > 0][:3]
    if picked:
        lines.append("相关个人技能（与当前任务匹配的前 3 条；只在适用时参考）：")
        for skill in picked:
            lines.append(
                f"- [{skill.get('id')}] {skill.get('title')}：{str(skill.get('body') or '')[:260]}"
            )
    if not lines:
        return ""
    return "\n\n【经验与规则（自动检索，控制长度）】\n" + "\n".join(lines)


def policy_context() -> str:
    return (
        "\n\n【公司制度】\n"
        "- 评审文件每个版本都留档，文件名含版本号+时间；已提交版不可改，改必须先复制新版本。\n"
        "- 每份文档最多评 3 轮；3 轮不一致由 CTO（技术）/BOSS（范围）一次性裁决，不再开第 4 轮。\n"
        "- 测试用例需评审；测试报告不评审，通过率 100% 才通过归档，否则继续修复重测。\n"
        "- QA 可直接找开发确认缺陷；修复放 fix 分支，合并由研发经理执行；收口前对冻结基线全量回归。\n"
        "- 采纳的意见/验收缺陷会沉淀为技能，角色卡正文不追加长文本。"
    )


# ── 视图 ────────────────────────────────────────────────────────────────


def document_view(doc_obj: dict[str, Any], doc: dict[str, Any] | None = None,
                  include_content: bool = True) -> dict[str, Any]:
    spec = DOCUMENT_TYPES.get(str(doc_obj.get("type") or ""), {})
    versions: list[dict[str, Any]] = []
    for version in doc_obj.get("versions") or []:
        item = {
            key: version.get(key) for key in (
                "id", "version", "file", "sha256", "size", "status", "sourceVersionId",
                "createdAt", "createdBy", "archivedAt", "archivedBy", "passRate",
            )
        }
        item["absPath"] = version.get("absPath")
        if include_content:
            item["content"] = version.get("content") or ""
        versions.append(item)
    current = next(
        (item for item in doc_obj.get("versions") or [] if item.get("id") == doc_obj.get("currentVersionId")),
        None,
    )
    view = {
        "id": doc_obj.get("id"),
        "groupId": doc_obj.get("groupId"),
        "type": doc_obj.get("type"),
        "typeLabel": spec.get("label") or doc_obj.get("type"),
        "title": doc_obj.get("title"),
        "author": doc_obj.get("author"),
        "status": doc_obj.get("status"),
        "cycle": doc_obj.get("cycle") or 1,
        "reviewerSeats": list(doc_obj.get("reviewerSeats") or []),
        "decider": doc_obj.get("decider") or spec.get("decider") or "cto",
        "needsReview": bool(spec.get("needsReview", True)),
        "currentVersionId": doc_obj.get("currentVersionId"),
        "currentVersion": current.get("version") if current else None,
        "currentFile": current.get("file") if current else None,
        "currentSha256": current.get("sha256") if current else None,
        "currentPassRate": current.get("passRate") if current else None,
        "versions": versions,
        "sessions": doc_obj.get("sessions") or [],
        "arbitrations": doc_obj.get("arbitrations") or [],
        "createdAt": doc_obj.get("createdAt"),
        "updatedAt": doc_obj.get("updatedAt"),
        "approvedAt": doc_obj.get("approvedAt"),
        "learnedSkillId": doc_obj.get("learnedSkillId"),
    }
    if include_content and current is not None:
        view["content"] = current.get("content") or ""
    if doc and current is not None:
        # 供界面显示：当前在岗评委
        try:
            employees = org.org_view(doc).get("employees") or []
            view["resolvedReviewers"] = {
                seat: [row["roleId"] for row in employees if row.get("positionId") == seat]
                for seat in view["reviewerSeats"]
            }
        except Exception:
            view["resolvedReviewers"] = {}
    return view


def view(doc: dict[str, Any], include_content: bool = True) -> dict[str, Any]:
    return {
        "maxRounds": MAX_ROUNDS,
        "testPassRate": TEST_PASS_RATE,
        "documentTypes": document_types(),
        "documents": [
            document_view(item, doc, include_content=include_content)
            for item in (doc.get("documents") or [])
        ],
        "skills": list(doc.get("skills") or []),
        "rules": list(doc.get("rules") or []),
        "lessons": list(doc.get("lessons") or []),
    }
