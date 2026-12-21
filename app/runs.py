"""M5.5 运行追踪与卡死检测：心跳、阶段、自适应阈值、状态分类。"""

from __future__ import annotations

import hashlib
import re
import time
from typing import Any

import store

RUN_STATUSES = ("running", "completed", "failed", "interrupted", "cancelled")
RUN_STATES = ("healthy", "slow", "suspect", "hung", "looping", "crashed", "degraded", "waiting")
SOFT_MIN_MS = 180_000
HARD_FACTOR = 2.0
TOOL_SOFT_MS = 15 * 60 * 1000
TOOL_HARD_MS = 30 * 60 * 1000
LOOP_REPEAT = 5
LOOP_WINDOW_MS = 10 * 60 * 1000
# 只读巡检命令不算「原地打转」：组长/QA 反复看状态是正常的
READ_ONLY = re.compile(
    r"^\s*(git\s+(status|diff|log|branch|show|rev-parse|ls-files)"
    r"|ls\b|dir\b|Get-ChildItem|cat\b|type\b|node\s+--version|python\s+--version)",
    re.IGNORECASE,
)
# 非命令类工具（read/write/edit…）不参与循环判定：读几个不同文件不是打转
NON_SHELL_TOOLS = {
    "read", "write", "edit", "apply_patch", "grep", "glob", "read_image",
    "web_fetch", "web_search", "todo", "ask_user", "task", "skill",
}


def find_run(doc: dict[str, Any], run_id: str | None) -> dict[str, Any]:
    if not run_id:
        raise store.StoreError("缺少 runId", 400, "RUN_ID_REQUIRED")
    for run in doc.get("runs", []):
        if run.get("id") == run_id:
            return run
    raise store.StoreError(f"运行不存在：{run_id}", 404, "RUN_NOT_FOUND")


def _next_id(doc: dict[str, Any]) -> str:
    used = {run.get("id") for run in doc.get("runs", [])}
    n = 1
    while f"r-{n}" in used:
        n += 1
    return f"r-{n}"


