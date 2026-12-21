"""M5.2 团队、项目生命周期、recon 与项目脑。

- 团队：lead + members + ownership（路径前缀 → 组员）
- 生命周期：recon → planned → active → maintaining
- recon：60 分钟时间盒的 analysis 任务 + 六件套产物
"""

from __future__ import annotations

import time
from typing import Any

import store
import tasks

LIFECYCLES = ("recon", "planned", "active", "maintaining")
TEAM_KINDS = ("backend", "frontend", "fullstack", "qa", "custom")
ARTIFACT_KEYS = (
    "项目说明.md",
    "代码地图.md",
    "文件归属.json",
    "测试基线.md",
    "风险清单.md",
    "开发规范.md",
)
MIN_ARTIFACTS = ("项目说明.md", "测试基线.md", "文件归属.json")
RECON_MINUTES = 60


def find_team(doc: dict[str, Any], team_id: str | None) -> dict[str, Any]:
    if not team_id:
        raise store.StoreError("缺少 teamId", 400, "TEAM_ID_REQUIRED")
    for team in doc.get("teams", []):
        if team.get("id") == team_id:
            return team
    raise store.StoreError(f"团队不存在：{team_id}", 404, "TEAM_NOT_FOUND")


def teams_of(doc: dict[str, Any], group_id: str | None = None) -> list[dict[str, Any]]:
    """团队是公司级对象：`scope: company` 或没有 groupId 的团队对所有项目群可见。"""
    rows = [
        team for team in doc.get("teams", [])
        if team.get("scope") == "company"
        or not team.get("groupId")
        or not group_id
        or team.get("groupId") == group_id
    ]
    rows.sort(key=lambda team: team.get("id") or "")
    return rows


def _team_for_group(doc: dict[str, Any], group_id: str) -> dict[str, Any] | None:
    rows = teams_of(doc, group_id)
    return rows[0] if rows else None


def effective_ownership(doc: dict[str, Any], group_id: str,
                        team: dict[str, Any] | None = None) -> dict[str, Any]:
    """项目实际生效的文件归属：公司级团队默认 + 本项目覆盖（项目优先）。"""
    team = team or _team_for_group(doc, group_id)
    merged = dict((team or {}).get("ownership") or {})
    try:
        group = store.find_group(doc, group_id)
    except store.StoreError:
        group = {}
    merged.update(group.get("ownership") or {})
    return merged


def set_ownership(path: str | str, group_id: str, value: dict[str, Any],
                  by: str = "user") -> dict[str, Any]:
    """BOSS/组长给某个项目设置文件归属覆盖（公司级团队归属不动）。"""

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        group = store.find_group(doc, group_id)
        team = _team_for_group(doc, group_id)
        # 项目归属可以分给本群任何执行角色（QA/前端/UI 也常有文件），不只后端组成员。
        members = [
            str(m.get("role")) for m in group.get("members") or []
            if str(m.get("role")) not in ("user", "cto")
        ]
        lead_id = (team or {}).get("leadId")
        cleaned = _clean_ownership(doc, None, members, lead_id, value or {})
        group["ownership"] = cleaned
        group["updatedAt"] = store.now_iso()
        store.append_audit(path, {
            "event": "ownership.set", "group": group_id, "by": by,
            "paths": sorted(cleaned),
        })
        return cleaned

    return store.mutate(path, fn)


def _member(doc: dict[str, Any], group: dict[str, Any], role_id: str) -> bool:
    return any(member.get("role") == role_id for member in group.get("members", []))


def _clean_role(doc: dict[str, Any], group: dict[str, Any], value: Any, field: str) -> str:
    role_id = str(value).strip() if isinstance(value, str) else ""
    if not role_id:
        raise store.StoreError(f"{field} 不能为空", 400, "TEAM_MEMBER_INVALID")
    if role_id in ("user", "cto"):
        raise store.StoreError("BOSS / CTO 不能当组长或组员", 400, "TEAM_MEMBER_INVALID")
    if not store.is_role(doc, role_id):
        raise store.StoreError(f"未知角色：{role_id}", 400, "TEAM_MEMBER_INVALID")
    if group is not None and not _member(doc, group, role_id):
        raise store.StoreError(f"{role_id} 不在这个群聊里", 400, "TEAM_MEMBER_NOT_IN_GROUP")
    return role_id


