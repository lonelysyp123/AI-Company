"""组织与人事：岗位、部门、任命、裁员、人才池档案。

这里只负责「人事档案」这一层：

- Position（岗位）：权限壳子，只有权限和义务；
- RoleCard（角色卡）：目前复用现有的角色卡（role id），里面是能力与特性；
- Appointment（任命）：角色卡占住哪个岗位，以及是否在岗；
- Department（部门）：按岗位归属自动推导，不再使用「团队」概念展示；
- TalentPool（人才池/档案室）：在岗员工、已离职员工、招聘未通过的角色卡都在这里，
  HR 可按行业/岗位筛选，并对离职员工做「未来项目使用概率」评估（>=70% 保留）。

角色卡的能力来自 store.ROLE_CARDS / doc["roles"]；岗位权限来本模块的 POSITIONS。
"""

from __future__ import annotations

from typing import Any

import store


# ── 岗位（权限壳子）─────────────────────────────────────────────────────
DEPARTMENTS: list[dict[str, Any]] = [
    {"id": "dept-tech", "name": "技术管理部", "managerPositionId": "cto",
     "description": "技术治理、评审与仲裁"},
    {"id": "dept-product", "name": "产品部门", "managerPositionId": "pm",
     "description": "立项、需求、验收与结项"},
    {"id": "dept-dev", "name": "开发部门", "managerPositionId": "rd_manager",
     "description": "架构、开发、评审与交付"},
    {"id": "dept-qa", "name": "测试部门", "managerPositionId": "quality_manager",
     "description": "测试设计、执行与质量门禁"},
    {"id": "dept-ops", "name": "运营部门", "managerPositionId": None,
     "description": "内容与运营"},
    {"id": "dept-hr", "name": "人力行政部", "managerPositionId": "hr",
     "description": "招聘、入职与人才池档案管理"},
]

POSITIONS: dict[str, dict[str, Any]] = {
    "cto": {
        "id": "cto", "name": "CTO", "departmentId": "dept-tech", "rank": 1,
        "permissions": ["技术评审投票", "技术仲裁", "升级处理", "组织任免建议"],
        "duties": ["技术治理", "主持技术评审", "处理跨角色技术争议"],
    },
    "pm": {
        "id": "pm", "name": "PM", "departmentId": "dept-product", "rank": 2,
        "permissions": ["编写立项/需求/结项文档", "测试文档评审", "阶段进度协调", "联系 CTO/研发经理"],
        "duties": ["立项与需求文档", "跟进项目阶段进度", "结项材料", "测试用例/报告评审"],
    },
    "rd_manager": {
        "id": "rd_manager", "name": "研发经理", "departmentId": "dept-dev", "rank": 2,
        "permissions": ["编写方案设计", "分配开发任务", "代码评审与合并", "测试文档评审"],
        "duties": ["架构与技术方案", "开发任务分配", "开发团队管理", "交付开发结果"],
    },
    "quality_manager": {
        "id": "quality_manager", "name": "质量经理", "departmentId": "dept-qa", "rank": 2,
        "permissions": ["编写测试计划/用例", "测试用例与报告评审", "分配测试任务", "质量门禁签字"],
        "duties": ["测试策略与计划", "组织测试评审", "质量门禁", "管理测试工程师"],
    },
    "developer": {
        "id": "developer", "name": "开发工程师", "departmentId": "dept-dev", "rank": 3,
        "permissions": ["执行开发任务", "提交代码", "自测"],
        "duties": ["按任务和设计实现功能", "提交并自测代码"],
    },
    "designer": {
        "id": "designer", "name": "界面设计师", "departmentId": "dept-dev", "rank": 3,
        "permissions": ["界面与交互设计", "输出界面原型与设计规范", "评审界面还原度"],
        "duties": ["梳理信息架构与操作流程", "产出可预览的界面原型与设计规范", "配合前端走查还原效果"],
    },
    "electrical_engineer": {
        "id": "electrical_engineer", "name": "电气工程师", "departmentId": "dept-dev", "rank": 3,
        "permissions": ["电气设计与文档", "电气任务执行"],
        "duties": ["电气方案与图纸", "现场电气问题"],
    },
    "qa_engineer": {
        "id": "qa_engineer", "name": "测试工程师", "departmentId": "dept-qa", "rank": 3,
        "permissions": ["执行测试任务", "采集测试证据", "登记缺陷"],
        "duties": ["按质量经理分配的测试任务执行", "记录证据与缺陷"],
    },
    "operations": {
        "id": "operations", "name": "运营专员", "departmentId": "dept-ops", "rank": 3,
        "permissions": ["内容策划与文案撰写", "选题与脚本输出", "数据整理与复盘"],
        "duties": ["输出内容策划、选题脚本与发布文案", "整理内容日历、拍摄清单与数据周报"],
    },
    "hr": {
        "id": "hr", "name": "HR", "departmentId": "dept-hr", "rank": 2,
        "permissions": ["招聘", "入职与任命流程", "人才池档案管理"],
        "duties": ["招聘与入职", "人才池分类与评估", "人员补充"],
    },
}

