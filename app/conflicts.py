"""M5.6 方案 B：冲突上报、BOSS 授权、组长解冲突、阈值暂停与复核。"""

from __future__ import annotations

import difflib
import shutil
import time
from pathlib import Path
from typing import Any

import evidence
import guardrails
import store
import tasks
import worktrees

AUTH_TTL = 15 * 60


def _snapshot_dir(data_path: str | str, task_id: str) -> Path:
    return Path(data_path).parent / "conflict-snapshots" / task_id


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def _diff(old: str, new: str) -> tuple[int, int]:
    added = removed = 0
    for line in difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm=""):
        if line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    return added, removed


def report(
    path: str | str,
    task_id: str,
    files: list[str],
    summary: str = "",
    by: str = "lead",
) -> dict[str, Any]:
    clean_files = tasks.normalize_files(files)

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        task = tasks.find_task(doc, task_id)
        if task.get("status") not in ("merge", "conflict"):
            raise store.StoreError("只有合并阶段才能上报冲突", 409, "CONFLICT_NOT_READY")
        if task.get("teamId"):
            team = next(
                (item for item in doc.get("teams", []) if item.get("id") == task["teamId"]), None
            )
            if team and by not in (team.get("leadId"), "cto"):
                raise store.StoreError("只有组长或 CTO 能上报冲突", 403, "CONFLICT_NOT_LEAD")
        claimed = set(task.get("files") or [])
        outside = [item for item in clean_files if item not in claimed]
        if outside or not clean_files:
            raise store.StoreError(
                "冲突文件必须在任务认领范围内：" + "、".join(outside or clean_files),
                400,
                "CONFLICT_FILES_INVALID",
            )
        task["status"] = "conflict"
        task["merge"] = {**(task.get("merge") or {}), "state": "conflict"}
        task["conflict"] = {
            "state": "reported",
            "files": clean_files,
            "summary": str(summary or "")[:1000],
            "reportedBy": by,
            "reportedAt": store.now_iso(),
        }
        task["updatedAt"] = store.now_iso()
        store.append_audit(path, {
            "event": "conflict.report", "task": task_id, "files": len(clean_files),
        })
        return {"task": tasks.task_view(task), "conflict": task["conflict"]}

    return store.mutate(path, fn)


def authorize(
    path: str | str,
    task_id: str,
    approve: bool,
    note: str = "",
) -> dict[str, Any]:
    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        task = tasks.find_task(doc, task_id)
        conflict = task.get("conflict") or {}
        if task.get("status") != "conflict" or conflict.get("state") != "reported":
            raise store.StoreError("没有待授权的冲突", 409, "CONFLICT_NOT_REPORTED")
        if not approve:
            if (task.get("merge") or {}).get("state") == "conflict":
                # 方案 B：这次合并的 cherry-pick 还停在半路，拒绝授权就把它撤掉，主工作区恢复干净
                group = store.find_group(doc, task["groupId"])
                worktrees.cherry_pick_abort(str(group.get("workspace") or ""))
            task["status"] = "running"
            task["rework"] = int(task.get("rework") or 0) + 1
            task["conflict"] = {**conflict, "state": "rejected", "note": note[:500]}
            task["merge"] = {**(task.get("merge") or {}), "state": "rejected"}
            task["updatedAt"] = store.now_iso()
            store.append_audit(path, {"event": "conflict.reject", "task": task_id})
            return {"task": tasks.task_view(task)}

        group = store.find_group(doc, task["groupId"])
        workspace = Path(str(group.get("workspace") or ""))
        if not workspace.is_dir():
            raise store.StoreError("工作区不存在，无法建立解冲突基线", 400, "WORKSPACE_MISSING")
        snapshot = _snapshot_dir(path, task_id)
        if snapshot.exists():
            shutil.rmtree(snapshot, ignore_errors=True)
        for rel in conflict.get("files") or []:
            source = workspace / rel
            if not source.is_file():
                continue
            target = snapshot / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        task["conflict"] = {
            **conflict,
            "state": "authorized",
            "authorizedBy": "user",
            "authorizedAt": store.now_iso(),
            "authorizedAtTs": time.time(),
            "expiresAt": time.time() + AUTH_TTL,
            "snapshot": str(snapshot),
            "note": note[:500],
        }
        task["updatedAt"] = store.now_iso()
        store.append_audit(path, {
            "event": "conflict.authorize", "task": task_id,
            "files": len(conflict.get("files") or []),
        })
        return {"task": tasks.task_view(task), "expiresIn": AUTH_TTL}

    return store.mutate(path, fn)