def _clean_prefix(value: Any) -> str:
    path = str(value).strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    if not path or path.startswith("/") or ".." in path.split("/"):
        raise store.StoreError(f"ownership 路径不合法：{value}", 400, "TEAM_OWNERSHIP_INVALID")
    if path.endswith("/**"):
        base = path[:-3]
        if not base or any(ch in base for ch in "*?[]{}"):
            raise store.StoreError(f"ownership 前缀不合法：{value}", 400, "TEAM_OWNERSHIP_INVALID")
        return path
    if any(ch in path for ch in "*?[]{}"):
        raise store.StoreError("ownership 只支持 `dir/**` 或精确文件", 400, "TEAM_OWNERSHIP_INVALID")
    return path


def _clean_ownership(
    doc: dict[str, Any], group: dict[str, Any], members: list[str], lead_id: str, value: Any
) -> dict[str, Any]:
    """路径 → 归属人。一个路径可以写多个归属人（``{"src/**": ["backend", "iot-backend-iot-2"]}``），
    存的时候单人存字符串、多人存数组；旧数据（字符串）照常读。"""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise store.StoreError("ownership 必须是对象", 400, "TEAM_OWNERSHIP_INVALID")
    ownership: dict[str, Any] = {}
    for raw_pattern, raw_owner in value.items():
        pattern = _clean_prefix(raw_pattern)
        raw_owners = raw_owner if isinstance(raw_owner, list) else [raw_owner]
        owners: list[str] = []
        for item in raw_owners:
            if not isinstance(item, str):
                raise store.StoreError(
                    f"ownership 的 owner 必须是角色 id：{pattern}", 400, "TEAM_OWNERSHIP_INVALID"
                )
            owner = item.strip()
            # 文件归属不再要求 owner 在团队里：创建者/任何在职角色都可以持有。
            if not store.is_role(doc, owner) or owner == "user":
                raise store.StoreError(
                    f"ownership 的 owner 不是有效角色：{owner}", 400, "TEAM_OWNERSHIP_INVALID"
                )
            if owner not in owners:
                owners.append(owner)
        if not owners:
            raise store.StoreError(f"ownership 的 owner 不能为空：{pattern}", 400, "TEAM_OWNERSHIP_INVALID")
        ownership[pattern] = owners[0] if len(owners) == 1 else owners
    return ownership


def owner_of(ownership: dict[str, str], path: str) -> str | None:
    """返回最能匹配该文件的 owner；`dir/**` 优先于精确文件。"""
    return tasks.owner_of(ownership, path)


def _mirror_ownership(doc: dict[str, Any], group_ids: list[str],
                      ownership: dict[str, Any], by: str) -> None:
    """把旧的团队归属迁移/写入后台 fileOwnership，不再存进团队对象。"""
    for gid in group_ids:
        table = doc.setdefault("fileOwnership", {}).setdefault(gid, {})
        for path, owners in ownership.items():
            owner = owners[0] if isinstance(owners, list) else owners
            if not owner:
                continue
            table[store.normalize_owner_path(path)] = {
                "owner": str(owner),
                "createdBy": str(by),
                "at": store.now_iso(),
                "source": "migrated",
            }


