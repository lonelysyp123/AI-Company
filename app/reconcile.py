"""任务收口对账：按交付/评审/验收/合并事实自动统一任务状态。

只做能由现成记录证明的收口；没有证据的任务不猜测、不自动取消。
"""

from __future__ import annotations

import copy
import re
from pathlib import Path
from typing import Any

import status
import store
import tasks


def _closed(task: dict[str, Any]) -> bool:
    return task.get("status") in tasks.TERMINAL


def _empty_merge(task: dict[str, Any]) -> bool:
    merge = task.get("merge") or {}
    if merge.get("state") == "merged":
        return True
    if merge.get("state") == "failed":
        return "没有产生任何改动" in str(merge.get("error") or "")
    return False


def _should_auto_done(task: dict[str, Any]) -> bool:
    if _closed(task):
        return False
    if task.get("pause"):
        return False
    review = task.get("review") or {}
    qa = task.get("qa") or {}
    if review.get("decision") != "pass" or qa.get("decision") != "pass":
        return False
    if task.get("mergePolicy") == "none":
        return True
    if task.get("kind") not in ("implementation", "resolve"):
        return True
    return _empty_merge(task)


def reconcile_in_doc(doc: dict[str, Any]) -> dict[str, Any]:
    done_ids: list[str] = []
    groups_changed: set[str] = set()
    for task in doc.get("tasks") or []:
        if not _should_auto_done(task):
            continue
        task["status"] = "done"
        task["finishedAt"] = task.get("finishedAt") or store.now_iso()
        task["closedAt"] = store.now_iso()
        task["closureReason"] = "merged_and_qa_pass"
        task["claimsReleased"] = True
        task["claimsReleasedBy"] = "system"
        task["claimsReleasedAt"] = store.now_iso()
        task["claimsReleasedReason"] = "auto-done"
        merge = task.setdefault("merge", {})
        if merge.get("state") == "failed" and _empty_merge(task):
            merge["state"] = "merged"
            merge["reconciled"] = "内容已在基线，按已合并收口"
        task["updatedAt"] = store.now_iso()
        done_ids.append(str(task.get("id")))
        groups_changed.add(str(task.get("groupId")))

    closed_ids = {
        str(task.get("id"))
        for task in doc.get("tasks") or []
        if task.get("status") in tasks.TERMINAL
    }
    # 清理指向已收口任务的待执行项
    queue_before = len(doc.get("queue") or [])
    if queue_before:
        doc["queue"] = [
            item for item in doc.get("queue") or []
            if str((item.get("payload") or {}).get("taskId") or "") not in closed_ids
        ]
    removed_queue = queue_before - len(doc.get("queue") or [])

    # 如果成员还挂着指向已收口任务的 blocked 状态，恢复为空闲
    unblocked: list[str] = []
    for group in doc.get("groups") or []:
        for member in group.get("members") or []:
            if member.get("state") != "blocked":
                continue
            text = str(member.get("currentTask") or "")
            refs = set(re.findall(r"t-\d+", text))
            if refs & closed_ids:
                member["state"] = "idle"
                member["currentTask"] = None
                member["note"] = None
                unblocked.append(f"{group.get('id')}:{member.get('role')}")
                groups_changed.add(str(group.get("id")))

    return {
        "done": done_ids,
        "empty_merge_fixed": done_ids,
        "removed_queue": removed_queue,
        "unblocked": unblocked,
        "groups": sorted(groups_changed),
    }


def reconcile(path: str | Path) -> dict[str, Any]:
    doc = store.load(path)
    probe = copy.deepcopy(doc)
    preview = reconcile_in_doc(probe)
    if not (preview["done"] or preview["removed_queue"] or preview["unblocked"]):
        return preview

    def fn(fresh: dict[str, Any]) -> dict[str, Any]:
        return reconcile_in_doc(fresh)

    result = store.mutate(path, fn)
    for gid in result.get("groups") or []:
        try:
            fresh = store.load(path)
            group = store.find_group(fresh, gid)
            workspace = str(group.get("workspace") or "")
            if workspace:
                status.refresh(workspace, fresh, gid)
        except Exception:
            pass
    try:
        if result.get("done"):
            store.append_audit(path, {
                "event": "task.reconcile_done", "tasks": result["done"],
            })
        if result.get("removed_queue"):
            store.append_audit(path, {
                "event": "task.reconcile_queue_cleanup",
                "count": result["removed_queue"],
            })
        if result.get("unblocked"):
            store.append_audit(path, {
                "event": "member.reconcile_unblock", "members": result["unblocked"],
            })
    except Exception:
        pass
    return result
