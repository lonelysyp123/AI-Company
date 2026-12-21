"""M5.3 评审与合并：diff 基线、一次性令牌、受控提交、回滚入口。"""

from __future__ import annotations

import hashlib
import secrets
import subprocess
import time
from pathlib import Path
from typing import Any

import store
import tasks
import worktrees
import closure

TOKEN_TTL = 30 * 60
RISKS = ("low", "medium", "high")


def _git(workspace: str, args: list[str], timeout: int = 60) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=workspace,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise store.StoreError("这台机器没有 git，无法做合并", 400, "GIT_MISSING") from exc
    except subprocess.TimeoutExpired as exc:
        raise store.StoreError("git 命令超时", 500, "GIT_TIMEOUT") from exc
    return proc.returncode, proc.stdout, proc.stderr


def _require_repo(workspace: str) -> None:
    if not workspace or not Path(workspace).is_dir():
        raise store.StoreError("群聊没有可用的工作区", 400, "WORKSPACE_MISSING")
    code, out, _ = _git(workspace, ["rev-parse", "--is-inside-work-tree"])
    if code != 0 or out.strip() != "true":
        raise store.StoreError("工作区不是 git 仓库，无法合并", 400, "WORKSPACE_NOT_GIT")
    code, _, _ = _git(workspace, ["rev-parse", "HEAD"])
    if code != 0:
        raise store.StoreError("仓库还没有任何提交，无法建立 diff 基线", 400, "WORKSPACE_NO_COMMIT")


def _diff_files(workspace: str, files: list[str], base: str = "HEAD") -> str:
    existing = [path for path in files if (Path(workspace) / path).exists()]
    if existing:
        _git(workspace, ["add", "-N", "--", *existing])
    _, out, _ = _git(workspace, ["diff", "--binary", base, "--", *files])
    return out


def workspace_state(group: dict[str, Any], files: list[str]) -> dict[str, Any]:
    workspace = str(group.get("workspace") or "")
    _require_repo(workspace)
    _, base, _ = _git(workspace, ["rev-parse", "HEAD"])
    diff = _diff_files(workspace, files)
    if not diff.strip():
        raise store.StoreError("认领文件没有产生任何改动", 409, "MERGE_EMPTY_DIFF")
    digest = hashlib.sha256(diff.encode("utf-8", errors="ignore")).hexdigest()
    _, numstat, _ = _git(workspace, ["diff", "--numstat", "HEAD", "--", *files])
    insertions = deletions = 0
    for line in numstat.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            insertions += int(parts[0])
            deletions += int(parts[1])
    return {
        "baseSha": base.strip(),
        "diffHash": f"sha256:{digest}",
        "files": list(files),
        "diffStat": {"files": len(files), "insertions": insertions, "deletions": deletions},
    }


def _branch_state(group: dict[str, Any], task: dict[str, Any]) -> dict[str, Any] | None:
    """方案 B：任务改动已经提交在组员分支上，diff 取自这些提交。返回 None 表示走共享工作树的老路。"""
    branch = task.get("branch") or {}
    commits = [sha for sha in branch.get("commits") or [] if sha]
    if not commits:
        return None
    workspace = str(group.get("workspace") or "")
    role = branch.get("role") or task.get("owner")
    files = list(task.get("files") or [])
    patch = worktrees.task_patch(workspace, role, commits, files)
    if not patch.strip():
        raise store.StoreError("任务提交里没有认领文件的改动", 409, "MERGE_EMPTY_DIFF")
    digest = hashlib.sha256(patch.encode("utf-8", errors="ignore")).hexdigest()
    insertions = deletions = 0
    for line in patch.splitlines():
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+"):
            insertions += 1
        elif line.startswith("-"):
            deletions += 1
    return {
        "mode": "branch",
        "role": role,
        "commits": commits,
        "baseSha": worktrees.commit_parent(workspace, role, commits[0]),
        "diffHash": f"sha256:{digest}",
        "files": files,
        "diffStat": {"files": len(files), "insertions": insertions, "deletions": deletions},
    }


