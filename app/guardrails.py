"""M5.6 护栏：阈值、暂停归因、一次性放行、校准建议。"""

from __future__ import annotations

import time
from typing import Any

import store
import tasks

DEFAULTS: dict[str, dict[str, Any]] = {
    "task.maxFiles": {"value": 30, "action": "block", "label": "单任务文件数上限"},
    "task.warnFiles": {"value": 20, "action": "warn", "label": "单任务文件数提醒"},
    "conflict.resolve.maxDiff": {
        "value": 100,
        "action": "pause",
        "label": "解冲突改动行数",
        "secondary": {"maxFiles": 3, "maxMinutes": 15},
    },
    "recon.timebox": {"value": 60, "action": "pause", "label": "recon 时间盒（分钟）"},
}
OPTIONS = ["allow_once", "raise_limit", "rework", "abort"]


def effective(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    overrides = doc.get("guardrailOverrides") or {}
    result: dict[str, dict[str, Any]] = {}
    for key, meta in DEFAULTS.items():
        merged = dict(meta)
        if key in overrides:
            merged["value"] = overrides[key]
        result[key] = merged
    return result


def get(doc: dict[str, Any], guardrail_id: str) -> dict[str, Any]:
    rows = effective(doc)
    if guardrail_id not in rows:
        raise store.StoreError(f"未知护栏：{guardrail_id}", 404, "GUARDRAIL_NOT_FOUND")
    return rows[guardrail_id]


def set_value(path: str | str, guardrail_id: str, value: Any) -> dict[str, Any]:
    if guardrail_id not in DEFAULTS:
        raise store.StoreError(f"未知护栏：{guardrail_id}", 404, "GUARDRAIL_NOT_FOUND")
    try:
        numeric = int(value)
    except (TypeError, ValueError) as exc:
        raise store.StoreError("护栏值必须是整数", 400, "GUARDRAIL_VALUE_INVALID") from exc
    if numeric <= 0 or numeric > 100000:
        raise store.StoreError("护栏值超出范围", 400, "GUARDRAIL_VALUE_INVALID")

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        overrides = doc.setdefault("guardrailOverrides", {})
        overrides[guardrail_id] = numeric
        store.append_audit(path, {
            "event": "guardrail.set", "guardrail": guardrail_id, "value": numeric,
        })
        return effective(doc)[guardrail_id]

    return store.mutate(path, fn)


def check(
    doc: dict[str, Any], guardrail_id: str, actual: dict[str, Any]
) -> dict[str, Any]:
    meta = get(doc, guardrail_id)
    limit = int(meta.get("value") or 0)
    secondary = meta.get("secondary") or {}
    reasons = []
    if guardrail_id == "conflict.resolve.maxDiff":
        if int(actual.get("lines") or 0) > limit:
            reasons.append(f"改动 {actual.get('lines')} 行 > 上限 {limit}")
        if int(actual.get("files") or 0) > int(secondary.get("maxFiles") or 0):
            reasons.append(
                f"改动 {actual.get('files')} 文件 > 上限 {secondary.get('maxFiles')}"
            )
        if float(actual.get("minutes") or 0) > float(secondary.get("maxMinutes") or 0):
            reasons.append(
                f"耗时 {actual.get('minutes')} 分钟 > 上限 {secondary.get('maxMinutes')}"
            )
    else:
        if int(actual.get("value") or 0) > limit:
            reasons.append(f"{actual.get('value')} > 上限 {limit}")
    return {
        "triggered": bool(reasons),
        "guardrail": guardrail_id,
        "label": meta.get("label"),
        "action": meta.get("action"),
        "limit": {"value": limit, **secondary},
        "actual": actual,
        "reasons": reasons,
    }


def pause_payload(doc: dict[str, Any], guardrail_id: str, actual: dict[str, Any]) -> dict[str, Any]:
    result = check(doc, guardrail_id, actual)
    code = "GUARDRAIL_CONFLICT_DIFF" if guardrail_id == "conflict.resolve.maxDiff" else "GUARDRAIL_LIMIT"
    message = "触发护栏：" + "；".join(result["reasons"])
    return {
        "code": code,
        "guardrail": guardrail_id,
        "label": result["label"],
        "limit": result["limit"],
        "actual": actual,
        "reasons": result["reasons"],
        "message": message,
        "options": list(OPTIONS),
        "triggeredAt": store.now_iso(),
        "at": time.time(),
    }


def record_sample(path: str | str, guardrail_id: str, actual: dict[str, Any]) -> None:
    def fn(doc: dict[str, Any]) -> None:
        samples = doc.setdefault("guardrailSamples", {}).setdefault(guardrail_id, [])
        samples.append({
            "lines": int(actual.get("lines") or 0),
            "files": int(actual.get("files") or 0),
            "minutes": round(float(actual.get("minutes") or 0), 1),
            "at": store.now_iso(),
        })
        doc["guardrailSamples"][guardrail_id] = samples[-200:]
        return None

    store.mutate(path, fn)


def suggestion(doc: dict[str, Any], guardrail_id: str) -> dict[str, Any] | None:
    samples = (doc.get("guardrailSamples") or {}).get(guardrail_id) or []
    if len(samples) < 10:
        return None
    rows = sorted(int(item.get("lines") or 0) for item in samples)
    p50 = rows[len(rows) // 2]
    p90 = rows[min(len(rows) - 1, int(len(rows) * 0.9))]
    return {
        "samples": len(rows),
        "p50Lines": p50,
        "p90Lines": p90,
        "current": get(doc, guardrail_id)["value"],
        "advice": "p90 明显低于当前值：阈值可能偏松" if p90 < int(get(doc, guardrail_id)["value"]) * 0.5
                  else "按 p90 观察即可；不自动修改",
    }


def resolve_pause(
    path: str | str,
    task_id: str,
    action: str,
    value: Any = None,
) -> dict[str, Any]:
    action = str(action or "").strip()
    if action not in OPTIONS:
        raise store.StoreError("action 只能是 " + "/".join(OPTIONS), 400, "GUARDRAIL_ACTION_INVALID")

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        task = tasks.find_task(doc, task_id)
        pause = task.get("pause") or {}
        guardrail_id = pause.get("guardrail")
        if not guardrail_id or not str(pause.get("code") or "").startswith("GUARDRAIL_"):
            raise store.StoreError("这个任务不是被护栏暂停的", 409, "GUARDRAIL_NOT_PAUSED")
        if action == "raise_limit":
            numeric = int(value if value is not None else (pause.get("actual") or {}).get("lines") or 0)
            overrides = doc.setdefault("guardrailOverrides", {})
            overrides[guardrail_id] = max(1, numeric)
        if action == "abort":
            task["status"] = "cancelled"
            task["pause"] = None
            task["finishedAt"] = store.now_iso()
            store.append_audit(path, {"event": "guardrail.abort", "task": task_id})
            return {"task": tasks.task_view(task), "action": action}
        if action == "rework":
            task["status"] = "running"
            task["rework"] = int(task.get("rework") or 0) + 1
            task["pause"] = None
            if task.get("conflict"):
                task["conflict"]["state"] = "rejected"
            store.append_audit(path, {"event": "guardrail.rework", "task": task_id})
            return {"task": tasks.task_view(task), "action": action}

        # allow_once / raise_limit：继续，回到评审（解冲突）或开发
        if action == "allow_once":
            task.setdefault("guardrailExceptions", []).append({
                "guardrail": guardrail_id,
                "at": store.now_iso(),
                "by": "user",
                "actual": pause.get("actual"),
            })
        conflict = task.get("conflict") or {}
        if conflict.get("state") in ("guardrail", "authorized"):
            conflict["state"] = "resolved"
            task["conflict"] = conflict
            task["status"] = "review"
            task["review"] = {"by": None, "decision": None, "comments": []}
        else:
            task["status"] = "running"
        task["pause"] = None
        task["updatedAt"] = store.now_iso()
        store.append_audit(path, {
            "event": "guardrail.allow", "task": task_id,
            "guardrail": guardrail_id, "action": action,
        })
        return {"task": tasks.task_view(task), "action": action}

    return store.mutate(path, fn)