def measure(
    snapshot: Path, workspace: Path, files: list[str], authorized_ts: float
) -> dict[str, Any]:
    added = removed = 0
    changed = 0
    for rel in files:
        old = _read(snapshot / rel)
        new = _read(workspace / rel)
        file_added, file_removed = _diff(old, new)
        if file_added or file_removed:
            changed += 1
        added += file_added
        removed += file_removed
    return {
        "lines": added + removed,
        "files": changed,
        "minutes": round(max(0.0, (time.time() - authorized_ts) / 60), 1),
    }


def submit(
    path: str | str,
    task_id: str,
    summary: str = "",
    by: str = "lead",
) -> dict[str, Any]:
    doc = store.load(path)
    task = tasks.find_task(doc, task_id)
    conflict = task.get("conflict") or {}
    if task.get("status") != "conflict" or conflict.get("state") != "authorized":
        raise store.StoreError("冲突还没有被授权解决", 409, "CONFLICT_NOT_AUTHORIZED")
    if float(conflict.get("expiresAt") or 0) < time.time():
        raise store.StoreError("解冲突授权已过期，请重新授权", 409, "CONFLICT_AUTH_EXPIRED")
    group = store.find_group(doc, task["groupId"])
    workspace = Path(str(group.get("workspace") or ""))
    snapshot = Path(str(conflict.get("snapshot") or ""))
    actual = measure(snapshot, workspace, conflict.get("files") or [], float(conflict.get("authorizedAtTs") or conflict.get("expiresAt") - AUTH_TTL))
    guardrails.record_sample(path, "conflict.resolve.maxDiff", actual)
    check = guardrails.check(doc, "conflict.resolve.maxDiff", actual)

    if check["triggered"]:
        pause = guardrails.pause_payload(doc, "conflict.resolve.maxDiff", actual)
        pause["context"] = "conflict"

        def pause_fn(doc2: dict[str, Any]) -> dict[str, Any]:
            current = tasks.find_task(doc2, task_id)
            current["status"] = "paused"
            current["pause"] = pause
            current["conflict"] = {**(current.get("conflict") or {}), "state": "guardrail"}
            current["updatedAt"] = store.now_iso()
            store.append_audit(path, {
                "event": "guardrail.pause", "task": task_id,
                "guardrail": "conflict.resolve.maxDiff", "actual": actual,
            })
            return {"task": tasks.task_view(current), "paused": True,
                    "guardrail": check, "pause": pause}

        return store.mutate(path, pause_fn)

    merge_state = task.get("merge") or {}
    resolved_sha = None
    if merge_state.get("state") == "conflict":
        # 方案 B：组长已在主工作区解完冲突，把这次 cherry-pick 走完（提交到基线）
        result = worktrees.cherry_pick_continue(str(workspace), list(conflict.get("files") or []))
        if not result["ok"]:
            raise store.StoreError(
                "还有冲突没解完：" + "、".join(result["conflicts"]), 409, "CONFLICT_UNRESOLVED"
            )
        resolved_sha = result["sha"]

    def done(doc2: dict[str, Any]) -> dict[str, Any]:
        current = tasks.find_task(doc2, task_id)
        current["status"] = "review"
        current["review"] = {"by": None, "decision": None, "comments": []}
        current["conflict"] = {
            **(current.get("conflict") or {}),
            "state": "resolved",
            "resolvedBy": by,
            "resolvedAt": store.now_iso(),
            "summary": str(summary or "")[:1000],
            "actual": actual,
        }
        current["pause"] = None
        if resolved_sha:
            current["merge"] = {
                **(current.get("merge") or {}),
                "state": "resolved", "sha": resolved_sha,
            }
        current["updatedAt"] = store.now_iso()
        store.append_audit(path, {
            "event": "conflict.resolve", "task": task_id, "actual": actual,
        })
        return {"task": tasks.task_view(current), "paused": False, "actual": actual}

    result = store.mutate(path, done)
    try:
        evidence.add_evidence(path, task_id, [{
            "type": "diff",
            "summary": f"解冲突 +{actual['lines']} 行 / {actual['files']} 文件",
            "command": f"conflict resolve {task_id}",
            "exitCode": 0,
            "source": "machine",
        }], produced_by=by, source="machine")
        result["task"] = tasks.task_view(tasks.find_task(store.load(path), task_id))
    except store.StoreError:
        pass
    shutil.rmtree(snapshot, ignore_errors=True)
    return result