def request_merge(path: str | str, task_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    risk = str(payload.get("risk") or "medium").strip()
    if risk not in RISKS:
        raise store.StoreError("risk 只能是 low/medium/high", 400, "MERGE_RISK_INVALID")
    note = str(payload.get("note") or "").strip()[:1000]
    rollback = str(payload.get("rollback") or "").strip()[:500]
    requested_by = str(payload.get("by") or "lead").strip()

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        task = tasks.find_task(doc, task_id)
        if task.get("status") not in ("qa", "merge"):
            raise store.StoreError("任务必须先通过评审与 QA 才能请求合并", 409, "MERGE_NOT_READY")
        files = task.get("files") or []
        if not files:
            raise store.StoreError("任务没有认领文件，无法合并", 400, "MERGE_NO_FILES")
        group = store.find_group(doc, task["groupId"])
        state = _branch_state(group, task)
        if state is None:
            state = workspace_state(group, files)
        elif (task.get("merge") or {}).get("state") == "resolved":
            # 冲突已由组长在基线上解掉并提交：再 cherry-pick 会把组员的版本盖回去
            state = {**state, "alreadyOnBase": True}
        request = {
            **state,
            "risk": risk,
            "rollback": rollback or f"git revert <sha>（任务 {task['id']}）",
            "note": note,
            "evidence": [str(item)[:300] for item in (payload.get("evidence") or [])][:20],
            "requestedBy": requested_by,
            "requestedAt": store.now_iso(),
        }
        if task["status"] == "qa":
            task["status"] = "merge"
        task["merge"] = {"state": "requested", "request": request}
        task["updatedAt"] = store.now_iso()
        store.append_audit(path, {
            "event": "merge.request", "task": task["id"], "group": task["groupId"],
            "diffHash": request["diffHash"], "files": len(files), "risk": risk,
        })
        return {"task": tasks.task_view(task), "request": request}

    return store.mutate(path, fn)


def approve_merge(path: str | str, task_id: str, approve: bool, note: str = "",
                  approved_by: str = "user") -> dict[str, Any]:
    approved_by = str(approved_by or "user").strip() or "user"

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        task = tasks.find_task(doc, task_id)
        merge = task.get("merge") or {}
        if task.get("status") != "merge" or merge.get("state") != "requested":
            raise store.StoreError("没有待审批的合并请求", 409, "MERGE_NOT_REQUESTED")
        if not approve:
            task["merge"] = {**merge, "state": "rejected", "decidedAt": store.now_iso(),
                             "note": note[:500]}
            task["status"] = "running"
            task["rework"] = int(task.get("rework") or 0) + 1
            task["updatedAt"] = store.now_iso()
            store.append_audit(path, {"event": "merge.reject", "task": task_id})
            return {"task": tasks.task_view(task), "token": None}

        request = merge.get("request") or {}
        records = doc.setdefault("mergeTokens", [])
        used = {item.get("id") for item in records}
        n = 1
        while f"mt-{n}" in used:
            n += 1
        token = secrets.token_urlsafe(24)
        record = {
            "id": f"mt-{n}",
            "token": token,
            "taskId": task_id,
            "groupId": task["groupId"],
            "files": list(request.get("files") or []),
            "baseSha": request.get("baseSha"),
            "diffHash": request.get("diffHash"),
            "mode": request.get("mode") or "workspace",
            "role": request.get("role"),
            "commits": list(request.get("commits") or []),
            "alreadyOnBase": bool(request.get("alreadyOnBase")),
            "createdAt": store.now_iso(),
            "expiresAt": time.time() + TOKEN_TTL,
            "usedAt": None,
            "approvedBy": approved_by,
        }
        records.append(record)
        task["merge"] = {
            **merge,
            "state": "approved",
            "approvedBy": approved_by,
            "approvedAt": store.now_iso(),
            "tokenId": record["id"],
            "note": note[:500],
        }
        task["updatedAt"] = store.now_iso()
        store.append_audit(path, {
            "event": "merge.approve", "task": task_id, "token": record["id"],
            "diffHash": request.get("diffHash"), "by": approved_by,
        })
        return {"task": tasks.task_view(task), "token": token, "expiresAt": record["expiresAt"]}

    return store.mutate(path, fn)


def auto_merge(path: str | str, task_id: str, by: str = "dev-manager", note: str = "") -> dict[str, Any]:
    """研发经理/系统代为完成合并：不再需要 BOSS 审批。

    合并决策属于研发经理（技术负责人）；这里由编排器在 QA 通过后自动执行。
    """
    by = str(by or "dev-manager").strip() or "dev-manager"
    note = note or "QA 通过后自动合并（无需 BOSS 审批）"
    request_merge(path, task_id, {"by": by, "risk": "low", "note": note})
    approved = approve_merge(path, task_id, True, note=note, approved_by=by)
    return execute_merge(path, approved["token"])


def execute_merge(path: str | str, token: str) -> dict[str, Any]:
    token = str(token or "").strip()
    if not token:
        raise store.StoreError("缺少合并令牌", 400, "MERGE_TOKEN_REQUIRED")
    doc = store.load(path)
    record = next(
        (item for item in doc.get("mergeTokens", []) if item.get("token") == token), None
    )
    if record is None:
        raise store.StoreError("合并令牌无效", 403, "MERGE_TOKEN_INVALID")
    if record.get("usedAt"):
        raise store.StoreError("合并令牌已经用过", 409, "MERGE_TOKEN_USED")
    if float(record.get("expiresAt") or 0) < time.time():
        raise store.StoreError("合并令牌已过期，请重新审批", 409, "MERGE_TOKEN_EXPIRED")

    task = tasks.find_task(doc, record["taskId"])
    merge = task.get("merge") or {}
    if task.get("status") != "merge" or merge.get("state") != "approved":
        raise store.StoreError("任务不在待合并状态", 409, "MERGE_NOT_APPROVED")
    group = store.find_group(doc, task["groupId"])
    workspace = str(group.get("workspace") or "")
    files = list(record.get("files") or [])
    _require_repo(workspace)

    if record.get("mode") == "branch":
        return _execute_branch_merge(path, task, merge, record, group, workspace)

    _, head, _ = _git(workspace, ["rev-parse", "HEAD"])
    if head.strip() != record.get("baseSha"):
        raise store.StoreError("仓库基线变了，请重新请求合并", 409, "MERGE_STALE")

    existing = [path for path in files if (Path(workspace) / path).exists()]
    if existing:
        _git(workspace, ["add", "-N", "--", *existing])
    diff = _diff_files(workspace, files)
    digest = "sha256:" + hashlib.sha256(diff.encode("utf-8", errors="ignore")).hexdigest()
    if digest != record.get("diffHash"):
        raise store.StoreError("代码在审批后发生了变化，令牌作废，请重新审批", 409, "MERGE_STALE")

    _git(workspace, ["add", "-A", "--", *files])
    message = f"task {task['id']}: {task.get('title') or ''}".strip()[:120]
    code, _, err = _git(
        workspace,
        ["-c", "user.name=Tech Lead", "-c", "user.email=lead@virtual.local",
         "commit", "-m", message, "--", *files],
    )
    if code != 0:
        _git(workspace, ["reset"])
        raise store.StoreError(
            f"git commit 失败：{(err or '').strip().splitlines()[-1:] or ['未知错误']}",
            500,
            "MERGE_COMMIT_FAILED",
        )

    _, sha, _ = _git(workspace, ["rev-parse", "HEAD"])
    _, names, _ = _git(workspace, ["show", "--pretty=format:", "--name-only", sha.strip()])
    committed = {line.strip() for line in names.splitlines() if line.strip()}
    claimed = {path.replace("\\", "/") for path in files}
    if committed != claimed:
        def incident(doc2: dict[str, Any]) -> None:
            current = tasks.find_task(doc2, task["id"])
            current["merge"] = {**merge, "state": "incident", "sha": sha.strip()}
            current["updatedAt"] = store.now_iso()
            return None

        store.mutate(path, incident)
        raise store.StoreError(
            f"提交范围与认领不一致：提交 {sorted(committed)}，认领 {sorted(claimed)}",
            409,
            "MERGE_SCOPE_VIOLATION",
        )

    def done(doc2: dict[str, Any]) -> dict[str, Any]:
        row = next(
            (item for item in doc2.get("mergeTokens", []) if item.get("id") == record["id"]), None
        )
        if row:
            row["usedAt"] = store.now_iso()
        current = tasks.find_task(doc2, task["id"])
        current["merge"] = {
            **merge,
            "state": "merged",
            "sha": sha.strip(),
            "mergedAt": store.now_iso(),
        }
        current["status"] = "done"
        current["finishedAt"] = store.now_iso()
        current["updatedAt"] = store.now_iso()
        store.append_audit(path, {
            "event": "merge.execute", "task": task["id"], "sha": sha.strip(),
            "files": sorted(committed),
        })
        return {"task": tasks.task_view(current), "sha": sha.strip(), "files": sorted(committed)}

    out = store.mutate(path, done)
    try:
        closure.mark_system_verified(
            path, task["id"], str(out.get("sha") or sha.strip()), files, "system_merge",
        )
    except Exception:
        pass
    return out


def _execute_branch_merge(
    path: str | str, task: dict[str, Any], merge: dict[str, Any],
    record: dict[str, Any], group: dict[str, Any], workspace: str,
) -> dict[str, Any]:
    """方案 B：把任务的提交 cherry-pick 到基线分支。冲突时任务转「冲突」，现场留给组长解。"""
    role = record.get("role") or task.get("owner")
    commits = [sha for sha in record.get("commits") or [] if sha]
    if not commits:
        raise store.StoreError("合并请求里没有提交", 409, "MERGE_NO_COMMITS")
    files = list(record.get("files") or [])
    if not record.get("alreadyOnBase"):
        patch = worktrees.task_patch(workspace, role, commits, files)
        digest = "sha256:" + hashlib.sha256(patch.encode("utf-8", errors="ignore")).hexdigest()
        if digest != record.get("diffHash"):
            raise store.StoreError("任务提交与审批时不一致，请重新请求合并", 409, "MERGE_STALE")
        result = worktrees.cherry_pick(workspace, commits)
        if not result["ok"]:
            def conflict_fn(doc2: dict[str, Any]) -> None:
                current = tasks.find_task(doc2, task["id"])
                current["status"] = "conflict"
                current["merge"] = {
                    **merge, "state": "conflict",
                    "conflict": {
                        "files": result["conflicts"], "commits": commits,
                        "output": str(result.get("output") or "")[-1000:],
                    },
                }
                # 冲突是机器判出来的，文件清单已经确定：直接挂成「待授权」，BOSS 不用等组长先上报
                current["conflict"] = {
                    "state": "reported",
                    "files": result["conflicts"],
                    "summary": "合并到基线时冲突（cherry-pick）",
                    "reportedBy": "orchestrator",
                    "reportedAt": store.now_iso(),
                }
                current["updatedAt"] = store.now_iso()
                return None

            store.mutate(path, conflict_fn)
            store.append_audit(path, {
                "event": "merge.conflict", "task": task["id"], "files": result["conflicts"],
            })
            return {
                "task": tasks.task_view(tasks.find_task(store.load(path), task["id"])),
                "conflict": True, "files": result["conflicts"], "sha": None,
            }
        sha = result["sha"]
    else:
        sha = str(merge.get("sha") or worktrees.head(workspace))

    def done(doc2: dict[str, Any]) -> dict[str, Any]:
        row = next(
            (item for item in doc2.get("mergeTokens", []) if item.get("id") == record["id"]), None
        )
        if row:
            row["usedAt"] = store.now_iso()
        current = tasks.find_task(doc2, task["id"])
        current["merge"] = {**merge, "state": "merged", "sha": sha, "mergedAt": store.now_iso()}
        current["status"] = "done"
        current["finishedAt"] = store.now_iso()
        current["updatedAt"] = store.now_iso()
        return {"task": tasks.task_view(current), "sha": sha, "files": files, "mode": "branch"}

    out = store.mutate(path, done)
    try:
        closure.mark_system_verified(
            path, task["id"], str(out.get("sha") or sha), files, "system_merge",
        )
    except Exception:
        pass
    store.append_audit(path, {
        "event": "merge.execute", "task": task["id"], "sha": sha, "mode": "branch", "files": files,
    })
    # 任务提交已经在基线上了：把任务/组员分支同步回来（只含已合并提交时直接 reset 到基线）
    branch = task.get("branch") or {}
    if group.get("worktreeMode") == "task":
        sync = worktrees.sync_task_from_base(
            workspace, str(branch.get("taskId") or task["id"]), commits
        )
    else:
        sync = worktrees.sync_from_base(workspace, role, commits)
    out["sync"] = {"ok": sync["ok"], "mode": sync.get("mode"), "reason": sync.get("reason")}
    return out