def create_team(path: str | str, payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise store.StoreError("团队必须是对象", 400, "TEAM_INVALID")
    group_id = str(payload.get("groupId") or "").strip()
    scope = str(payload.get("scope") or ("company" if not group_id else "group")).strip()
    if scope not in ("company", "group"):
        raise store.StoreError("scope 只能是 company / group", 400, "TEAM_SCOPE_INVALID")
    if scope == "group" and not group_id:
        raise store.StoreError("缺少 groupId", 400, "GROUP_ID_REQUIRED")
    kind = str(payload.get("kind") or "backend").strip()
    if kind not in TEAM_KINDS:
        raise store.StoreError(f"未知团队类型：{kind}", 400, "TEAM_KIND_INVALID")

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        group = store.find_group(doc, group_id) if group_id else None
        lead_id = _clean_role(doc, group, payload.get("leadId"), "leadId")
        raw_members = payload.get("members") or []
        if not isinstance(raw_members, list):
            raise store.StoreError("members 必须是数组", 400, "TEAM_MEMBER_INVALID")
        members: list[str] = []
        for raw in raw_members:
            role_id = _clean_role(doc, group, raw, "members")
            if role_id != lead_id and role_id not in members:
                members.append(role_id)
        ownership = _clean_ownership(doc, group, members, lead_id, payload.get("ownership"))
        if ownership:
            targets = (
                [g["id"] for g in doc.get("groups", []) if g.get("kind") == "project"]
                if scope == "company" else [group_id]
            )
            _mirror_ownership(doc, targets, ownership, lead_id)
        used = {team.get("id") for team in doc.get("teams", [])}
        n = 1
        while f"team-{n}" in used:
            n += 1
        team = {
            "id": f"team-{n}",
            "groupId": group_id or None,
            "scope": scope,
            "kind": kind,
            "name": str(payload.get("name") or f"{kind} 组").strip()[:40],
            "leadId": lead_id,
            "members": members,
            "createdAt": store.now_iso(),
        }
        doc.setdefault("teams", []).append(team)
        store.append_audit(path, {"event": "team.create", "team": team["id"], "group": group_id or None})
        return team

    return store.mutate(path, fn)


def update_team(path: str | str, team_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        team = find_team(doc, team_id)
        group = store.find_group(doc, team["groupId"]) if team.get("groupId") else None
        lead_id = team["leadId"]
        members = list(team.get("members") or [])
        if "leadId" in patch:
            lead_id = _clean_role(doc, group, patch.get("leadId"), "leadId")
        if "members" in patch:
            raw = patch.get("members")
            if not isinstance(raw, list):
                raise store.StoreError("members 必须是数组", 400, "TEAM_MEMBER_INVALID")
            members = []
            for item in raw:
                role_id = _clean_role(doc, group, item, "members")
                if role_id != lead_id and role_id not in members:
                    members.append(role_id)
        if "ownership" in patch:
            cleaned = _clean_ownership(doc, group, members, lead_id, patch.get("ownership"))
            targets = (
                [g["id"] for g in doc.get("groups", []) if g.get("kind") == "project"]
                if team.get("scope") == "company" else [team.get("groupId")]
            )
            _mirror_ownership(doc, [t for t in targets if t], cleaned, lead_id)
            team.pop("ownership", None)
        if "name" in patch:
            team["name"] = str(patch.get("name") or team["name"]).strip()[:40]
        team["leadId"] = lead_id
        team["members"] = members
        team["updatedAt"] = store.now_iso()
        store.append_audit(path, {"event": "team.update", "team": team_id})
        return team

    return store.mutate(path, fn)


def delete_team(path: str | str, team_id: str) -> dict[str, Any]:
    """删除团队。还有未结束的任务挂在这个团队上时拒绝：先取消任务或改挂别的团队。

    只删团队这条记录（组长/组员/文件归属）；不碰群成员、不碰工作区文件。
    """

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        team = find_team(doc, team_id)
        active = [
            task["id"] for task in doc.get("tasks", [])
            if task.get("teamId") == team_id and task.get("status") not in tasks.TERMINAL
        ]
        if active:
            raise store.StoreError(
                f"还有任务挂在这个团队上：{'、'.join(active[:5])}；先取消任务或改挂别的团队",
                409, "TEAM_IN_USE",
            )
        doc["teams"] = [item for item in doc.get("teams", []) if item.get("id") != team_id]
        store.append_audit(path, {
            "event": "team.delete", "team": team_id, "group": team.get("groupId"),
        })
        return {"deleted": team_id, "groupId": team.get("groupId")}

    return store.mutate(path, fn)


def set_lifecycle(path: str | str, group_id: str, lifecycle: str) -> dict[str, Any]:
    lifecycle = str(lifecycle or "").strip()
    if lifecycle not in LIFECYCLES:
        raise store.StoreError(f"未知项目阶段：{lifecycle}", 400, "PROJECT_LIFECYCLE_INVALID")

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        group = store.find_group(doc, group_id)
        group["lifecycle"] = lifecycle
        group["updatedAt"] = store.now_iso()
        store.append_audit(path, {
            "event": "project.lifecycle", "group": group_id, "lifecycle": lifecycle,
        })
        return {"groupId": group_id, "lifecycle": lifecycle}

    return store.mutate(path, fn)


def start_recon(path: str | str, payload: dict[str, Any]) -> dict[str, Any]:
    group_id = str(payload.get("groupId") or "").strip()
    if not group_id:
        raise store.StoreError("缺少 groupId", 400, "GROUP_ID_REQUIRED")
    doc = store.load(path)
    group = store.find_group(doc, group_id)
    current = group.get("recon") or {}
    if current.get("status") == "running":
        raise store.StoreError("这个项目的 recon 已经在跑", 409, "RECON_RUNNING")

    lead_id = str(payload.get("leadId") or "").strip()
    if not lead_id:
        teams = teams_of(doc, group_id)
        lead_id = teams[0]["leadId"] if teams else ""
    if not lead_id:
        raise store.StoreError("需要 leadId（或先建团队）", 400, "RECON_LEAD_REQUIRED")
    if lead_id in ("user", "cto"):
        raise store.StoreError("BOSS / CTO 不能做 recon", 400, "RECON_LEAD_INVALID")
    if not _member(doc, group, lead_id):
        raise store.StoreError(f"{lead_id} 不在这个群聊里", 400, "RECON_LEAD_INVALID")

    deadline = int(time.time()) + RECON_MINUTES * 60
    result = tasks.create_task(path, {
        "groupId": group_id,
        "kind": "analysis",
        "title": "项目 recon（60 分钟）",
        "owner": lead_id,
        "leadId": lead_id,
        "priority": 0,
        "budget": {"requests": 20, "minutes": RECON_MINUTES},
        "status": "queued",
        "meta": {"recon": True, "deadline": deadline},
    })

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        group = store.find_group(doc, group_id)
        group["lifecycle"] = "recon"
        group["recon"] = {
            "status": "running",
            "taskId": result["task"]["id"],
            "startedAt": store.now_iso(),
            "deadline": deadline,
            "artifacts": {},
            "unknowns": [],
        }
        return group["recon"]

    recon = store.mutate(path, fn)
    return {"task": result["task"], "recon": recon, "lifecycle": "recon"}


def complete_recon(path: str | str, payload: dict[str, Any]) -> dict[str, Any]:
    group_id = str(payload.get("groupId") or "").strip()
    if not group_id:
        raise store.StoreError("缺少 groupId", 400, "GROUP_ID_REQUIRED")
    artifacts = payload.get("artifacts") or {}
    if not isinstance(artifacts, dict):
        raise store.StoreError("artifacts 必须是对象", 400, "RECON_ARTIFACTS_INVALID")
    clean: dict[str, str] = {}
    for key, value in artifacts.items():
        if key not in ARTIFACT_KEYS:
            raise store.StoreError(f"未知 recon 产物：{key}", 400, "RECON_ARTIFACT_UNKNOWN")
        text = str(value or "").strip()
        if text:
            clean[key] = text
    missing = [key for key in MIN_ARTIFACTS if not clean.get(key)]
    if missing:
        raise store.StoreError(
            "recon 至少要有 " + "、".join(MIN_ARTIFACTS) + "；缺：" + "、".join(missing),
            400,
            "RECON_INCOMPLETE",
        )
    unknowns = payload.get("unknowns") or []
    if not isinstance(unknowns, list):
        raise store.StoreError("unknowns 必须是数组", 400, "RECON_UNKNOWN_INVALID")

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        group = store.find_group(doc, group_id)
        recon = group.get("recon") or {}
        group["lifecycle"] = "planned"
        group["recon"] = {
            **recon,
            "status": "done",
            "finishedAt": store.now_iso(),
            "artifacts": clean,
            "unknowns": [str(item) for item in unknowns][:50],
        }
        brain = doc.setdefault("projectBrain", {})
        brain[group_id] = {
            "mapVersion": str(payload.get("mapVersion") or store.now_iso()),
            "artifacts": clean,
            "unknowns": group["recon"]["unknowns"],
            "updatedAt": store.now_iso(),
            "updatedBy": str(payload.get("by") or "lead"),
        }
        store.append_audit(path, {
            "event": "project.recon.done", "group": group_id,
            "artifacts": sorted(clean), "unknowns": len(unknowns),
        })
        return {"groupId": group_id, "lifecycle": "planned",
                "recon": group["recon"], "brain": brain[group_id]}

    return store.mutate(path, fn)


def brain_of(doc: dict[str, Any], group_id: str) -> dict[str, Any] | None:
    return (doc.get("projectBrain") or {}).get(group_id)


def project_view(doc: dict[str, Any], group_id: str) -> dict[str, Any]:
    group = store.find_group(doc, group_id)
    return {
        "groupId": group_id,
        "lifecycle": group.get("lifecycle") or "active",
        "recon": group.get("recon"),
        "brain": brain_of(doc, group_id),
        "teams": teams_of(doc, group_id),
    }
