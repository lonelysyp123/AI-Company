"""方案 B：每个组员一个长期 worktree。

为什么：共享工作树里两个组员不能同时改同一个文件（归属互斥 + 认领互斥），
评审和 QA 还会看到别人未提交的半成品。worktree 让每个组员在自己的分支上改任何文件，
冲突留到合并期由组长处理。

约定：
- 主工作区 = 群绑定的工作区；组长在这里评审、解冲突、合并。它的当前分支叫「基线分支」。
- 每个组员一个 worktree：``<workspace>.worktrees/<role>``，分支 ``dev/<role>``。
  放在仓库外，主工作树的 git status 才不会被 worktree 目录污染。
- 任务交付（RESULT）时，编排器把认领文件提交到组员分支（``task t-N: 标题``）。
- 合并 = 把任务的提交 cherry-pick 到基线分支；冲突走 conflicts 流程（组长在主工作区解）。

只做 git 层面的事，不碰看板数据；任务/团队状态由 tasks / merge / conflicts 负责。
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import store

AUTHOR_NAME = "Tech Lead"
AUTHOR_EMAIL = "lead@virtual.local"
BRANCH_PREFIX = "dev/"
TASK_BRANCH_PREFIX = "dev/tasks/"


def _git(cwd: str | Path, args: list[str], timeout: int = 120) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise store.StoreError("这台机器没有 git，无法使用 worktree", 400, "GIT_MISSING") from exc
    except subprocess.TimeoutExpired as exc:
        raise store.StoreError("git 命令超时", 500, "GIT_TIMEOUT") from exc
    return proc.returncode, proc.stdout, proc.stderr


def _identity() -> list[str]:
    return ["-c", f"user.name={AUTHOR_NAME}", "-c", f"user.email={AUTHOR_EMAIL}"]


def _last_line(text: str) -> str:
    lines = [line for line in (text or "").strip().splitlines() if line.strip()]
    return lines[-1] if lines else "未知错误"


# ── 仓库与路径 ────────────────────────────────────────────────────────────

def is_repo(workspace: str | Path) -> bool:
    if not workspace or not Path(workspace).is_dir():
        return False
    code, out, _ = _git(workspace, ["rev-parse", "--is-inside-work-tree"])
    return code == 0 and out.strip() == "true"


def has_commit(workspace: str | Path) -> bool:
    return _git(workspace, ["rev-parse", "--verify", "--quiet", "HEAD"])[0] == 0


def base_branch(workspace: str | Path) -> str:
    """主工作区当前分支（基线分支）。未出生分支也能取到。"""
    code, out, _ = _git(workspace, ["symbolic-ref", "--short", "HEAD"])
    if code == 0 and out.strip():
        return out.strip()
    code, out, _ = _git(workspace, ["rev-parse", "--abbrev-ref", "HEAD"])
    return out.strip() or "main"


def head(workspace: str | Path) -> str:
    return _git(workspace, ["rev-parse", "HEAD"])[1].strip()


def repo_of(path: str | Path) -> str:
    """worktree 路径 → 主工作区路径。"""
    code, out, _ = _git(path, ["rev-parse", "--path-format=absolute", "--git-common-dir"])
    if code != 0 or not out.strip():
        return str(path)
    common = Path(out.strip())
    if common.name == ".git":
        return str(common.parent)
    return str(path)


def worktree_root(workspace: str | Path) -> Path:
    base = Path(workspace).resolve()
    return base.parent / f"{base.name}.worktrees"


def worktree_path(workspace: str | Path, role: str) -> Path:
    return worktree_root(workspace) / role


def branch_of(role: str) -> str:
    return f"{BRANCH_PREFIX}{role}"


def task_branch(task_id: str) -> str:
    return f"{TASK_BRANCH_PREFIX}{task_id}"


def task_worktree_path(workspace: str | Path, task_id: str) -> Path:
    return worktree_root(workspace) / "tasks" / str(task_id)


def _require_repo(workspace: str | Path) -> None:
    if not is_repo(workspace):
        raise store.StoreError("工作区不是 git 仓库，无法使用 worktree", 400, "WORKSPACE_NOT_GIT")
    if not has_commit(workspace):
        raise store.StoreError(
            "仓库还没有任何提交，先在主工作区提交一次再开 worktree",
            409, "WORKSPACE_NO_COMMIT",
        )


# ── 查询 ──────────────────────────────────────────────────────────────────

def list_worktrees(workspace: str | Path) -> list[dict[str, Any]]:
    code, out, _ = _git(workspace, ["worktree", "list", "--porcelain"])
    if code != 0:
        return []
    rows: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    for line in out.splitlines():
        if not line.strip():
            if current:
                rows.append(current)
                current = {}
            continue
        key, _, value = line.partition(" ")
        if key == "worktree":
            current = {"path": value.strip()}
        elif key == "HEAD":
            current["head"] = value.strip()
        elif key == "branch":
            current["branch"] = value.strip().replace("refs/heads/", "", 1)
        elif key == "detached":
            current["detached"] = True
    if current:
        rows.append(current)
    return rows


def _dirty_files(path: str | Path) -> list[str]:
    code, out, _ = _git(path, ["status", "--porcelain"])
    if code != 0:
        return []
    return [line[3:].strip() for line in out.splitlines() if line.strip()]


def is_dirty(path: str | Path) -> bool:
    return bool(_dirty_files(path))


def unmerged(workspace: str | Path) -> list[str]:
    code, out, _ = _git(workspace, ["diff", "--name-only", "--diff-filter=U"])
    return [line.strip() for line in out.splitlines() if line.strip()] if code == 0 else []


def cherry_pick_in_progress(workspace: str | Path) -> bool:
    return _git(workspace, ["rev-parse", "--verify", "--quiet", "CHERRY_PICK_HEAD"])[0] == 0


def status(workspace: str | Path, role: str) -> dict[str, Any]:
    path = worktree_path(workspace, role)
    row: dict[str, Any] = {
        "role": role, "path": str(path), "branch": branch_of(role),
        "exists": path.is_dir(), "dirty": False, "dirtyFiles": [],
        "ahead": 0, "behind": 0,
    }
    if not row["exists"] or not is_repo(path):
        return row
    row["dirtyFiles"] = _dirty_files(path)
    row["dirty"] = bool(row["dirtyFiles"])
    base = base_branch(workspace)
    code, out, _ = _git(path, ["rev-list", "--left-right", "--count", f"{base}...HEAD"])
    if code == 0 and out.strip():
        parts = out.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            row["behind"], row["ahead"] = int(parts[0]), int(parts[1])
    return row


def status_task(workspace: str | Path, task_id: str, role: str = "") -> dict[str, Any]:
    path = task_worktree_path(workspace, task_id)
    row: dict[str, Any] = {
        "taskId": task_id, "role": role, "path": str(path), "branch": task_branch(task_id),
        "exists": path.is_dir(), "dirty": False, "dirtyFiles": [],
        "ahead": 0, "behind": 0,
    }
    if not row["exists"] or not is_repo(path):
        return row
    row["dirtyFiles"] = _dirty_files(path)
    row["dirty"] = bool(row["dirtyFiles"])
    base = base_branch(workspace)
    code, out, _ = _git(path, ["rev-list", "--left-right", "--count", f"{base}...HEAD"])
    if code == 0 and out.strip():
        parts = out.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            row["behind"], row["ahead"] = int(parts[0]), int(parts[1])
    return row


# ── 生命周期 ──────────────────────────────────────────────────────────────

def prune(workspace: str | Path) -> None:
    if is_repo(workspace):
        _git(workspace, ["worktree", "prune"])


def ensure(workspace: str | Path, role: str) -> Path:
    """组员的 worktree 不存在就建（从基线分支拉出 dev/<role>）；已存在直接返回。"""
    _require_repo(workspace)
    path = worktree_path(workspace, role)
    branch = branch_of(role)
    registered = {str(Path(row["path"]).resolve()) for row in list_worktrees(workspace)}
    if str(path.resolve()) in registered and path.is_dir():
        return path
    _git(workspace, ["worktree", "prune"])
    if path.exists():
        if any(path.iterdir()):
            raise store.StoreError(
                f"{path} 已存在但不是这个仓库的 worktree；先手动清理，或调用重置",
                409, "WORKTREE_DIR_OCCUPIED",
            )
        path.rmdir()
    branch_exists = _git(
        workspace, ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"]
    )[0] == 0
    if branch_exists:
        code, out, err = _git(workspace, ["worktree", "add", str(path), branch])
    else:
        code, out, err = _git(
            workspace, ["worktree", "add", "-b", branch, str(path), base_branch(workspace)]
        )
    if code != 0:
        raise store.StoreError(
            f"创建 worktree 失败：{_last_line(err or out)}", 500, "WORKTREE_FAILED"
        )
    return path


def ensure_task(workspace: str | Path, task_id: str) -> Path:
    """按任务建独立 worktree（分支 dev/tasks/<task_id>，从当前基线拉出）。"""
    _require_repo(workspace)
    path = task_worktree_path(workspace, task_id)
    branch = task_branch(task_id)
    registered = {str(Path(row["path"]).resolve()) for row in list_worktrees(workspace)}
    if str(path.resolve()) in registered and path.is_dir():
        return path
    _git(workspace, ["worktree", "prune"])
    if path.exists():
        if any(path.iterdir()):
            raise store.StoreError(
                f"{path} 已存在但不是这个仓库的 worktree；先手动清理，或调用重置",
                409, "WORKTREE_DIR_OCCUPIED",
            )
        path.rmdir()
    branch_exists = _git(
        workspace, ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"]
    )[0] == 0
    if branch_exists:
        code, out, err = _git(workspace, ["worktree", "add", str(path), branch])
    else:
        code, out, err = _git(
            workspace, ["worktree", "add", "-b", branch, str(path), base_branch(workspace)]
        )
    if code != 0:
        raise store.StoreError(
            f"创建任务 worktree 失败：{_last_line(err or out)}", 500, "WORKTREE_FAILED"
        )
    return path


def reset_task(workspace: str | Path, task_id: str) -> Path:
    """重置任务 worktree 到当前基线。"""
    _require_repo(workspace)
    path = task_worktree_path(workspace, task_id)
    if path.exists():
        _git(workspace, ["worktree", "remove", "--force", str(path)])
    _git(workspace, ["worktree", "prune"])
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)
    code, out, err = _git(
        workspace, ["worktree", "add", "-B", task_branch(task_id), str(path), base_branch(workspace)]
    )
    if code != 0:
        raise store.StoreError(
            f"重置任务 worktree 失败：{_last_line(err or out)}", 500, "WORKTREE_RESET_FAILED"
        )
    return path


def reset(workspace: str | Path, role: str) -> Path:
    """推倒重来：丢掉这个 worktree 里未提交的改动和分支上未合并的提交，从基线重新拉。"""
    _require_repo(workspace)
    path = worktree_path(workspace, role)
    if path.exists():
        _git(workspace, ["worktree", "remove", "--force", str(path)])
    _git(workspace, ["worktree", "prune"])
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)
    code, out, err = _git(
        workspace, ["worktree", "add", "-B", branch_of(role), str(path), base_branch(workspace)]
    )
    if code != 0:
        raise store.StoreError(
            f"重置 worktree 失败：{_last_line(err or out)}", 500, "WORKTREE_RESET_FAILED"
        )
    return path


def sync_from_base(workspace: str | Path, role: str, merged_commits: list[str] | None = None) -> dict[str, Any]:
    """把基线分支并进组员分支。

    - 有未提交改动：不动（reason=dirty）。
    - 分支上只有「已经合并过」的提交：直接 reset 到基线（reason=reset），避免每次同步都撞冲突。
    - 否则先 ff，不行就普通 merge；冲突就放弃并保持原样（reason=conflict）。
    """
    path = worktree_path(workspace, role)
    if not path.is_dir() or not is_repo(path):
        return {"ok": False, "reason": "missing"}
    if is_dirty(path):
        return {"ok": False, "reason": "dirty"}
    base = base_branch(workspace)
    code, out, _ = _git(path, ["rev-list", f"{base}..HEAD"])
    ahead = [line.strip() for line in out.splitlines() if line.strip()] if code == 0 else []
    if not ahead:
        return {"ok": True, "mode": "up-to-date", "sha": head(path)}
    if merged_commits is not None and set(ahead) <= set(merged_commits):
        code, out, err = _git(path, ["reset", "--hard", base])
        if code == 0:
            return {"ok": True, "mode": "reset", "sha": head(path)}
        return {"ok": False, "reason": "reset-failed", "output": (out + err)[-800:]}
    code, out, err = _git(path, ["merge", "--ff-only", base])
    if code == 0:
        return {"ok": True, "mode": "ff", "sha": head(path)}
    code, out, err = _git(path, [*_identity(), "merge", "--no-edit", base])
    if code == 0:
        return {"ok": True, "mode": "merge", "sha": head(path)}
    _git(path, ["merge", "--abort"])
    return {"ok": False, "reason": "conflict", "output": (out + err)[-800:]}


def sync_task_from_base(
    workspace: str | Path, task_id: str, merged_commits: list[str] | None = None
) -> dict[str, Any]:
    """把基线分支同步进任务 worktree；行为和 sync_from_base 保持一致。"""
    path = task_worktree_path(workspace, task_id)
    if not path.is_dir() or not is_repo(path):
        return {"ok": False, "reason": "missing"}
    if is_dirty(path):
        return {"ok": False, "reason": "dirty"}
    base = base_branch(workspace)
    code, out, _ = _git(path, ["rev-list", f"{base}..HEAD"])
    ahead = [line.strip() for line in out.splitlines() if line.strip()] if code == 0 else []
    if not ahead:
        return {"ok": True, "mode": "up-to-date", "sha": head(path)}
    if merged_commits is not None and set(ahead) <= set(merged_commits):
        code, out, err = _git(path, ["reset", "--hard", base])
        if code == 0:
            return {"ok": True, "mode": "reset", "sha": head(path)}
        return {"ok": False, "reason": "reset-failed", "output": (out + err)[-800:]}
    code, out, err = _git(path, ["merge", "--ff-only", base])
    if code == 0:
        return {"ok": True, "mode": "ff", "sha": head(path)}
    code, out, err = _git(path, [*_identity(), "merge", "--no-edit", base])
    if code == 0:
        return {"ok": True, "mode": "merge", "sha": head(path)}
    _git(path, ["merge", "--abort"])
    return {"ok": False, "reason": "conflict", "output": (out + err)[-800:]}


# ── 任务提交与合并 ────────────────────────────────────────────────────────

def commit_task(workspace: str | Path, role: str, task_id: str,
                files: list[str], title: str = "") -> dict[str, Any]:
    """把认领文件的当前状态提交到组员分支。没有任何改动时返回 sha=None。"""
    path = ensure(workspace, role)
    if not files:
        return {"sha": None, "dirty": _dirty_files(path)}
    code, out, err = _git(path, ["add", "-A", "--", *files])
    if code != 0:
        raise store.StoreError(
            f"暂存任务文件失败：{_last_line(err or out)}", 500, "WORKTREE_ADD_FAILED"
        )
    message = f"task {task_id}: {title}".strip()[:120]
    code, out, err = _git(
        path, [*_identity(), "commit", "-m", message, "--", *files]
    )
    text = (out + err).lower()
    if code != 0:
        if "nothing to commit" in text or "no changes added" in text:
            return {"sha": None, "dirty": _dirty_files(path)}
        _git(path, ["reset", "--quiet"])
        raise store.StoreError(
            f"提交任务改动失败：{_last_line(err or out)}", 500, "WORKTREE_COMMIT_FAILED"
        )
    return {"sha": head(path), "dirty": _dirty_files(path)}


def commit_task_at(workspace: str | Path, path: str | Path, task_id: str,
                   files: list[str], title: str = "") -> dict[str, Any]:
    """把认领文件提交到指定的任务 worktree 分支。"""
    if not files:
        return {"sha": None, "dirty": _dirty_files(path)}
    code, out, err = _git(path, ["add", "-A", "--", *files])
    if code != 0:
        raise store.StoreError(
            f"暂存任务文件失败：{_last_line(err or out)}", 500, "WORKTREE_ADD_FAILED"
        )
    message = f"task {task_id}: {title}".strip()[:120]
    code, out, err = _git(path, [*_identity(), "commit", "-m", message, "--", *files])
    text = (out + err).lower()
    if code != 0:
        if "nothing to commit" in text or "no changes added" in text:
            return {"sha": None, "dirty": _dirty_files(path)}
        _git(path, ["reset", "--quiet"])
        raise store.StoreError(
            f"提交任务改动失败：{_last_line(err or out)}", 500, "WORKTREE_COMMIT_FAILED"
        )
    return {"sha": head(path), "dirty": _dirty_files(path)}


def commit_patch(workspace: str | Path, role: str, sha: str, files: list[str]) -> str:
    args = ["show", "--binary", "--format=", sha]
    if files:
        args += ["--", *files]
    code, out, err = _git(workspace, args)
    if code != 0:
        raise store.StoreError(
            f"读取提交 {sha[:8]} 失败：{_last_line(err or out)}", 500, "WORKTREE_SHOW_FAILED"
        )
    return out


def task_patch(workspace: str | Path, role: str, commits: list[str], files: list[str]) -> str:
    return "".join(commit_patch(workspace, role, sha, files) for sha in commits)


def commit_parent(workspace: str | Path, role: str, sha: str) -> str:
    code, out, _ = _git(workspace, ["rev-parse", f"{sha}^"])
    return out.strip() if code == 0 else ""


def cherry_pick(workspace: str | Path, commits: list[str]) -> dict[str, Any]:
    """把任务提交 cherry-pick 到基线分支。冲突时保留现场（CHERRY_PICK_HEAD），返回冲突文件。"""
    if cherry_pick_in_progress(workspace):
        raise store.StoreError(
            "主工作区还有一次没解完的合并冲突，先处理完再合并别的任务",
            409, "MERGE_CHERRY_PICK_PENDING",
        )
    staged = _git(workspace, ["diff", "--cached", "--name-only"])[1].strip()
    if staged:
        raise store.StoreError(
            "主工作区有已暂存的改动，先提交或撤销再合并", 409, "MERGE_DIRTY"
        )
    code, out, err = _git(workspace, [*_identity(), "cherry-pick", "-x", *commits])
    text = out + err
    if code == 0:
        return {"ok": True, "sha": head(workspace), "conflicts": [], "output": text}
    if "now empty" in text or "nothing to commit" in text.lower():
        # 这次改动已经在基线上了（比如冲突已由组长解掉并提交）
        _git(workspace, ["cherry-pick", "--skip"])
        return {"ok": True, "empty": True, "sha": head(workspace), "conflicts": [], "output": text}
    conflicts = unmerged(workspace)
    if conflicts:
        return {"ok": False, "conflicts": conflicts, "output": text[-2000:]}
    raise store.StoreError(
        f"cherry-pick 失败：{_last_line(text)}", 409, "MERGE_CHERRY_PICK_FAILED"
    )


def cherry_pick_continue(workspace: str | Path, files: list[str]) -> dict[str, Any]:
    """组长在主工作区解完冲突后调用：暂存这些文件并把这次 cherry-pick 走完。"""
    if files:
        _git(workspace, ["add", "-A", "--", *files])
    else:
        _git(workspace, ["add", "-A"])
    for _ in range(20):
        code, out, err = _git(workspace, [*_identity(), "cherry-pick", "--continue"])
        text = out + err
        if code == 0:
            return {"ok": True, "sha": head(workspace), "output": text}
        if "now empty" in text or "nothing to commit" in text.lower():
            _git(workspace, ["cherry-pick", "--skip"])
            continue
        conflicts = unmerged(workspace)
        if conflicts:
            return {"ok": False, "conflicts": conflicts, "output": text[-2000:]}
        if not cherry_pick_in_progress(workspace):
            return {"ok": True, "sha": head(workspace), "output": text}
        raise store.StoreError(
            f"完成合并失败：{_last_line(text)}", 409, "MERGE_CHERRY_PICK_FAILED"
        )
    raise store.StoreError("合并流程没有收敛，请手动检查主工作区", 409, "MERGE_CHERRY_PICK_FAILED")


def cherry_pick_abort(workspace: str | Path) -> None:
    if cherry_pick_in_progress(workspace):
        _git(workspace, ["cherry-pick", "--abort"])


def contains(path: str | Path, sha: str) -> bool:
    return _git(path, ["merge-base", "--is-ancestor", sha, "HEAD"])[0] == 0


def cherry_pick_into(path: str | Path, commits: list[str]) -> dict[str, Any]:
    """把别人的任务提交带进这个 worktree（尽力而为）：已包含的跳过，冲突就放弃这一个。

    用在 QA 自己的 worktree 上：它要写测试、跑验收脚本，就得看到别人已经交付、还没合并的改动。
    """
    result: dict[str, Any] = {"ok": True, "applied": [], "skipped": [], "failed": []}
    if not commits:
        return result
    if is_dirty(path):
        result.update(ok=False, reason="dirty")
        return result
    for sha in commits:
        if contains(path, sha):
            result["skipped"].append(sha)
            continue
        code, out, err = _git(path, [*_identity(), "cherry-pick", "-x", sha])
        text = out + err
        if code == 0:
            result["applied"].append(sha)
            continue
        if "now empty" in text or "nothing to commit" in text.lower():
            _git(path, ["cherry-pick", "--skip"])
            result["skipped"].append(sha)
            continue
        _git(path, ["cherry-pick", "--abort"])
        result["failed"].append(sha)
    result["ok"] = not result["failed"]
    return result