POSITION_ORDER = tuple(POSITIONS)

# 内置角色（角色卡）的默认岗位；招聘角色按 family 推导
DEFAULT_POSITION_BY_ROLE = {
    "cto": "cto",
    "pm": "pm",
    "dev-manager": "rd_manager",
    "quality-manager": "quality_manager",
    "qa": "qa_engineer",
    "hr": "hr",
    "backend": "developer",
    "frontend": "developer",
    "internet-frontend-web": "designer",
    "electrical": "electrical_engineer",
}
FAMILY_POSITION = {
    "cto": "cto",
    "pm": "pm",
    "backend": "developer",
    "frontend": "developer",
    "electrical": "electrical_engineer",
    "qa": "qa_engineer",
    "hr": "hr",
    "operations": "operations",
}

STATUS_LABELS = {
    "active": "在岗",
    "left": "已离职",
    "candidate": "招聘未通过",
}


def positions() -> list[dict[str, Any]]:
    dept_by_id = {dept["id"]: dept for dept in DEPARTMENTS}
    return [
        {**POSITIONS[position_id], "departmentName": dept_by_id.get(POSITIONS[position_id]["departmentId"], {}).get("name", "")}
        for position_id in POSITION_ORDER
    ]


def _position(position_id: str | None) -> dict[str, Any]:
    if position_id in POSITIONS:
        return POSITIONS[position_id]
    return POSITIONS["developer"]


def default_position_id(role_id: str, card: dict[str, Any] | None = None) -> str:
    if role_id in DEFAULT_POSITION_BY_ROLE:
        return DEFAULT_POSITION_BY_ROLE[role_id]
    family = str((card or {}).get("family") or "")
    return FAMILY_POSITION.get(family, "developer")


def appointment_for(doc: dict[str, Any], role_id: str, card: dict[str, Any] | None = None) -> dict[str, Any]:
    """读取任命（不落库）；没有显式任命时按角色默认岗位推导。"""
    card = card or store.role_card(doc, role_id)
    stored = (doc.get("appointments") or {}).get(role_id)
    stored = stored if isinstance(stored, dict) else {}
    position_id = stored.get("positionId")
    if position_id not in POSITIONS:
        position_id = default_position_id(role_id, card)
    status = stored.get("status")
    if status not in ("active", "left", "removed"):
        status = "left" if card.get("active", True) is False else "active"
    result = dict(stored)
    result.update({
        "roleId": role_id,
        "positionId": position_id,
        "status": status,
        "appointedBy": stored.get("appointedBy") or "system",
    })
    return result


