"""M5.1 任务实体：状态机、文件认领、校验与持久化。

任务与消息解耦：消息里的 `task` 仍是 ASSIGN 的 m-id（签名用），
任务实体用 `t-N`，后续通过 `assignMessageId` 关联（M5.2 接入）。
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import store
import governance

KINDS = ("analysis", "implementation", "review", "merge", "resolve")
STATUSES = (
    "draft", "queued", "running", "blocked", "review", "qa",
    "merge", "conflict", "done", "failed", "paused", "cancelled", "superseded",
    "suspended",
)
TERMINAL = ("done", "cancelled", "superseded", "suspended")
CLAIM_LEASE_SECONDS = 90 * 60
# 文件认领只在「还在编辑/评审」阶段生效；评审通过进入 QA 之后不再锁文件：
# 验收与合并使用证据/提交/diff，不需要继续占着 source 文件的编辑认领。
ACTIVE_CLAIM_STATUSES = (
    "queued", "running", "blocked", "review", "conflict", "paused", "failed",
)
TRANSITIONS: dict[str, set[str]] = {
    "draft": {"queued", "cancelled", "superseded", "suspended"},
    "queued": {"running", "paused", "cancelled", "superseded", "suspended"},
    "running": {"review", "paused", "failed", "blocked", "cancelled", "superseded", "suspended"},
    "blocked": {"queued", "running", "paused", "failed", "cancelled", "superseded", "suspended"},
    "review": {"qa", "running", "paused", "failed", "cancelled", "superseded", "suspended"},
    "qa": {"merge", "running", "paused", "failed", "cancelled", "superseded", "suspended"},
    "merge": {"done", "conflict", "running", "paused", "failed", "cancelled", "superseded", "suspended"},
    "conflict": {"merge", "running", "review", "paused", "failed", "cancelled", "superseded", "suspended"},
    "paused": {"queued", "running", "review", "cancelled", "failed", "superseded", "suspended"},
    "failed": {"queued", "running", "cancelled", "superseded", "suspended"},
    "suspended": {"queued", "running", "cancelled"},
    "done": set(),
    "cancelled": set(),
    "superseded": set(),
}

MAX_FILES_PER_TASK = 30
WARN_FILES_PER_TASK = 20
MAX_TITLE = 80
ABS_PATH = re.compile(r"^(?:[A-Za-z]:|/)")
DRIVE_OR_ROOT = re.compile(r"^(?:[A-Za-z]:/|/)")


def now() -> str:
    return store.now_iso()


def find_task(doc: dict[str, Any], task_id: str | None) -> dict[str, Any]:
    if not task_id:
        raise store.StoreError("缺少 taskId", 400, "TASK_ID_REQUIRED")
    for task in doc.get("tasks", []):
        if task.get("id") == task_id:
            return task
    raise store.StoreError(f"任务不存在：{task_id}", 404, "TASK_NOT_FOUND")


def _clean_title(value: Any) -> str:
    title = str(value).strip() if isinstance(value, str) else ""
    if not title:
        raise store.StoreError("任务标题不能为空", 400, "TASK_TITLE_REQUIRED")
    if len(title) > MAX_TITLE:
        raise store.StoreError(f"任务标题不能超过 {MAX_TITLE} 字", 400, "TASK_TITLE_TOO_LONG")
    return title


_CN_DIGITS = "零一二三四五六七八九"


def _chinese_number(value: int) -> str:
    """2 -> 二，12 -> 十二，25 -> 二十五；用于同名任务的中文区分。"""
    if value < 10:
        return _CN_DIGITS[value]
    if value < 20:
        tail = _CN_DIGITS[value % 10] if value % 10 else ""
        return "十" + tail
    if value < 100:
        tail = _CN_DIGITS[value % 10] if value % 10 else ""
        return _CN_DIGITS[value // 10] + "十" + tail
    return str(value)


def _unique_task_name(
    doc: dict[str, Any], group_id: str, base: str, exclude_id: str | None = None
) -> str:
    """任务的中文显示名；同项目重名时追加（二）（三），不再用 t-编号作展示。"""
    base = (base or "未命名任务").strip()
    used = {
        str(task.get("name") or task.get("title") or "")
        for task in doc.get("tasks", [])
        if task.get("groupId") == group_id and task.get("id") != exclude_id
    }
    if base not in used:
        return base[:MAX_TITLE]
    for index in range(2, 1000):
        suffix = f"（{_chinese_number(index)}）"
        candidate = base[: max(1, MAX_TITLE - len(suffix))] + suffix
        if candidate not in used:
            return candidate
    return base[:MAX_TITLE]


def backfill_task_names(doc: dict[str, Any]) -> int:
    """给历史任务补中文任务名，返回补了多少条。"""
    changed = 0
    for task in doc.get("tasks", []):
        if str(task.get("name") or "").strip():
            continue
        task["name"] = _unique_task_name(
            doc, str(task.get("groupId") or ""), str(task.get("title") or "未命名任务"),
            exclude_id=task.get("id"),
        )
        changed += 1
    return changed


def _task_refs(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    raise store.StoreError("supersedes 必须是任务 id 或数组", 400, "TASK_SUPERSEDES_INVALID")


def normalize_files(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise store.StoreError("files 必须是数组", 400, "TASK_FILES_INVALID")
    files: list[str] = []
    for raw in value:
        if not isinstance(raw, str):
            raise store.StoreError("files 里只能是字符串路径", 400, "TASK_FILES_INVALID")
        path = raw.strip().replace("\\", "/")
        while path.startswith("./"):
            path = path[2:]
        if not path:
            raise store.StoreError("files 里不能有空路径", 400, "TASK_FILES_INVALID")
        if ABS_PATH.match(path):
            raise store.StoreError(f"文件路径必须是仓库相对路径：{path}", 400, "TASK_FILES_ABSOLUTE")
        if path.endswith("/"):
            raise store.StoreError(f"文件路径不能以 / 结尾：{path}", 400, "TASK_FILES_INVALID")
        if any(ch in path for ch in "*?[]{}"):
            raise store.StoreError(f"文件认领必须精确到文件，不能用通配符：{path}", 400, "TASK_FILES_GLOB")
        parts = [part for part in path.split("/") if part]
        if not parts or ".." in parts:
            raise store.StoreError(f"文件路径不合法：{path}", 400, "TASK_FILES_INVALID")
        normalized = "/".join(parts)
        if normalized not in files:
            files.append(normalized)
    return files


def _clean_depends(value: Any, doc: dict[str, Any], group_id: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise store.StoreError("dependsOn 必须是数组", 400, "TASK_DEPENDS_INVALID")
    deps: list[str] = []
    for item in value:
        task = find_task(doc, str(item))
        if task.get("groupId") != group_id:
            raise store.StoreError("依赖任务必须属于同一个群", 400, "TASK_DEPENDS_INVALID")
        if task["id"] not in deps:
            deps.append(task["id"])
    return deps


def _clean_acceptance(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise store.StoreError("acceptance 必须是数组", 400, "TASK_ACCEPTANCE_INVALID")
    items: list[dict[str, Any]] = []
    for index, raw in enumerate(value):
        if isinstance(raw, str):
            raw = {"text": raw}
        if not isinstance(raw, dict):
            raise store.StoreError("验收项必须是对象或字符串", 400, "TASK_ACCEPTANCE_INVALID")
        text = str(raw.get("text") or "").strip()
        if not text:
            raise store.StoreError("验收项必须有 text", 400, "TASK_ACCEPTANCE_INVALID")
        kind = raw.get("type") or "manual"
        if kind not in ("auto", "manual"):
            raise store.StoreError("验收项 type 只能是 auto/manual", 400, "TASK_ACCEPTANCE_INVALID")
        items.append({
            "id": str(raw.get("id") or f"a{index + 1}"),
            "text": text,
            "type": kind,
            "check": str(raw.get("check") or "").strip(),
            "status": str(raw.get("status") or "pending"),
        })
    return items


def _clean_budget(value: Any) -> dict[str, int]:
    budget = {"requests": 40, "minutes": 60}
    if value is None:
        return budget
    if not isinstance(value, dict):
        raise store.StoreError("budget 必须是对象", 400, "TASK_BUDGET_INVALID")
    for key, default in (("requests", 40), ("minutes", 60)):
        if key in value:
            try:
                budget[key] = int(value[key])
            except (TypeError, ValueError) as exc:
                raise store.StoreError(f"budget.{key} 必须是整数", 400, "TASK_BUDGET_INVALID") from exc
        if budget[key] <= 0 or budget[key] > 10000:
            raise store.StoreError(f"budget.{key} 超出范围", 400, "TASK_BUDGET_INVALID")
    return budget


def _member(doc: dict[str, Any], group: dict[str, Any], role_id: str) -> bool:
    return any(member.get("role") == role_id for member in group.get("members", []))


def _clean_owner(doc: dict[str, Any], group: dict[str, Any], value: Any, kind: str) -> str | None:
    owner = str(value).strip() if isinstance(value, str) else ""
    if not owner:
        if kind == "implementation":
            raise store.StoreError("implementation 任务必须指定 owner", 400, "TASK_OWNER_REQUIRED")
        return None
    if owner in ("user", "cto"):
        raise store.StoreError("BOSS / CTO 不能作为任务执行人", 400, "TASK_OWNER_INVALID")
    if not store.is_role(doc, owner):
        raise store.StoreError(f"未知角色：{owner}", 400, "TASK_OWNER_INVALID")
    if not _member(doc, group, owner):
        raise store.StoreError(f"{owner} 不在这个群聊里", 400, "TASK_OWNER_NOT_IN_GROUP")
    return owner


def owners_of(ownership: dict[str, Any], path: str) -> list[str]:
    """文件归属：`dir/**` 或精确文件，取最长匹配。一个路径可以有多个归属人。"""
    best: list[str] = []
    best_len = -1
    normalized = path.replace("\\", "/")
    for pattern, raw in (ownership or {}).items():
        owners = [str(item) for item in raw] if isinstance(raw, list) else [str(raw)]
        if pattern.endswith("/**"):
            prefix = pattern[:-3]
            if normalized == prefix or normalized.startswith(prefix + "/"):
                if len(prefix) > best_len:
                    best, best_len = owners, len(prefix)
        elif normalized == pattern and len(pattern) > best_len:
            best, best_len = owners, len(pattern)
    return best


def owner_of(ownership: dict[str, Any], path: str) -> str | None:
    """第一个归属人（兼容旧调用）。"""
    owners = owners_of(ownership, path)
    return owners[0] if owners else None


def _team_rules(doc: dict[str, Any], task: dict[str, Any]) -> None:
    team_id = task.get("teamId")
    if not team_id:
        return
    team = next((item for item in doc.get("teams", []) if item.get("id") == team_id), None)
    if team is None:
        raise store.StoreError(f"团队不存在：{team_id}", 400, "TEAM_NOT_FOUND")
    if task.get("kind") == "implementation" and task.get("owner") == team.get("leadId"):
        raise store.StoreError("组长不写实现任务；请派给组员", 400, "TASK_LEAD_CANNOT_IMPLEMENT")
    if task.get("kind") not in ("implementation", "resolve"):
        return
    group = next((g for g in doc.get("groups", []) if g.get("id") == task.get("groupId")), None)
    if not group:
        return
    group_id = str(task.get("groupId"))
    owner = str(task.get("owner") or "")
    table = doc.setdefault("fileOwnership", {}).setdefault(group_id, {})
    workspace = str(group.get("workspace") or "")
    for raw_path in task.get("files") or []:
        path = store.normalize_owner_path(raw_path)
        if not path:
            continue
        current, pattern = store.owner_for_path(doc, group_id, path)
        if current:
            if current != owner:
                raise store.StoreError(
                    f"{path} 归 {current}（{pattern}），不能派给 {owner}；请 owner 授予或由 BOSS 裁决",
                    409, "FILE_OWNED_BY",
                )
            continue
        exists = False
        if workspace:
            try:
                exists = (Path(workspace) / path).exists()
            except OSError:
                exists = False
        if exists:
            # 同一目录下所有已有归属的同级文件都属于同一个 owner 时，
            # 允许沿用这个明确归属（典型：页面 XAML 与配套 .xaml.cs 后置文件）。
            # 目录归属混杂或没有同类文件时仍必须由 BOSS 裁定，不能猜。
            table_owner = {
                str((record or {}).get("owner") or "")
                for raw, record in table.items()
                if (store.normalize_owner_path(raw).rsplit("/", 1)[0]
                    if "/" in store.normalize_owner_path(raw) else "")
                == (path.rsplit("/", 1)[0] if "/" in path else "")
                and store.normalize_owner_path(raw) != path
                and "*" not in store.normalize_owner_path(raw)
            }
            table_owner.discard("")
            if table_owner == {owner}:
                table[path] = {
                    "owner": owner,
                    "createdBy": owner,
                    "at": store.now_iso(),
                    "source": "sibling-inherit",
                }
                continue
            # 老文件没有归属：按规则等 BOSS 分配，不自动认领。
            raise store.StoreError(
                f"文件没有归属：{path}；请 BOSS 分配归属后再派活",
                400, "TASK_FILE_UNOWNED",
            )
        # 新文件：归创建者/执行者，目录 owner 后续自动继承。
        table[path] = {
            "owner": owner,
            "createdBy": owner,
            "at": store.now_iso(),
            "source": "creator",
        }


def claim_conflicts(
    doc: dict[str, Any],
    group_id: str,
    files: list[str],
    exclude_task_id: str | None = None,
    owner: str | None = None,
) -> list[dict[str, str]]:
    """认领冲突。给了 owner 就只看同一个人的任务（worktree 模式下不同组员可以同时改同一文件）。"""
    conflicts: list[dict[str, str]] = []
    for task in doc.get("tasks", []):
        if task.get("id") == exclude_task_id:
            continue
        if task.get("groupId") != group_id:
            continue
        if owner is not None and task.get("owner") != owner:
            continue
        if task.get("kind") not in ("implementation", "resolve"):
            continue
        if task.get("claimsReleased") is True:
            continue
        if task.get("status") not in ACTIVE_CLAIM_STATUSES:
            continue
        released_files = set(task.get("claimsReleasedFiles") or [])
        for path in task.get("files", []):
            if path in released_files:
                continue
            if path in files:
                conflicts.append({"taskId": task["id"], "file": path})
    return conflicts


def _claim_is_stale(doc: dict[str, Any], task: dict[str, Any]) -> bool:
    """长期无运行、无排队、无更新的任务，其认领视为过期，可被新任务自动接管。"""
    if task.get("claimsReleased") is True:
        return False
    if task.get("status") not in ACTIVE_CLAIM_STATUSES:
        return False
    stamp = task.get("updatedAt") or task.get("createdAt")
    try:
        changed = datetime.fromisoformat(str(stamp))
        if changed.tzinfo is None:
            changed = changed.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - changed.astimezone(timezone.utc)).total_seconds()
    except (TypeError, ValueError):
        return False
    if age < CLAIM_LEASE_SECONDS:
        return False
    task_id = task.get("id")
    assign_id = task.get("assignMessageId")
    for item in doc.get("queue") or []:
        payload = item.get("payload") or {}
        if payload.get("taskId") == task_id or (assign_id and payload.get("source") == assign_id):
            return False
    for run in doc.get("runs") or []:
        if run.get("taskId") == task_id and run.get("status") == "running":
            return False
    return True


def _release_stale_claims(
    doc: dict[str, Any], group_id: str, files: list[str],
    exclude_task_id: str | None = None, path: str | Path | None = None,
) -> list[dict[str, Any]]:
    wanted = set(files)
    released: list[dict[str, Any]] = []
    for task in doc.get("tasks") or []:
        if task.get("groupId") != group_id or task.get("id") == exclude_task_id:
            continue
        active_claims = set(task.get("files") or []) - set(task.get("claimsReleasedFiles") or [])
        overlap = sorted(active_claims & wanted)
        if not overlap or not _claim_is_stale(doc, task):
            continue
        task["claimsReleased"] = True
        task["claimsReleasedBy"] = "system"
        task["claimsReleasedAt"] = now()
        task["claimsReleasedReason"] = "CLAIM_LEASE_EXPIRED"
        task["updatedAt"] = now()
        released.append({"taskId": task.get("id"), "files": overlap})
        if path is not None:
            store.append_audit(path, {
                "event": "task.claim_lease_expired", "group": group_id,
                "task": task.get("id"), "files": overlap,
                "leaseSeconds": CLAIM_LEASE_SECONDS,
            })
    return released


def _check_claims(
    doc: dict[str, Any], task: dict[str, Any], files: list[str],
    path: str | Path | None = None,
) -> None:
    group = next((item for item in doc.get("groups", []) if item.get("id") == task["groupId"]), None)
    # 任务级 worktree：每个任务独立工作树/分支，同一文件的并发改动交给合并/冲突链路处理。
    if (group or {}).get("worktreeMode") == "task":
        return
    # 共享工作树：谁都不能重复认领；worktree 模式：只有同一个人自己的任务会互相踩
    owner = task.get("owner") if (group or {}).get("worktreeMode") else None
    conflicts = claim_conflicts(doc, task["groupId"], files, task.get("id"), owner)
    if conflicts:
        _release_stale_claims(doc, task["groupId"], files, task.get("id"), path)
        conflicts = claim_conflicts(doc, task["groupId"], files, task.get("id"), owner)
    if conflicts:
        detail = "、".join(f"{item['file']}（{item['taskId']}）" for item in conflicts[:5])
        raise store.StoreError(
            f"这些文件已被其他任务认领：{detail}", 409, "TASK_FILE_CLAIMED"
        )


def _deps_done(doc: dict[str, Any], task: dict[str, Any]) -> bool:
    for dep_id in task.get("dependsOn", []):
        try:
            dep = find_task(doc, dep_id)
        except store.StoreError:
            return False
        if dep.get("status") != "done":
            return False
    return True


def create_task(path: str | str, payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise store.StoreError("任务必须是对象", 400, "TASK_INVALID")
    group_id = str(payload.get("groupId") or "").strip()
    if not group_id:
        raise store.StoreError("缺少 groupId", 400, "GROUP_ID_REQUIRED")
    kind = str(payload.get("kind") or "implementation").strip()
    if kind not in KINDS:
        raise store.StoreError(f"未知任务类型：{kind}", 400, "TASK_KIND_INVALID")
    title = _clean_title(payload.get("title"))
    priority = payload.get("priority", 2)
    try:
        priority = int(priority)
    except (TypeError, ValueError) as exc:
        raise store.StoreError("priority 必须是 0–3", 400, "TASK_PRIORITY_INVALID") from exc
    if priority not in (0, 1, 2, 3):
        raise store.StoreError("priority 必须是 0–3", 400, "TASK_PRIORITY_INVALID")
    files = normalize_files(payload.get("files"))
    if len(files) > MAX_FILES_PER_TASK:
        raise store.StoreError(
            f"单任务最多 {MAX_FILES_PER_TASK} 个文件（当前 {len(files)}），请拆分",
            400,
            "TASK_TOO_MANY_FILES",
        )
    if kind == "implementation" and not files and str(payload.get("status") or "queued") != "draft":
        raise store.StoreError("implementation 任务必须认领至少 1 个文件", 400, "TASK_FILES_REQUIRED")
    acceptance = _clean_acceptance(payload.get("acceptance"))
    budget = _clean_budget(payload.get("budget"))
    status = str(payload.get("status") or "queued")
    if status not in ("draft", "queued"):
        raise store.StoreError("新任务状态只能是 draft/queued", 400, "TASK_STATUS_INVALID")
    supersedes = _task_refs(payload.get("supersedes"))
    rework_of = str(payload.get("reworkOf") or "").strip() or None

    warnings: list[str] = []
    if len(files) > WARN_FILES_PER_TASK:
        warnings.append(
            f"文件数 {len(files)} 超过建议值 {WARN_FILES_PER_TASK}，diff 可能过大，建议拆分"
        )

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        group = store.find_group(doc, group_id)
        if kind in ("implementation", "resolve"):
            # 启用阶段工作流的项目：立项/需求/方案未评审归档前，禁止实现任务。
            governance.require_development_gate(doc, group_id)
        if kind == "implementation" and (group.get("lifecycle") or "active") == "recon":
            raise store.StoreError("项目还在 recon，先完成代码分析再派实现任务", 409, "PROJECT_RECON_REQUIRED")
        owner = _clean_owner(doc, group, payload.get("owner"), kind)
        parent_id = payload.get("parentId")
        if parent_id:
            parent = find_task(doc, str(parent_id))
            if parent.get("groupId") != group_id:
                raise store.StoreError("父任务必须属于同一个群", 400, "TASK_PARENT_INVALID")
        else:
            parent = None
        depends = _clean_depends(payload.get("dependsOn"), doc, group_id)
        lead_id = str(payload.get("leadId") or "").strip() or None
        if lead_id and not _member(doc, group, lead_id):
            raise store.StoreError(f"{lead_id} 不在这个群聊里", 400, "TASK_LEAD_INVALID")

        merge_policy = str(payload.get("mergePolicy") or "").strip()
        if merge_policy not in ("auto", "none"):
            if kind not in ("implementation", "resolve"):
                merge_policy = "none"
            elif owner in ("user", "cto", "pm", "qa", "hr", "dev-manager"):
                merge_policy = "none"
            else:
                merge_policy = "auto"

        used = {task.get("id") for task in doc.get("tasks", [])}
        n = 1
        while f"t-{n}" in used:
            n += 1
        task = {
            "id": f"t-{n}",
            "name": _unique_task_name(doc, group_id, title),
            "groupId": group_id,
            "teamId": str(payload.get("teamId") or "").strip() or None,
            "parentId": parent["id"] if parent else None,
            "kind": kind,
            "title": title,
            "description": str(payload.get("description") or "").strip(),
            "supersedes": supersedes or None,
            "reworkOf": rework_of,
            "owner": owner,
            "leadId": lead_id,
            "assignMessageId": str(payload.get("assignMessageId") or "").strip() or None,
            "status": status,
            "priority": priority,
            "mergePolicy": merge_policy,
            "claimsReleased": False,
            "mapVersion": str(payload.get("mapVersion") or "").strip() or None,
            "impact": payload.get("impact") if isinstance(payload.get("impact"), dict) else {},
            "files": files,
            "dependsOn": depends,
            "acceptance": acceptance,
            "evidence": [],
            "artifacts": [],
            "budget": budget,
            "attempts": 0,
            "rework": 0,
            "review": {"by": None, "decision": None, "comments": []},
            "merge": {"state": "none"},
            "pause": None,
            "meta": payload.get("meta") if isinstance(payload.get("meta"), dict) else {},
            "createdBy": str(payload.get("createdBy") or "user"),
            "createdAt": now(),
            "updatedAt": now(),
        }
        superseded_now: list[str] = []
        for old_id in supersedes:
            old = find_task(doc, old_id)
            if old.get("groupId") != group_id:
                raise store.StoreError("被替代的任务必须属于同一个群", 400, "TASK_SUPERSEDES_INVALID")
            active_claims = set(old.get("files") or []) - set(old.get("claimsReleasedFiles") or [])
            if old.get("claimsReleased") is True:
                active_claims = set()
            missing = sorted(active_claims - set(files))
            if missing:
                raise store.StoreError(
                    "新任务没有覆盖旧任务的全部认领文件，不能自动替代："
                    + "、".join(missing[:8]),
                    409, "TASK_SUPERSEDE_INCOMPLETE",
                )
            if old.get("status") not in TERMINAL:
                old["status"] = "superseded"
                old["supersededBy"] = task["id"]
                old["supersededAt"] = now()
                old["claimsReleased"] = True
                old["claimsReleasedBy"] = "system"
                old["claimsReleasedAt"] = now()
                old["claimsReleasedReason"] = "superseded"
                old["finishedAt"] = now()
                old["updatedAt"] = now()
                superseded_now.append(str(old.get("id")))
        task["supersedes"] = supersedes or None
        task["supersededTasks"] = superseded_now or None
        _team_rules(doc, task)
        if status != "draft" and kind in ("implementation", "resolve"):
            _check_claims(doc, task, files, path)
        doc.setdefault("tasks", []).append(task)
        store.append_audit(path, {
            "event": "task.create", "task": task["id"], "group": group_id,
            "kind": kind, "owner": owner, "files": len(files),
            "supersedes": supersedes or [],
        })
        return {"task": task_view(task), "warnings": warnings}

    return store.mutate(path, fn)


def update_task(path: str | str, task_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(patch, dict):
        raise store.StoreError("patch 必须是对象", 400, "TASK_INVALID")

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        task = find_task(doc, task_id)
        group = store.find_group(doc, task["groupId"])
        before = task.get("status")
        warnings: list[str] = []

        if "title" in patch:
            task["title"] = _clean_title(patch["title"])
            task["name"] = _unique_task_name(
                doc, task["groupId"], task["title"], exclude_id=task["id"]
            )
        if "description" in patch:
            task["description"] = str(patch.get("description") or "").strip()
        if "mergePolicy" in patch:
            value = str(patch.get("mergePolicy") or "").strip()
            if value not in ("auto", "none"):
                raise store.StoreError("mergePolicy 只能是 auto / none", 400, "TASK_MERGE_POLICY_INVALID")
            task["mergePolicy"] = value
        if "claimsReleased" in patch:
            task["claimsReleased"] = bool(patch.get("claimsReleased"))
            if task["claimsReleased"]:
                task["claimsReleasedBy"] = str(patch.get("by") or "lead")
                task["claimsReleasedAt"] = now()
        if "priority" in patch:
            try:
                priority = int(patch["priority"])
            except (TypeError, ValueError) as exc:
                raise store.StoreError("priority 必须是 0–3", 400, "TASK_PRIORITY_INVALID") from exc
            if priority not in (0, 1, 2, 3):
                raise store.StoreError("priority 必须是 0–3", 400, "TASK_PRIORITY_INVALID")
            task["priority"] = priority
        if "owner" in patch:
            task["owner"] = _clean_owner(doc, group, patch.get("owner"), task["kind"])
        if "leadId" in patch:
            lead_id = str(patch.get("leadId") or "").strip() or None
            if lead_id and not _member(doc, group, lead_id):
                raise store.StoreError(f"{lead_id} 不在这个群聊里", 400, "TASK_LEAD_INVALID")
            task["leadId"] = lead_id
        if "assignMessageId" in patch:
            task["assignMessageId"] = str(patch.get("assignMessageId") or "").strip() or None
        if "files" in patch:
            files = normalize_files(patch.get("files"))
            if len(files) > MAX_FILES_PER_TASK:
                raise store.StoreError(
                    f"单任务最多 {MAX_FILES_PER_TASK} 个文件（当前 {len(files)}），请拆分",
                    400,
                    "TASK_TOO_MANY_FILES",
                )
            if task["kind"] == "implementation" and not files:
                raise store.StoreError("implementation 任务必须认领至少 1 个文件", 400, "TASK_FILES_REQUIRED")
            if len(files) > WARN_FILES_PER_TASK:
                warnings.append(f"文件数 {len(files)} 超过建议值 {WARN_FILES_PER_TASK}")
            task["files"] = files
        if "dependsOn" in patch:
            task["dependsOn"] = _clean_depends(patch.get("dependsOn"), doc, task["groupId"])
        if "acceptance" in patch:
            task["acceptance"] = _clean_acceptance(patch.get("acceptance"))
        if "budget" in patch:
            task["budget"] = _clean_budget(patch.get("budget"))
        if "teamId" in patch:
            task["teamId"] = str(patch.get("teamId") or "").strip() or None
        if "mapVersion" in patch:
            task["mapVersion"] = str(patch.get("mapVersion") or "").strip() or None
        if "impact" in patch and isinstance(patch.get("impact"), dict):
            task["impact"] = patch["impact"]
        if "review" in patch and isinstance(patch.get("review"), dict):
            task["review"] = {**task.get("review", {}), **patch["review"]}
        if "merge" in patch and isinstance(patch.get("merge"), dict):
            task["merge"] = {**task.get("merge", {}), **patch["merge"]}
        if "pause" in patch:
            task["pause"] = patch.get("pause") if isinstance(patch.get("pause"), dict) else None
        if "meta" in patch and isinstance(patch.get("meta"), dict):
            task["meta"] = {**(task.get("meta") or {}), **patch["meta"]}

        if "status" in patch:
            target = str(patch.get("status") or "").strip()
            if target not in STATUSES:
                raise store.StoreError(f"未知状态：{target}", 400, "TASK_STATUS_INVALID")
            if target != before:
                raw_actor = str(patch.get("by") or "user").strip() or "user"
                # 操作者分三类：user（BOSS）/ system（运行保护自动动作）/ role（其他角色）。
                # suspended 是业务裁决，只有 BOSS 可以设置；paused 是运行保护/临时暂停，
                # 系统可自动设置、BOSS 可手动设置，其他角色不能直接改状态。
                actor = (
                    "system" if raw_actor.lower() == "system"
                    else "user" if raw_actor.lower() in ("user", "boss")
                    else "role"
                )
                if target == "suspended" and actor != "user":
                    raise store.StoreError(
                        "只有 BOSS 可以直接挂起任务；请按计划继续完成任务，"
                        "确有阻塞请用 BLOCKED 说明卡点，或申请挂起由 BOSS 决定",
                        403, "TASK_SUSPEND_BOSS_ONLY",
                    )
                if target == "paused" and actor == "role":
                    raise store.StoreError(
                        "角色不能直接暂停任务；运行保护由系统自动暂停，或由 BOSS 手动暂停。"
                        "请按计划完成任务，确有阻塞请用 BLOCKED 说明卡点",
                        403, "TASK_PAUSE_SYSTEM_ONLY",
                    )
                if before == "suspended" and actor == "role":
                    raise store.StoreError(
                        "已挂起的任务只有 BOSS 可以恢复执行",
                        403, "TASK_SUSPEND_BOSS_ONLY",
                    )
                allowed = TRANSITIONS.get(before, set())
                if target not in allowed:
                    raise store.StoreError(
                        f"任务不能从 {before} 直接变成 {target}", 409, "TASK_TRANSITION_INVALID"
                    )
                if target == "running" and not _deps_done(doc, task):
                    raise store.StoreError("依赖任务还没完成", 409, "TASK_DEPENDENCY_BLOCKED")
                if target == "running" and task["kind"] == "implementation" and (
                    group.get("lifecycle") or "active"
                ) == "recon":
                    raise store.StoreError(
                        "项目还在 recon，先完成代码分析再开工", 409, "PROJECT_RECON_REQUIRED"
                    )
                if target in ("queued", "running", "review", "qa", "merge") and task["kind"] in ("implementation", "resolve"):
                    _check_claims(doc, task, task["files"], path)
                task["status"] = target
                if target == "running":
                    task.setdefault("startedAt", now())
                    task["pause"] = None
                if target in TERMINAL:
                    task["finishedAt"] = now()
                    task["claimsReleased"] = True
                    task["claimsReleasedBy"] = str(patch.get("by") or "system")
                    task["claimsReleasedAt"] = now()
                    task["claimsReleasedReason"] = target
                    if target == "superseded":
                        task["supersededAt"] = now()
                    if target == "suspended":
                        task["suspendedAt"] = now()
                        task["suspendedBy"] = str(patch.get("by") or "user")
                        task["suspendedReason"] = str(
                            patch.get("reason") or "BOSS 决定挂起"
                        )[:500]
                if target == "failed":
                    task["finishedAt"] = now()

        task["updatedAt"] = now()
        _team_rules(doc, task)
        if task["kind"] in ("implementation", "resolve") and task["status"] in ACTIVE_CLAIM_STATUSES:
            _check_claims(doc, task, task["files"], path)
        store.append_audit(path, {
            "event": "task.update", "task": task["id"], "group": task["groupId"],
            "from": before, "to": task["status"], "by": str(patch.get("by") or "user"),
        })
        return {"task": task_view(task), "warnings": warnings}

    return store.mutate(path, fn)


def release_claims(
    path: str | str, task_id: str, by: str = "dev-manager", note: str = "",
    files: list[str] | None = None,
) -> dict[str, Any]:
    """释放任务的文件认领；不改变任务状态。

    - 不传 files：释放整张任务的全部认领（保留历史兼容）。
    - 传 files：只释放指定文件的认领，其他文件仍保留。
    """
    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        task = find_task(doc, task_id)
        released_paths: list[str] = []
        if files is None:
            task["claimsReleased"] = True
            released_paths = list(task.get("files") or [])
        else:
            claimed = {store.normalize_owner_path(item) for item in task.get("files") or []}
            wanted = {store.normalize_owner_path(item) for item in files if str(item).strip()}
            missing = sorted(wanted - claimed)
            if missing:
                raise store.StoreError(
                    "这些文件不在该任务的认领范围内：" + "、".join(missing),
                    400, "TASK_CLAIM_RELEASE_INVALID",
                )
            existing = list(task.get("claimsReleasedFiles") or [])
            for item in sorted(wanted):
                if item not in existing:
                    existing.append(item)
            task["claimsReleasedFiles"] = existing
            released_paths = sorted(wanted)
        task["claimsReleasedBy"] = str(by)
        task["claimsReleasedAt"] = now()
        task["updatedAt"] = now()
        store.append_audit(path, {
            "event": "task.claims_release", "task": task_id,
            "group": task.get("groupId"), "by": str(by), "note": str(note)[:300],
            "files": released_paths,
        })
        return {"task": task_view(task)}

    return store.mutate(path, fn)


def supersede_task(
    path: str | Path, task_id: str, by: str = "user",
    superseded_by: str | None = None, note: str = "",
) -> dict[str, Any]:
    """把旧任务标记为已替代并释放认领（不删历史，不再参与巡检）。"""
    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        task = find_task(doc, task_id)
        if task.get("status") not in TERMINAL:
            task["status"] = "superseded"
            task["finishedAt"] = now()
            task["supersededAt"] = now()
        task["supersededBy"] = superseded_by or task.get("supersededBy")
        task["supersededNote"] = str(note)[:300]
        task["claimsReleased"] = True
        task["claimsReleasedBy"] = str(by)
        task["claimsReleasedAt"] = now()
        task["claimsReleasedReason"] = "superseded"
        task["updatedAt"] = now()
        store.append_audit(path, {
            "event": "task.superseded", "task": task_id, "group": task.get("groupId"),
            "by": str(by), "supersededBy": task.get("supersededBy"), "note": str(note)[:300],
        })
        return {"task": task_view(task)}

    return store.mutate(path, fn)


def finish_analysis(path: str | str, task_id: str, note: str = "") -> dict[str, Any]:
    """分析/规划任务完成：直接 done（不走 review/qa/merge）。"""

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        task = find_task(doc, task_id)
        if task.get("kind") not in ("analysis",):
            raise store.StoreError("只有 analysis 任务可以走这个完成入口", 400, "TASK_KIND_INVALID")
        if task.get("status") not in ("running", "review", "queued"):
            raise store.StoreError("分析任务当前状态不能完成", 409, "TASK_TRANSITION_INVALID")
        task["status"] = "done"
        task["finishedAt"] = now()
        task["updatedAt"] = now()
        if note:
            task["note"] = str(note)[:500]
        store.append_audit(path, {"event": "task.analysis.done", "task": task_id})
        return {"task": task_view(task)}

    return store.mutate(path, fn)


def review_task(
    path: str | str,
    task_id: str,
    decision: str,
    comments: list[str] | None = None,
    by: str = "lead",
) -> dict[str, Any]:
    decision = str(decision or "").strip()
    if decision not in ("pass", "changes"):
        raise store.StoreError("评审结论只能是 pass/changes", 400, "REVIEW_DECISION_INVALID")

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        task = find_task(doc, task_id)
        if task.get("status") != "review":
            raise store.StoreError("任务不在评审阶段", 409, "REVIEW_NOT_READY")
        if task.get("teamId"):
            team = next((item for item in doc.get("teams", []) if item.get("id") == task["teamId"]), None)
            if team and by not in (team.get("leadId"), "cto", task.get("leadId")):
                raise store.StoreError("只有组长、派活人或 CTO 能评审", 403, "REVIEW_NOT_LEAD")
        clean_comments = [str(item)[:500] for item in (comments or []) if str(item).strip()]
        task["review"] = {
            "by": by,
            "decision": decision,
            "comments": clean_comments,
            "at": now(),
        }
        if decision == "pass":
            task["status"] = "qa"
        else:
            task["status"] = "running"
            task["rework"] = int(task.get("rework") or 0) + 1
        task["updatedAt"] = now()
        store.append_audit(path, {
            "event": "task.review", "task": task["id"], "decision": decision,
            "by": by, "rework": task.get("rework", 0),
        })
        return {"task": task_view(task)}

    return store.mutate(path, fn)


def task_view(task: dict[str, Any]) -> dict[str, Any]:
    return {
        **task,
        "name": task.get("name") or task.get("title") or task.get("id"),
        "fileCount": len(task.get("files") or []),
        "evidenceCount": len(task.get("evidence") or []) + len(task.get("artifacts") or []),
        "acceptance": [
            {**item, "done": item.get("status") in ("pass", "done")}
            for item in task.get("acceptance") or []
        ],
    }


def list_tasks(
    doc: dict[str, Any],
    group_id: str | None = None,
    status: str | None = None,
    owner: str | None = None,
) -> list[dict[str, Any]]:
    rows = []
    for task in doc.get("tasks", []):
        if group_id and task.get("groupId") != group_id:
            continue
        if status and task.get("status") != status:
            continue
        if owner and task.get("owner") != owner:
            continue
        rows.append(task_view(task))
    rows.sort(key=lambda item: (item.get("priority", 2), item.get("createdAt") or ""))
    return rows
