"""P2 收口自动核验：用 git 事实核验合入回执，不依赖角色互相对 hash / blob。

组长的合入消息里可以附一行结构化回执：

    MERGE_RECEIPT: {"task":"t-105","main":"<sha>","parent":"<sha>","base":"<sha>",
                    "files":[{"path":"tools/selftest/...","blob":"<blob sha>"}]}

系统收到后执行只读 git 校验：
- `main` 当前指向的提交与回执一致；
- 回执里的父提交与 `main^` 一致；
- `base..main` 的变更文件集合与回执 files 完全一致（无夹带、无遗漏）；
- 每个文件在 `main` 上的 blob 与回执里的 blob 前缀/全量一致。

校验结果写入任务 `closure` 字段（verified / failed），并回一条系统通知；
自动合并成功和 QA 通过但无自动合并的任务也会带上 closure 状态。
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import store

RECEIPT_RE = re.compile(r"MERGE_RECEIPT\s*[:：]\s*(\{[^\n]*\})")
HEX_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


def _git(workspace: str, args: list[str]) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", *args], cwd=workspace, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", str(exc)
    return proc.returncode, proc.stdout, proc.stderr


def _hash_matches(claimed: Any, actual: str) -> bool:
    text = str(claimed or "").strip().lower()
    if not HEX_RE.match(text) or len(text) > len(actual):
        return False
    return actual.lower().startswith(text)


def verify_receipt(workspace: str, payload: dict[str, Any]) -> dict[str, Any]:
    """只读核验一份合入回执。返回结果对象（不写数据）。"""
    errors: list[str] = []
    result: dict[str, Any] = {
        "ok": False, "errors": errors, "files": [],
        "mainSha": None, "parentSha": None, "baseSha": None, "changed": [],
        "checkedAt": store.now_iso(),
    }
    if not isinstance(payload, dict):
        errors.append("回执必须是 JSON 对象")
        return result
    if not workspace or not Path(workspace).is_dir():
        errors.append("工作区不存在")
        return result
    code, actual_main, err = _git(workspace, ["rev-parse", "--verify", "refs/heads/main^{commit}"])
    if code != 0:
        errors.append("仓库没有 main 分支：" + (err or "").strip()[:160])
        return result
    actual_main = actual_main.strip()
    result["mainSha"] = actual_main
    claimed_main = str(payload.get("main") or "").strip()
    if not claimed_main:
        errors.append("缺少 main 提交")
    elif not _hash_matches(claimed_main, actual_main):
        errors.append(f"main 当前是 {actual_main[:12]}，不是回执里的 {claimed_main[:12]}")
    code, parents_out, _ = _git(workspace, ["rev-list", "--parents", "-n", "1", actual_main])
    parents = (parents_out.strip().split() or [actual_main])[1:]
    parent = parents[0] if parents else None
    result["parentSha"] = parent
    claimed_parent = str(payload.get("parent") or "").strip()
    if claimed_parent:
        if not parent or not _hash_matches(claimed_parent, parent):
            errors.append(f"父提交不符：main 的父提交是 {(parent or '无')[:12]}，回执写的是 {claimed_parent[:12]}")

    base_claim = str(payload.get("base") or "").strip()
    if not base_claim:
        errors.append("缺少 base 提交")
        return result
    code, base_full, err = _git(workspace, ["rev-parse", "--verify", f"{base_claim}^{{commit}}"])
    if code != 0:
        errors.append(f"base 提交不存在：{base_claim}")
        return result
    base_full = base_full.strip()
    result["baseSha"] = base_full
    code, _, _ = _git(workspace, ["merge-base", "--is-ancestor", base_full, actual_main])
    if code != 0:
        errors.append("base 不是 main 的祖先")
        return result
    code, changed_out, err = _git(workspace, [
        "-c", "core.quotepath=false", "diff", "--name-only", base_full, actual_main,
    ])
    if code != 0:
        errors.append("读取 base..main 变更失败：" + (err or "").strip()[:160])
        return result
    changed = sorted(line.strip() for line in changed_out.splitlines() if line.strip())
    result["changed"] = changed

    raw_files = payload.get("files")
    if not isinstance(raw_files, list) or not raw_files:
        errors.append("files 必须是非空数组")
        return result
    claimed_paths: list[str] = []
    for index, item in enumerate(raw_files):
        if isinstance(item, str):
            entry: dict[str, Any] = {"path": item, "blob": ""}
        elif isinstance(item, dict):
            entry = {"path": str(item.get("path") or ""), "blob": str(item.get("blob") or "")}
        else:
            errors.append(f"files[{index}] 格式错误")
            continue
        path = entry["path"].strip().replace("\\", "/").removeprefix("./")
        if not path:
            errors.append(f"files[{index}] 缺少 path")
            continue
        if path in claimed_paths:
            errors.append(f"files 重复：{path}")
            continue
        claimed_paths.append(path)
        code, out, _ = _git(workspace, ["rev-parse", "--verify", f"{actual_main}:{path}"])
        actual_blob = out.strip() if code == 0 else ""
        blob_ok = True
        if not actual_blob:
            blob_ok = False
            errors.append(f"main 中不存在文件：{path}")
        elif entry["blob"]:
            if not _hash_matches(entry["blob"], actual_blob):
                blob_ok = False
                errors.append(f"{path} 的 blob 不符：main 上为 {actual_blob[:12]}，回执为 {entry['blob'][:12]}")
        row = {
            "path": path, "blob": actual_blob, "claimedBlob": entry["blob"],
            "blobOk": blob_ok, "ok": bool(actual_blob) and blob_ok,
        }
        result["files"].append(row)
    missing = sorted(set(claimed_paths) - set(changed))
    extra = sorted(set(changed) - set(claimed_paths))
    if missing:
        errors.append("base..main 变更中没有回执文件：" + "、".join(missing[:6]))
    if extra:
        errors.append("base..main 有回执之外的变更：" + "、".join(extra[:6]))
    result["ok"] = not errors and bool(result["files"]) and all(row["ok"] for row in result["files"])
    return result


def extract_receipts(text: str) -> list[dict[str, Any]]:
    """从一条角色消息里取出所有 MERGE_RECEIPT JSON。"""
    found: list[dict[str, Any]] = []
    for match in RECEIPT_RE.finditer(text or ""):
        raw = match.group(1)
        try:
            payload = json.loads(raw)
        except ValueError:
            found.append({"_parseError": "MERGE_RECEIPT 不是合法 JSON"})
            continue
        if not isinstance(payload, dict):
            found.append({"_parseError": "MERGE_RECEIPT 必须是 JSON 对象"})
            continue
        found.append(payload)
    return found


def mark_task_closure(data_path: str | Path, task_id: str | None,
                      closure: dict[str, Any]) -> dict[str, Any] | None:
    """把 closure 写进任务（不改任务 status）。任务不存在返回 None。"""
    if not task_id:
        return None
    stored: dict[str, Any] = {}

    def fn(doc: dict[str, Any]) -> bool:
        task = next((t for t in doc.get("tasks") or [] if t.get("id") == task_id), None)
        if task is None:
            return False
        task["closure"] = {**closure, "updatedAt": store.now_iso()}
        task["updatedAt"] = store.now_iso()
        stored.update({"task": task["id"], "closure": task["closure"]})
        return True

    ok = store.mutate(data_path, fn)
    return stored if ok else None


def mark_system_verified(data_path: str | Path, task_id: str, sha: str,
                         files: list[str], method: str = "system_merge") -> None:
    """系统自己执行的合并：合入范围/提交已由合并器校验，直接记 verified。"""
    try:
        from pathlib import Path as _Path
        doc = store.load(data_path)
        task = next((t for t in doc.get("tasks") or [] if t.get("id") == task_id), None)
        if task is None:
            return
        rows = []
        group = next((g for g in doc.get("groups") or [] if g.get("id") == task.get("groupId")), None)
        ws = str((group or {}).get("workspace") or "")
        for rel in files:
            blob = ""
            if ws:
                code, out, _ = _git(ws, ["rev-parse", "--verify", f"main:{rel}"])
                if code == 0:
                    blob = out.strip()
            rows.append({"path": rel, "blob": blob, "ok": True})
        mark_task_closure(data_path, task_id, {
            "state": "verified", "method": method, "mainSha": sha,
            "files": rows, "verifiedAt": store.now_iso(), "by": "system",
        })
    except Exception:
        pass


def mark_pending_receipt(data_path: str | Path, task_id: str, reason: str) -> None:
    """QA 已 pass 且按策略无需自动合并：status 可 done，但收口核验单列待回执。"""
    try:
        doc = store.load(data_path)
        task = next((t for t in doc.get("tasks") or [] if t.get("id") == task_id), None)
        if task is None or task.get("closure", {}).get("state") == "verified":
            return
        mark_task_closure(data_path, task_id, {
            "state": "pending_receipt", "reason": reason, "by": "system",
        })
    except Exception:
        pass


def verify_messages(
    data_path: str | Path, group: dict[str, Any], role: str,
    messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """扫描本轮角色输出里的 MERGE_RECEIPT，自动核验并通知 PM/直线上级。"""
    performed: list[dict[str, Any]] = []
    workspace = str(group.get("workspace") or "")
    doc = store.load(data_path)
    for message in messages:
        text = str(message.get("text") or "")
        for payload in extract_receipts(text):
            if payload.get("_parseError"):
                result = {"ok": False, "errors": [payload["_parseError"]]}
                task_id = None
            else:
                claimed_task = str(payload.get("task") or payload.get("taskId") or "").strip() or None
                task_id = claimed_task
                result = verify_receipt(workspace, payload)
            now = store.now_iso()
            closure_row = {
                "state": "verified" if result.get("ok") else "failed",
                "method": "merge_receipt",
                "mainSha": result.get("mainSha"),
                "parentSha": result.get("parentSha"),
                "baseSha": result.get("baseSha"),
                "files": result.get("files") or [],
                "errors": result.get("errors") or [],
                "sourceMessageId": message.get("id"),
                "by": "system",
                "checkedAt": now,
            }
            if result.get("ok"):
                closure_row["verifiedAt"] = now
            if task_id:
                mark_task_closure(data_path, task_id, closure_row)
            doc_now = store.load(data_path)
            target = role
            try:
                import hierarchy
                target = hierarchy.parent_of(doc_now, group["id"], role) or "cto"
            except Exception:
                pass
            if result.get("ok"):
                files = closure_row.get("files") or []
                text_out = (
                    f"【系统自动核验】{role} 的合入回执已核验通过"
                    + (f"（{task_id}）" if task_id else "")
                    + f"：main={str(closure_row.get('mainSha') or '')[:12]}，"
                    + f"{len(files)} 个文件与回执一致，无回执外变更。"
                    + "收口证据已自动落库，不需要人工再核 hash/blob。"
                )
            else:
                text_out = (
                    f"【系统自动核验】{role} 的合入回执核验失败"
                    + (f"（{task_id}）" if task_id else "")
                    + "：" + "；".join(str(x) for x in (result.get("errors") or ["原因未知"])[:4])
                    + "。请据实修正后再报，不能按通过收口。"
                )
            try:
                store.append_message(
                    data_path, group["id"], "cto", target, text_out,
                    tag="ACTION", system=True,
                )
            except Exception:
                pass
            try:
                store.append_audit(data_path, {
                    "event": "closure.verify", "group": group["id"], "role": role,
                    "task": task_id, "ok": bool(result.get("ok")),
                    "main": result.get("mainSha"), "message": message.get("id"),
                    "errors": result.get("errors") or [],
                })
            except Exception:
                pass
            performed.append({
                "task": task_id, "ok": bool(result.get("ok")),
                "errors": result.get("errors") or [],
            })
    return performed