def _role_rows(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """公司全部角色卡档案（含在岗、离职、停用；不含 BOSS 和已删除）。"""
    used: dict[str, list[str]] = {}
    busy: set[str] = set()
    for group in doc.get("groups") or []:
        for member in group.get("members") or []:
            role_id = member.get("role")
            if not role_id:
                continue
            bucket = used.setdefault(role_id, [])
            if group["id"] not in bucket:
                bucket.append(group["id"])
            if member.get("state") in ("working", "thinking"):
                busy.add(role_id)

    rows: list[dict[str, Any]] = []
    for role_id, card in store.all_role_cards(doc).items():
        if role_id == "user":
            continue
        appt = appointment_for(doc, role_id, card)
        if appt["status"] == "removed":
            continue
        position = _position(appt["positionId"])
        department = next((d for d in DEPARTMENTS if d["id"] == position["departmentId"]), None)
        rows.append({
            "roleId": role_id,
            "role": role_id,
            "name": card.get("name") or role_id,
            "title": card.get("title") or "",
            "color": card.get("color"),
            "icon": card.get("icon"),
            "quote": card.get("quote") or "",
            "industry": card.get("industry") or "general",
            "family": card.get("family") or "",
            "specialty": card.get("specialty") or "",
            "seniority": card.get("seniority") or "",
            "skills": list(card.get("skills") or []),
            "tools": list(card.get("tools") or []),
            "duties": list(card.get("duties") or []),
            "can": list(card.get("can") or []),
            "cannot": list(card.get("cannot") or []),
            "origin": card.get("origin") or "builtin",
            "active": card.get("active", True) is not False,
            "status": appt["status"],
            "positionId": position["id"],
            "positionName": position["name"],
            "positionPermissions": list(position["permissions"]),
            "positionDuties": list(position["duties"]),
            "departmentId": position["departmentId"],
            "departmentName": (department or {}).get("name", ""),
            "appointedAt": appt.get("appointedAt"),
            "appointedBy": appt.get("appointedBy"),
            "leftAt": appt.get("leftAt"),
            "layoffNote": appt.get("layoffNote") or "",
            "evaluation": appt.get("evaluation"),
            "usedIn": used.get(role_id, []),
            "busy": role_id in busy,
            "inGroups": used.get(role_id, []),
        })
    rows.sort(key=lambda row: (0 if row.get("origin") == "builtin" else 1, row["roleId"]))
    return rows


def _candidate_rows(doc: dict[str, Any], known_roles: set[str]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for hire in doc.get("hires") or []:
        if hire.get("state") != "rejected":
            continue
        card = hire.get("card") if isinstance(hire.get("card"), dict) else {}
        role_id = str(card.get("id") or "")
        if not role_id or role_id in known_roles or role_id in seen:
            continue
        seen.add(role_id)
        position_id = default_position_id(role_id, card)
        position = _position(position_id)
        department = next((d for d in DEPARTMENTS if d["id"] == position["departmentId"]), None)
        rows.append({
            "entryId": f"hire:{hire.get('id')}",
            "roleId": role_id,
            "role": role_id,
            "name": card.get("name") or role_id,
            "title": card.get("title") or "",
            "color": card.get("color"),
            "icon": card.get("icon"),
            "quote": card.get("quote") or "",
            "industry": card.get("industry") or "general",
            "family": card.get("family") or "",
            "specialty": card.get("specialty") or "",
            "seniority": card.get("seniority") or "",
            "skills": list(card.get("skills") or []),
            "tools": list(card.get("tools") or []),
            "duties": list(card.get("duties") or []),
            "can": list(card.get("can") or []),
            "cannot": list(card.get("cannot") or []),
            "origin": "candidate",
            "active": False,
            "status": "candidate",
            "positionId": position["id"],
            "positionName": position["name"],
            "positionPermissions": list(position["permissions"]),
            "positionDuties": list(position["duties"]),
            "departmentId": position["departmentId"],
            "departmentName": (department or {}).get("name", ""),
            "hireId": hire.get("id"),
            "candidateSource": "招聘未通过",
            "rejectedAt": hire.get("decidedAt") or hire.get("createdAt"),
            "hireNote": hire.get("note") or "",
            "evaluation": None,
            "usedIn": [],
            "busy": False,
            "inGroups": [],
        })
    rows.sort(key=lambda row: (row.get("rejectedAt") or "", row["roleId"]))
    return rows


def org_view(doc: dict[str, Any]) -> dict[str, Any]:
    rows = _role_rows(doc)
    known = {row["roleId"] for row in rows}
    candidates = _candidate_rows(doc, known)
    active = [row for row in rows if row["status"] == "active"]
    left = [row for row in rows if row["status"] == "left"]

    departments: list[dict[str, Any]] = []
    for dept in DEPARTMENTS:
        members = [row for row in active if row["departmentId"] == dept["id"]]
        manager = None
        if dept.get("managerPositionId"):
            manager = next(
                (row for row in active if row["positionId"] == dept["managerPositionId"]),
                None,
            )
        manager_position = POSITIONS.get(dept.get("managerPositionId") or "")
        departments.append({
            **dept,
            "managerPositionName": (manager_position or {}).get("name", ""),
            "manager": {"roleId": manager["roleId"], "name": manager["name"]}
            if manager else None,
            "memberCount": len(members),
            "members": members,
        })

    entries = [
        {
            **row,
            "entryId": row["roleId"],
        }
        for row in active + left
    ] + candidates

    return {
        "positions": positions(),
        "departments": departments,
        "employees": active,
        "leftEmployees": left,
        "candidates": candidates,
        "pool": {
            "entries": entries,
            "counts": {
                "employees": len(active),
                "left": len(left),
                "candidates": len(candidates),
                "total": len(entries),
                "keep": sum(
                    1 for row in left
                    if isinstance(row.get("evaluation"), dict) and row["evaluation"].get("keep")
                ),
            },
        },
        "statusLabels": STATUS_LABELS,
        "threshold": 70,
    }


def public_roster(doc: dict[str, Any], group: dict[str, Any]) -> list[dict[str, Any]]:
    """群公开名册：本群所有成员都能看到的人、岗位、部门和能力摘要。"""
    rows = {row["roleId"]: row for row in org_view(doc).get("employees") or []}
    result: list[dict[str, Any]] = []
    for member in group.get("members") or []:
        role_id = str(member.get("role") or "")
        if not role_id:
            continue
        card = store.role_card(doc, role_id) or {}
        state = str(member.get("state") or "idle")
        if role_id == "user":
            result.append({
                "roleId": "user",
                "name": card.get("name") or "BOSS",
                "title": card.get("title") or "BOSS",
                "positionId": None,
                "positionName": "BOSS",
                "departmentName": "",
                "specialty": "",
                "skills": [],
                "state": state,
            })
            continue
        row = rows.get(role_id)
        if row is not None:
            result.append({
                "roleId": role_id,
                "name": row.get("name") or card.get("name") or role_id,
                "title": row.get("title") or card.get("title") or "",
                "positionId": row.get("positionId"),
                "positionName": row.get("positionName") or "",
                "departmentName": row.get("departmentName") or "",
                "specialty": row.get("specialty") or "",
                "skills": list(row.get("skills") or []),
                "state": state,
            })
            continue
        appt = appointment_for(doc, role_id, card)
        position = _position(appt["positionId"])
        department = next((d for d in DEPARTMENTS if d["id"] == position["departmentId"]), None)
        result.append({
            "roleId": role_id,
            "name": card.get("name") or role_id,
            "title": card.get("title") or "",
            "positionId": position["id"],
            "positionName": position["name"],
            "departmentName": (department or {}).get("name", ""),
            "specialty": card.get("specialty") or "",
            "skills": list(card.get("skills") or []),
            "state": state,
        })
    return result


def _employee_row(doc: dict[str, Any], role_id: str) -> dict[str, Any]:
    row = next((item for item in _role_rows(doc) if item["roleId"] == role_id), None)
    if row is None:
        raise store.StoreError("员工不存在", 404, "EMPLOYEE_NOT_FOUND")
    return row


def appoint(doc: dict[str, Any], role_id: str, position_id: str) -> dict[str, Any]:
    """BOSS 任命/调整员工岗位。"""
    card = store.role_card(doc, role_id)
    if not card or role_id == "user":
        raise store.StoreError("员工不存在", 404, "EMPLOYEE_NOT_FOUND")
    if position_id not in POSITIONS:
        raise store.StoreError(f"未知岗位：{position_id}", 400, "POSITION_INVALID")
    current = appointment_for(doc, role_id, card)
    if current["status"] == "removed":
        raise store.StoreError("这张角色卡已从人才池删除，不能任命", 409, "EMPLOYEE_REMOVED")
    appointments = doc.setdefault("appointments", {})
    record = dict(appointments.get(role_id) or {})
    record.update({
        "positionId": position_id,
        "status": "active",
        "appointedAt": store.now_iso(),
        "appointedBy": "boss",
    })
    for key in ("leftAt", "layoffNote", "removedAt", "removedBy", "evaluation"):
        record.pop(key, None)
    appointments[role_id] = record
    if role_id in (doc.get("roles") or {}):
        doc["roles"][role_id]["active"] = True
    return org_view(doc)


def layoff(doc: dict[str, Any], role_id: str, note: str = "") -> dict[str, Any]:
    """BOSS 裁员：卡不删除，进入人才池等待 HR 评估。"""
    card = store.role_card(doc, role_id)
    if not card or role_id == "user":
        raise store.StoreError("员工不存在", 404, "EMPLOYEE_NOT_FOUND")
    appt = appointment_for(doc, role_id, card)
    if appt["status"] != "active":
        raise store.StoreError("该员工当前不在岗，无需裁员", 409, "EMPLOYEE_NOT_ACTIVE")

    busy_states = ("working", "thinking", "queued", "waiting")
    for group in doc.get("groups") or []:
        for member in group.get("members") or []:
            if member.get("role") != role_id:
                continue
            if member.get("state") in busy_states:
                raise store.StoreError(
                    f"{card.get('name') or role_id} 正在工作或排队（{member.get('state')}），"
                    "请等这一轮结束再裁员",
                    409, "EMPLOYEE_BUSY",
                )
    if any(item.get("role") == role_id for item in doc.get("queue") or []):
        raise store.StoreError("该员工还有排队的任务，先处理完再裁员", 409, "EMPLOYEE_HAS_TASKS")
    open_tasks = [
        task for task in doc.get("tasks") or []
        if task.get("status") not in ("done", "cancelled")
        and role_id in (task.get("owner"), task.get("leadId"))
    ]
    if open_tasks:
        ids = "、".join(str(task.get("id")) for task in open_tasks[:3])
        raise store.StoreError(f"该员工还有未收口的任务（{ids}），先转派或关闭再裁员", 409, "EMPLOYEE_HAS_TASKS")

    now = store.now_iso()
    appointments = doc.setdefault("appointments", {})
    record = dict(appointments.get(role_id) or {})
    record.update({
        "positionId": appt["positionId"],
        "status": "left",
        "leftAt": now,
        "leftBy": "boss",
        "layoffNote": (note or "")[:500],
        "appointedBy": appt.get("appointedBy") or "system",
    })
    record.pop("evaluation", None)
    appointments[role_id] = record
    if role_id in (doc.get("roles") or {}):
        doc["roles"][role_id]["active"] = False

    for group in doc.get("groups") or []:
        group["members"] = [m for m in group.get("members") or [] if m.get("role") != role_id]
        if group.get("members"):
            group["updatedAt"] = now
    for team in doc.get("teams") or []:
        team["members"] = [m for m in team.get("members") or [] if m != role_id]
        if team.get("leadId") == role_id:
            team["leadId"] = ""
    for table in (doc.get("fileOwnership") or {}).values():
        if not isinstance(table, dict):
            continue
        for path in list(table):
            record_owner = table.get(path)
            if isinstance(record_owner, dict) and record_owner.get("owner") == role_id:
                table.pop(path, None)
    return org_view(doc)


def evaluate(doc: dict[str, Any], role_id: str, probability: Any, note: str = "") -> dict[str, Any]:
    """HR 评估离职角色卡未来项目使用概率；>=70% 保留在人才池。"""
    card = store.role_card(doc, role_id)
    if not card or role_id == "user":
        raise store.StoreError("员工不存在", 404, "EMPLOYEE_NOT_FOUND")
    appt = appointment_for(doc, role_id, card)
    if appt["status"] != "left":
        raise store.StoreError("只有已离职员工需要做人才池评估", 409, "EMPLOYEE_NOT_LEFT")
    try:
        value = float(probability)
    except (TypeError, ValueError) as exc:
        raise store.StoreError("使用概率必须是 0-100 的数字", 400, "PROBABILITY_INVALID") from exc
    if value < 0 or value > 100:
        raise store.StoreError("使用概率必须在 0-100 之间", 400, "PROBABILITY_INVALID")
    appointments = doc.setdefault("appointments", {})
    record = dict(appointments.get(role_id) or {})
    record.update({
        "positionId": appt["positionId"],
        "status": "left",
        "evaluation": {
            "probability": round(value, 1),
            "keep": value >= 70,
            "note": (note or "")[:500],
            "evaluatedBy": "hr",
            "evaluatedAt": store.now_iso(),
        },
    })
    appointments[role_id] = record
    return org_view(doc)


def delete_pool_entry(doc: dict[str, Any], role_id: str) -> dict[str, Any]:
    """HR 删除人才池中的离职角色卡；仅限已评估且 <70% 不保留的卡。"""
    card = store.role_card(doc, role_id)
    if not card or role_id == "user":
        raise store.StoreError("角色卡不存在", 404, "EMPLOYEE_NOT_FOUND")
    appt = appointment_for(doc, role_id, card)
    if appt["status"] != "left":
        raise store.StoreError("只有在人才池中的离职角色卡可以删除", 409, "EMPLOYEE_NOT_LEFT")
    evaluation = appt.get("evaluation")
    if not isinstance(evaluation, dict):
        raise store.StoreError("请先由 HR 完成使用概率评估", 409, "EVALUATION_REQUIRED")
    if evaluation.get("keep"):
        raise store.StoreError("评估结果 >=70%，按人才池规则必须保留，不能删除", 409, "POOL_MUST_KEEP")
    appointments = doc.setdefault("appointments", {})
    record = dict(appointments.get(role_id) or {})
    record.update({
        "positionId": appt["positionId"],
        "status": "removed",
        "removedAt": store.now_iso(),
        "removedBy": "hr",
        "evaluation": evaluation,
    })
    appointments[role_id] = record
    if role_id in (doc.get("roles") or {}):
        doc["roles"].pop(role_id, None)
    return org_view(doc)
