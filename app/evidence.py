"""M5.4 证据包与 QA 闸门。

证据分两类：
- machine：编排器采集（命令、exit code、测试输出、diff）
- agent：角色自己声明（需 QA 核验）
QA pass 至少要有 1 条 machine 证据，否则拒绝。
"""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from typing import Any

import store
import tasks
import worktrees

EVIDENCE_TYPES = ("command", "test", "diff", "screenshot", "log", "file", "note")
SOURCE_TYPES = ("machine", "agent")


def _next_id(doc: dict[str, Any]) -> str:
    used = {
        item.get("id")
        for task in doc.get("tasks", [])
        for item in (task.get("evidence") or [])
    }
    n = 1
    while f"e-{n}" in used:
        n += 1
    return f"e-{n}"


def _clean_item(raw: Any, produced_by: str, source: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise store.StoreError("证据必须是对象", 400, "EVIDENCE_INVALID")
    kind = str(raw.get("type") or "note").strip()
    if kind not in EVIDENCE_TYPES:
        raise store.StoreError(f"未知证据类型：{kind}", 400, "EVIDENCE_TYPE_INVALID")
    command = str(raw.get("command") or "").strip()[:2000]
    summary = str(raw.get("summary") or "").strip()[:4000]
    path = str(raw.get("path") or "").strip()[:500]
    if not command and not summary and not path:
        raise store.StoreError("证据至少要有 command/summary/path 之一", 400, "EVIDENCE_EMPTY")
    exit_code = raw.get("exitCode")
    if exit_code is not None:
        try:
            exit_code = int(exit_code)
        except (TypeError, ValueError) as exc:
            raise store.StoreError("exitCode 必须是整数", 400, "EVIDENCE_INVALID") from exc
    item = {
        "id": None,
        "type": kind,
        "command": command,
        "exitCode": exit_code,
        "summary": summary,
        "path": path,
        "sha256": str(raw.get("sha256") or "").strip() or None,
        "source": source if source in SOURCE_TYPES else "agent",
        "producedBy": produced_by,
        "at": store.now_iso(),
    }
    if item["path"]:
        digest = hashlib.sha256(item["path"].encode("utf-8")).hexdigest()[:16]
        item["sha256"] = item["sha256"] or f"path:{digest}"
    return item


def add_evidence(
    path: str | str,
    task_id: str,
    items: list[Any],
    produced_by: str = "agent",
    source: str = "agent",
) -> dict[str, Any]:
    if not isinstance(items, list):
        items = [items]

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        task = tasks.find_task(doc, task_id)
        if task.get("status") in ("done", "cancelled"):
            raise store.StoreError("任务已结束，不能再加证据", 409, "TASK_TERMINAL")
        clean = [_clean_item(raw, produced_by, source) for raw in items]
        for item in clean:
            item["id"] = _next_id(doc)
            task.setdefault("evidence", []).append(item)
        task["updatedAt"] = store.now_iso()
        store.append_audit(path, {
            "event": "task.evidence", "task": task_id, "count": len(clean),
            "source": source, "by": produced_by,
        })
        return {"task": tasks.task_view(task), "added": clean}

    return store.mutate(path, fn)


def capture_run(
    path: str | str,
    task_id: str,
    tool_calls: list[dict[str, Any]],
    produced_by: str,
) -> dict[str, Any] | None:
    """把一次角色运行里的命令采集为 machine 证据。"""
    if not tool_calls:
        return None
    items = []
    for call in tool_calls[:20]:
        command = str(call.get("command") or "").strip()[:2000]
        if not command:
            continue
        status = str(call.get("status") or "completed")
        items.append({
            "type": "command",
            "command": command,
            "exitCode": 0 if status in ("completed", "success", "ok") else 1,
            "summary": f"{call.get('tool') or 'shell'} · {status} · "
                       + str(call.get("result") or "")[-500:],
            "source": "machine",
        })
    if not items:
        return None
    try:
        return add_evidence(path, task_id, items, produced_by=produced_by, source="machine")
    except store.StoreError:
        return None


def run_auto_checks(path: str | str, task_id: str) -> dict[str, Any]:
    doc = store.load(path)
    task = tasks.find_task(doc, task_id)
    group = store.find_group(doc, task["groupId"])
    workspace = str(group.get("workspace") or "")
    if not workspace or not Path(workspace).is_dir():
        raise store.StoreError("工作区不存在，无法跑自动检查", 400, "WORKSPACE_MISSING")
    # 方案 B：在任务 owner 的 worktree 上跑，检查到的才是这次改动
    branch = task.get("branch") or {}
    candidate_role = branch.get("role") or (
        task.get("owner") if group.get("worktreeMode") else None
    )
    candidate = (
        Path(str(branch.get("path")))
        if branch.get("path")
        else (worktrees.worktree_path(workspace, candidate_role) if candidate_role else None)
    )
    if candidate is not None:
        if candidate.is_dir():
            workspace = str(candidate)
    checks = [
        item for item in (task.get("acceptance") or [])
        if item.get("type") == "auto" and str(item.get("check") or "").strip()
    ]
    if not checks:
        raise store.StoreError("没有配置自动检查（acceptance.type=auto）", 400, "NO_AUTO_CHECKS")

    results = []
    for item in checks:
        command = str(item["check"])
        try:
            proc = subprocess.run(
                command,
                cwd=workspace,
                shell=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
            )
            exit_code = proc.returncode
            output = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
        except subprocess.TimeoutExpired:
            exit_code = 124
            output = "自动检查超时（180s）"
        except OSError as exc:
            exit_code = 127
            output = f"无法执行：{exc}"
        results.append({
            "acceptanceId": item.get("id"),
            "command": command,
            "exitCode": exit_code,
            "output": output[-3000:],
            "pass": exit_code == 0,
        })

    def fn(doc2: dict[str, Any]) -> dict[str, Any]:
        current = tasks.find_task(doc2, task_id)
        items = []
        for result in results:
            item = _clean_item({
                "type": "test",
                "command": result["command"],
                "exitCode": result["exitCode"],
                "summary": result["output"][-1500:],
                "source": "machine",
            }, produced_by="auto-check", source="machine")
            item["id"] = _next_id(doc2)
            current.setdefault("evidence", []).append(item)
            items.append(item)
            for acceptance in current.get("acceptance", []):
                if acceptance.get("id") == result["acceptanceId"]:
                    acceptance["status"] = "pass" if result["pass"] else "fail"
        current["updatedAt"] = store.now_iso()
        store.append_audit(path, {
            "event": "task.autocheck", "task": task_id, "checks": len(items),
            "passed": sum(1 for r in results if r["pass"]),
        })
        return {"task": tasks.task_view(current), "results": results, "evidence": items}

    return store.mutate(path, fn)


def qa_decide(
    path: str | str,
    task_id: str,
    decision: str,
    comments: list[str] | None = None,
    by: str = "qa",
) -> dict[str, Any]:
    decision = str(decision or "").strip()
    if decision not in ("pass", "fail"):
        raise store.StoreError("QA 结论只能是 pass/fail", 400, "QA_DECISION_INVALID")
    by = str(by or "qa").strip()

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        if not store.is_role(doc, by):
            raise store.StoreError(f"未知角色：{by}", 400, "QA_NOT_QA")
        if by not in ("qa", "cto"):
            raise store.StoreError("只有 QA 或 CTO 能做验收", 403, "QA_NOT_QA")
        task = tasks.find_task(doc, task_id)
        if task.get("status") != "qa":
            raise store.StoreError("任务不在验收阶段", 409, "QA_NOT_READY")
        machine = [item for item in task.get("evidence", []) if item.get("source") == "machine"]
        if decision == "pass" and not machine:
            raise store.StoreError(
                "没有机器证据，不能通过验收；先跑自动检查或采集命令证据",
                409,
                "QA_NO_EVIDENCE",
            )
        clean_comments = [str(item)[:500] for item in (comments or []) if str(item).strip()]
        task["qa"] = {
            "by": by,
            "decision": decision,
            "comments": clean_comments,
            "evidenceCount": len(machine),
            "at": store.now_iso(),
        }
        if decision == "pass":
            task["status"] = "merge"
        else:
            task["status"] = "running"
            task["rework"] = int(task.get("rework") or 0) + 1
        task["updatedAt"] = store.now_iso()
        store.append_audit(path, {
            "event": "task.qa", "task": task_id, "decision": decision,
            "by": by, "evidence": len(machine),
        })
        return {"task": tasks.task_view(task)}

    return store.mutate(path, fn)