def start_run(
    path: str | str,
    group_id: str,
    role: str,
    model: str,
    task_id: str | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        run = {
            "id": _next_id(doc),
            "groupId": group_id,
            "role": role,
            "model": model,
            "taskId": task_id if task_id and str(task_id).startswith("t-") else None,
            "messageId": None if (task_id and str(task_id).startswith("t-")) else task_id,
            "sessionId": session_id,
            "status": "running",
            "state": "healthy",
            "phase": "starting",
            "step": 0,
            "startedAt": store.now_iso(),
            "startedTs": time.time(),
            "lastEventTs": time.time(),
            "lastSeenTs": time.time(),
            "lastWriteTs": 0.0,
            "firstTokenTs": None,
            "finishedAt": None,
            "requests": 0,
            "toolCount": 0,
            "lastTool": None,
            "recentTools": [],
            "log": None,
            "pid": None,
            "warnedAt": None,
            "error": None,
        }
        doc.setdefault("runs", []).append(run)
        return run

    return store.mutate(path, fn)


def heartbeat(
    path: str | str,
    run_id: str,
    phase: str | None = None,
    step: int | None = None,
    tool: str | None = None,
    event: str | None = None,
    force: bool = False,
) -> dict[str, Any] | None:
    now = time.time()

    def fn(doc: dict[str, Any]) -> dict[str, Any] | None:
        run = find_run(doc, run_id)
        if run.get("status") != "running":
            return None
        last_write = float(run.get("lastWriteTs") or 0)
        changed = False
        if phase and phase != run.get("phase"):
            run["phase"] = phase
            changed = True
        if step is not None and int(step) != int(run.get("step") or 0):
            run["step"] = int(step)
            changed = True
        if tool:
            stamp = int(now * 1000)
            digest = hashlib.sha1(str(tool).encode("utf-8", errors="ignore")).hexdigest()[:12]
            recent = list(run.get("recentTools") or [])
            recent.append({"hash": digest, "at": stamp, "text": str(tool)[:200]})
            run["recentTools"] = recent[-20:]
            run["lastTool"] = str(tool)[:200]
            run["toolCount"] = int(run.get("toolCount") or 0) + 1
            changed = True
        if run.get("firstTokenTs") is None and event in ("thinking", "text", "tool_call"):
            run["firstTokenTs"] = now
            _record_stat(doc, run.get("role"), "firstToken", int((now - run["startedTs"]) * 1000))
        run["lastEventTs"] = now
        run["lastSeenTs"] = now
        if not changed and not force and now - last_write < 2.0:
            return None
        run["lastWriteTs"] = now
        return run

    return store.mutate(path, fn)


def _record_stat(doc: dict[str, Any], role: str | None, key: str, value: int) -> None:
    if not role or value < 0:
        return
    stats = doc.setdefault("runStats", {}).setdefault(role, {})
    rows = stats.setdefault(key, [])
    rows.append(int(value))
    stats[key] = rows[-100:]


def attach_pid(path: str | str, run_id: str, pid: int) -> None:
    def fn(doc: dict[str, Any]) -> None:
        run = find_run(doc, run_id)
        run["pid"] = int(pid)
        return None

    store.mutate(path, fn)


def mark_interrupted(path: str | str, run_id: str, state: str, error: str) -> dict[str, Any] | None:
    def fn(doc: dict[str, Any]) -> dict[str, Any] | None:
        run = find_run(doc, run_id)
        if run.get("status") != "running":
            return run
        run["status"] = "interrupted"
        run["state"] = state
        run["error"] = str(error)[:2000]
        run["finishedAt"] = store.now_iso()
        return run

    return store.mutate(path, fn)


def finish_run(
    path: str | str,
    run_id: str,
    status: str = "completed",
    error: str | None = None,
    requests: int | None = None,
) -> dict[str, Any] | None:
    if status not in RUN_STATUSES:
        status = "completed"

    def fn(doc: dict[str, Any]) -> dict[str, Any] | None:
        run = find_run(doc, run_id)
        if run.get("status") != "running":
            return run
        run["status"] = status
        run["state"] = "crashed" if status == "failed" else run.get("state", "healthy")
        run["finishedAt"] = store.now_iso()
        if error:
            run["error"] = str(error)[:2000]
        if requests is not None:
            run["requests"] = int(requests)
        return run

    return store.mutate(path, fn)


def thresholds(stats: dict[str, Any] | None) -> dict[str, int]:
    stats = stats or {}
    steps = sorted(int(x) for x in (stats.get("step") or []) if str(x).isdigit())
    firsts = sorted(int(x) for x in (stats.get("firstToken") or []) if str(x).isdigit())

    def p95(rows: list[int], default: int) -> int:
        if not rows:
            return default
        index = min(len(rows) - 1, int(len(rows) * 0.95))
        return rows[index]

    p95_step = p95(steps, 60_000)
    p95_first = p95(firsts, 40_000)
    soft = max(SOFT_MIN_MS, int(p95_step * 2), int(p95_first * 3))
    return {"softMs": soft, "hardMs": int(soft * HARD_FACTOR)}


def _loop_detected(run: dict[str, Any], now_ms: int) -> bool:
    recent = [
        item for item in (run.get("recentTools") or [])
        if now_ms - int(item.get("at") or 0) <= LOOP_WINDOW_MS
        and str(item.get("text") or "").strip().lower() not in NON_SHELL_TOOLS
        and not READ_ONLY.match(str(item.get("text") or ""))
    ]
    if len(recent) < LOOP_REPEAT:
        return False
    tail = recent[-LOOP_REPEAT:]
    return len({item.get("hash") for item in tail}) == 1


def classify(
    run: dict[str, Any],
    stats: dict[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    now = now or time.time()
    limits = thresholds(stats)
    if str(run.get("phase") or "").startswith("tool"):
        limits = {
            "softMs": max(limits["softMs"], TOOL_SOFT_MS),
            "hardMs": max(limits["hardMs"], TOOL_HARD_MS),
        }
    if run.get("status") != "running":
        return {"state": run.get("status"), "silentMs": 0, **limits}
    silent_ms = int((now - float(run.get("lastEventTs") or now)) * 1000)
    seen_ms = int((now - float(run.get("lastSeenTs") or now)) * 1000)
    if seen_ms > 120_000:
        state = "hung"
    elif _loop_detected(run, int(now * 1000)):
        state = "looping"
    elif run.get("phase") in ("waiting_human", "waiting_quota"):
        state = "waiting"
    elif silent_ms > limits["hardMs"]:
        state = "hung"
    elif silent_ms > limits["softMs"]:
        state = "suspect"
    elif silent_ms > limits["softMs"] // 2:
        state = "slow"
    else:
        state = "healthy"
    return {"state": state, "silentMs": silent_ms, "seenMs": seen_ms, **limits}


def tick(path: str | str, now: float | None = None) -> list[dict[str, Any]]:
    """扫描运行中的 run，更新状态；返回需要 runtime 处理的 hung 动作。"""
    now = now or time.time()
    actions: list[dict[str, Any]] = []

    def fn(doc: dict[str, Any]) -> list[dict[str, Any]]:
        stats_all = doc.get("runStats") or {}
        for run in doc.get("runs", []):
            if run.get("status") != "running":
                continue
            snapshot = classify(run, stats_all.get(run.get("role")), now)
            run["state"] = snapshot["state"]
            run["silentMs"] = snapshot["silentMs"]
            if snapshot["state"] == "suspect" and not run.get("warnedAt"):
                run["warnedAt"] = store.now_iso()
            if snapshot["state"] in ("hung", "looping"):
                actions.append({
                    "runId": run["id"],
                    "groupId": run.get("groupId"),
                    "taskId": run.get("taskId"),
                    "role": run.get("role"),
                    "pid": run.get("pid"),
                    "state": snapshot["state"],
                    "silentMs": snapshot["silentMs"],
                })
        return actions

    return store.mutate(path, fn)


def list_runs(
    doc: dict[str, Any],
    group_id: str | None = None,
    task_id: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    rows = []
    for run in doc.get("runs", []):
        if group_id and run.get("groupId") != group_id:
            continue
        if task_id and run.get("taskId") != task_id:
            continue
        rows.append(run_view(run))
    rows.sort(key=lambda item: item.get("startedTs") or 0, reverse=True)
    return rows[: max(1, int(limit or 50))]


def run_view(run: dict[str, Any]) -> dict[str, Any]:
    return {
        **run,
        "silentSeconds": int(max(0, time.time() - float(run.get("lastEventTs") or time.time()))),
        "durationSeconds": int(max(0, time.time() - float(run.get("startedTs") or time.time()))),
    }
