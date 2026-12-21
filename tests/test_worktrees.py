"""方案 B：每个组员一个长期 worktree —— 端到端（真实临时 git 仓库）。

覆盖：
1. 组员在个人 worktree 里改文件，RESULT 后认领文件提交到他的分支，主工作区保持干净；
2. 评审 → QA → 审批 → 合并 = cherry-pick 到基线，任务 done，组员分支同步回基线；
3. 两个组员同时改同一个文件：都能提交；先合的过，后合的冲突 → 走授权解冲突流程；
4. worktree 模式下不同组员可以认领同一个文件；共享模式下不行；
5. QA 验收在任务 owner 的 worktree 里跑；组长/PM 仍在主工作区；
6. 仓库没有提交时，起任务直接报清楚。
"""

import shutil
import sys
import uuid
from pathlib import Path

import unittest

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
TMP_ROOT = ROOT / "data"
sys.path.insert(0, str(APP))
import conflicts  # noqa: E402
import merge  # noqa: E402
import projects  # noqa: E402
import runtime  # noqa: E402
import store  # noqa: E402
import talent  # noqa: E402
import tasks  # noqa: E402
import worktrees  # noqa: E402

# 整套测试会跑上百次角色运行：把每分钟额度上限调高，别被 27 次/分钟卡住
runtime.set_quota_limit(100_000)


def new_db(tag="wt"):
    d = TMP_ROOT / f"tests-tmp-{tag}-{uuid.uuid4().hex[:8]}"
    d.mkdir(parents=True, exist_ok=True)
    path = d / "groups.json"
    store.save(path, store.default_doc())
    return d, path


class WorktreeFlow(unittest.TestCase):
    def setUp(self):
        self.dir, self.path = new_db()
        self.repo = self.dir / "repo"
        (self.repo / "src").mkdir(parents=True)
        (self.repo / "tests").mkdir()
        (self.repo / "src" / "poller.js").write_text("line1\nline2\nline3\n", encoding="utf-8")
        (self.repo / "tests" / "a.test.js").write_text("ok\n", encoding="utf-8")
        (self.repo / ".gitignore").write_text("node_modules/\n.attachments/\n", encoding="utf-8")
        worktrees._git(self.repo, ["init", "-q", "-b", "main"])
        worktrees._git(self.repo, ["config", "user.email", "a@b.c"])
        worktrees._git(self.repo, ["config", "user.name", "lab"])
        worktrees._git(self.repo, ["add", "-A"])
        worktrees._git(self.repo, ["commit", "-q", "-m", "init"])

        self.group = store.create_group(self.path, "modbus", str(self.repo), root=str(self.dir))
        self.gid = self.group["id"]
        card = {
            "name": "物联网后端组员", "industry": "iot", "family": "backend", "specialty": "iot",
            "seniority": "mid", "skills": ["Node.js"], "duties": ["实现", "交付 diff"],
            "cannot": ["不拆任务", "不评审"], "quote": "先跑通。", "tools": ["read", "write"],
        }
        self.iot = store.add_hired_role(
            self.path, talent.validate_card(store.all_role_cards(store.load(self.path)), card), self.gid
        )["role"]["id"]
        self.team = projects.create_team(self.path, {
            "groupId": self.gid, "kind": "backend", "leadId": "pm",
            "members": ["backend", "qa", self.iot],
            "ownership": {"src/**": ["backend", self.iot], "tests/**": "qa"},
        })
        store.set_group_worktree_mode(self.path, self.gid, True)
        store.set_paused(self.path, True)
        runtime.set_quota_limit(100_000)  # 别的用例可能把额度上限改回去了，这里再放宽一次
        self._real = runtime._run_process
        # 这套用例测的是手动 merge.py 机制；放开自动收尾会让任务在 QA 后自动 done。
        self._real_finish = runtime._finish_after_qa_pass
        runtime._finish_after_qa_pass = lambda *args, **kwargs: {"skipped": True}
        self.seen: list[tuple[str, str]] = []
        self.sessions_seen: list[tuple[str, str | None]] = []

    def tearDown(self):
        runtime._run_process = self._real
        runtime._finish_after_qa_pass = self._real_finish
        shutil.rmtree(self.dir, ignore_errors=True)

    # ── 工具 ──────────────────────────────────────────────────────────────
    def fake(self, text: str, write: dict[str, str] | None = None):
        def fake_run(group, role, prompt, session_id, timeout=None, model=None,
                     effort="off", run_id=None, data_path=None, beat=None):
            self.seen.append((role, str(group.get("workspace"))))
            self.sessions_seen.append((role, session_id))
            for rel, content in (write or {}).items():
                target = Path(group["workspace"]) / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            return {
                "text": text, "sessionId": f"sess-{role}", "requests": 1,
                "log": "", "usage": None,
            }

        runtime._run_process = fake_run

    def make_task(self, owner: str, files: list[str], title: str = "轮询"):
        task = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": title,
            "owner": owner, "leadId": "pm", "teamId": self.team["id"], "files": files,
        })["task"]
        return runtime.start_task(self.path, task["id"])["task"]

    def deliver(self, task_id: str, owner: str, content: str, rel: str = "src/poller.js"):
        """组员跑完并 RESULT。"""
        assign = next(
            m for m in store.find_group(store.load(self.path), self.gid)["messages"]
            if m.get("tag") == "ASSIGN" and m.get("to") == owner
            and m.get("text", "").find(task_id) >= 0
        )
        self.fake("RESULT: 改完了", {rel: content})
        runtime.run_role(self.path, self.gid, owner, f"任务 {task_id}", assign["id"],
                         entity_task_id=task_id)

    def pass_review_and_qa(self, task_id: str):
        doc = store.load(self.path)
        assign = next(
            m for m in store.find_group(doc, self.gid)["messages"]
            if m.get("tag") == "ASSIGN" and m.get("to") == "pm" and f"评审 {task_id}" in (m.get("text") or "")
        )
        self.fake("REVIEW: pass")
        runtime.run_role(self.path, self.gid, "pm", f"评审 {task_id}：交付", assign["id"])
        doc = store.load(self.path)
        assign = next(
            m for m in store.find_group(doc, self.gid)["messages"]
            if m.get("tag") == "ASSIGN" and m.get("to") == "qa" and f"验收 {task_id}" in (m.get("text") or "")
        )
        import evidence
        evidence.add_evidence(self.path, task_id, [{
            "type": "command", "command": "node --test", "exitCode": 0,
            "summary": "1 passed", "source": "machine",
        }], produced_by="backend", source="machine")
        self.fake("ACCEPT: pass\nnode --test 1 passed")
        runtime.run_role(self.path, self.gid, "qa", f"验收 {task_id}：跑测试", assign["id"])

    def merge_task(self, task_id: str) -> dict:
        merge.request_merge(self.path, task_id, {"by": "pm", "risk": "low"})
        approved = merge.approve_merge(self.path, task_id, True)
        return merge.execute_merge(self.path, approved["token"])

    # ── 1. 在个人 worktree 里干活，RESULT 后提交到分支 ─────────────────────
    def test_member_works_in_own_worktree_and_commits_on_result(self):
        task = self.make_task("backend", ["src/poller.js"])
        wt = worktrees.worktree_path(self.repo, "backend")
        self.assertTrue(wt.is_dir(), "起任务时应该建好组员的 worktree")
        self.assertEqual(self.seen, [])
        self.deliver(task["id"], "backend", "line1\nA\nline3\n")

        self.assertEqual(self.seen[-1], ("backend", str(wt)), "组员应该在个人 worktree 里跑")
        current = tasks.find_task(store.load(self.path), task["id"])
        self.assertEqual(current["status"], "review")
        commits = current["branch"]["commits"]
        self.assertEqual(len(commits), 1)
        self.assertEqual(current["branch"]["role"], "backend")
        # 主工作区没被动过，改动只在组员分支上
        self.assertEqual((self.repo / "src" / "poller.js").read_text(encoding="utf-8"), "line1\nline2\nline3\n")
        self.assertEqual((wt / "src" / "poller.js").read_text(encoding="utf-8"), "line1\nA\nline3\n")
        self.assertFalse(worktrees.is_dirty(self.repo))
        self.assertFalse(worktrees.is_dirty(wt))

    def test_lead_and_pm_stay_in_main_workspace(self):
        task = self.make_task("backend", ["src/poller.js"])
        self.deliver(task["id"], "backend", "line1\nA\nline3\n")
        self.pass_review_and_qa(task["id"])
        roles = [role for role, _ in self.seen]
        self.assertIn("pm", roles)
        self.assertIn("qa", roles)
        self.assertEqual(self.seen[-2], ("pm", str(self.repo)), "组长评审在主工作区")
        self.assertEqual(
            self.seen[-1], ("qa", str(worktrees.worktree_path(self.repo, "backend"))),
            "QA 验收应该在任务 owner 的 worktree 里跑",
        )
        self.assertEqual(tasks.find_task(store.load(self.path), task["id"])["status"], "merge")

    # ── 2. 合并 = cherry-pick 到基线 ──────────────────────────────────────
    def test_merge_cherry_picks_task_commits(self):
        task = self.make_task("backend", ["src/poller.js"])
        self.deliver(task["id"], "backend", "line1\nA\nline3\n")
        self.pass_review_and_qa(task["id"])
        result = self.merge_task(task["id"])
        self.assertEqual(result["mode"], "branch")
        self.assertEqual((self.repo / "src" / "poller.js").read_text(encoding="utf-8"), "line1\nA\nline3\n")
        current = tasks.find_task(store.load(self.path), task["id"])
        self.assertEqual(current["status"], "done")
        self.assertEqual(current["merge"]["state"], "merged")
        # 组员分支同步回基线，worktree 里就是基线内容
        self.assertTrue(result["sync"]["ok"])
        self.assertEqual(
            (worktrees.worktree_path(self.repo, "backend") / "src" / "poller.js").read_text(encoding="utf-8"),
            "line1\nA\nline3\n",
        )

    # ── 3. 两个人同时改同一个文件 ─────────────────────────────────────────
    def test_two_members_same_file_merge_conflict_flow(self):
        first = self.make_task("backend", ["src/poller.js"], "A 改轮询")
        self.deliver(first["id"], "backend", "line1\nA\nline3\n")
        second = self.make_task(self.iot, ["src/poller.js"], "B 改轮询")
        self.deliver(second["id"], self.iot, "line1\nB\nline3\n")
        # 两人都提交到了各自的分支，主工作区仍然干净
        self.assertFalse(worktrees.is_dirty(self.repo))
        self.assertEqual(
            (worktrees.worktree_path(self.repo, self.iot) / "src" / "poller.js").read_text(encoding="utf-8"),
            "line1\nB\nline3\n",
        )

        self.pass_review_and_qa(first["id"])
        self.assertEqual(self.merge_task(first["id"])["sha"] is not None, True)
        self.pass_review_and_qa(second["id"])
        result = self.merge_task(second["id"])
        self.assertTrue(result["conflict"])
        self.assertEqual(result["files"], ["src/poller.js"])
        current = tasks.find_task(store.load(self.path), second["id"])
        self.assertEqual(current["status"], "conflict")
        self.assertTrue(worktrees.cherry_pick_in_progress(self.repo))

        # BOSS 授权 → 组长在主工作区解冲突 → 提交
        conflicts.authorize(self.path, second["id"], True)
        (self.repo / "src" / "poller.js").write_text("line1\nA+B\nline3\n", encoding="utf-8")
        resolved = conflicts.submit(self.path, second["id"], "保留双方意图", by="pm")
        self.assertFalse(resolved["paused"])
        self.assertFalse(worktrees.cherry_pick_in_progress(self.repo))
        self.assertEqual((self.repo / "src" / "poller.js").read_text(encoding="utf-8"), "line1\nA+B\nline3\n")
        current = tasks.find_task(store.load(self.path), second["id"])
        self.assertEqual(current["status"], "review")
        self.assertEqual(current["merge"]["state"], "resolved")

        # 复核 → QA → 再合并：已经在基线上了，不能把组员版本盖回去
        self.pass_review_and_qa(second["id"])
        again = self.merge_task(second["id"])
        self.assertEqual((self.repo / "src" / "poller.js").read_text(encoding="utf-8"), "line1\nA+B\nline3\n")
        self.assertEqual(tasks.find_task(store.load(self.path), second["id"])["status"], "done")

    def test_rejected_conflict_aborts_cherry_pick(self):
        first = self.make_task("backend", ["src/poller.js"], "A")
        self.deliver(first["id"], "backend", "line1\nA\nline3\n")
        second = self.make_task(self.iot, ["src/poller.js"], "B")
        self.deliver(second["id"], self.iot, "line1\nB\nline3\n")
        self.pass_review_and_qa(first["id"])
        self.merge_task(first["id"])
        self.pass_review_and_qa(second["id"])
        self.assertTrue(self.merge_task(second["id"])["conflict"])
        conflicts.authorize(self.path, second["id"], False)
        self.assertFalse(worktrees.cherry_pick_in_progress(self.repo))
        self.assertEqual((self.repo / "src" / "poller.js").read_text(encoding="utf-8"), "line1\nA\nline3\n")
        self.assertEqual(tasks.find_task(store.load(self.path), second["id"])["status"], "running")

    # ── 4. 认领互斥只在同一个人之间 ───────────────────────────────────────
    def test_same_file_claim_rules(self):
        self.make_task("backend", ["src/poller.js"])
        # 另一个组员可以同时认领同一个文件
        other = tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "B 也改",
            "owner": self.iot, "leadId": "pm", "teamId": self.team["id"],
            "files": ["src/poller.js"], "status": "queued",
        })["task"]
        self.assertEqual(other["owner"], self.iot)
        # 同一个人再认领同一个文件仍然不行
        with self.assertRaises(store.StoreError) as ctx:
            tasks.create_task(self.path, {
                "groupId": self.gid, "kind": "implementation", "title": "backend 再改",
                "owner": "backend", "leadId": "pm", "teamId": self.team["id"],
                "files": ["src/poller.js"], "status": "queued",
            })
        self.assertEqual(ctx.exception.code, "TASK_FILE_CLAIMED")

    def test_shared_mode_still_blocks_other_owners(self):
        store.set_group_worktree_mode(self.path, self.gid, False)
        tasks.create_task(self.path, {
            "groupId": self.gid, "kind": "implementation", "title": "A",
            "owner": "backend", "leadId": "pm", "teamId": self.team["id"],
            "files": ["src/poller.js"], "status": "queued",
        })
        with self.assertRaises(store.StoreError) as ctx:
            tasks.create_task(self.path, {
                "groupId": self.gid, "kind": "implementation", "title": "B",
                "owner": self.iot, "leadId": "pm", "teamId": self.team["id"],
                "files": ["src/poller.js"], "status": "queued",
            })
        self.assertEqual(ctx.exception.code, "TASK_FILE_CLAIMED")

    # ── 5. 多 owner 归属 ─────────────────────────────────────────────────
    def test_multiple_owners_can_be_assigned(self):
        task = self.make_task(self.iot, ["src/poller.js"])
        self.assertEqual(task["owner"], self.iot)
        with self.assertRaises(store.StoreError) as ctx:
            tasks.create_task(self.path, {
                "groupId": self.gid, "kind": "implementation", "title": "qa 改源码",
                "owner": "qa", "leadId": "pm", "teamId": self.team["id"],
                "files": ["src/other.js"], "status": "queued",
            })
        self.assertEqual(ctx.exception.code, "TASK_FILE_OWNERSHIP")

    # ── 6. 会话按工作目录分开记（DSH 会话绑定创建时的目录） ───────────────
    def test_sessions_are_per_workdir(self):
        # 老数据：三个角色的会话都是在主工作区建的
        store.bind_role_session(self.path, self.gid, "backend", "sess-main-backend", "headless")
        store.bind_role_session(self.path, self.gid, "qa", "sess-main-qa", "headless")
        store.bind_role_session(self.path, self.gid, "pm", "sess-main-pm", "headless")
        wt = str(worktrees.worktree_path(self.repo, "backend"))

        first = self.make_task("backend", ["src/poller.js"], "A")
        self.deliver(first["id"], "backend", "line1\nA\nline3\n")
        self.assertEqual(
            self.sessions_seen[-1], ("backend", None),
            "worktree 里不能沿用主工作区建的会话（dsh 会拒绝）",
        )
        member = self.member("backend")
        self.assertEqual(member["sessionId"], "sess-backend")
        self.assertEqual(member["sessionDir"], wt)
        self.assertEqual(member["sessions"], {wt: "sess-backend"})

        # 同一个 worktree 再跑：续自己的会话
        second = self.make_task("backend", ["src/other.js"], "A2")
        self.deliver(second["id"], "backend", "x\n", rel="src/other.js")
        self.assertEqual(self.sessions_seen[-1], ("backend", "sess-backend"))

        # QA 验收在 backend 的 worktree 里跑：同样不能沿用主工作区的会话
        self.pass_review_and_qa(first["id"])
        self.assertEqual([row for row in self.sessions_seen if row[0] == "qa"][-1], ("qa", None))
        self.assertEqual(self.member("qa")["sessions"], {wt: "sess-qa"})
        # 组长在主工作区：继续用主工作区的会话
        self.assertEqual([row for row in self.sessions_seen if row[0] == "pm"][-1], ("pm", "sess-main-pm"))

    def member(self, role: str) -> dict:
        group = store.find_group(store.load(self.path), self.gid)
        return next(m for m in group["members"] if m["role"] == role)

    def test_qa_worktree_sees_delivered_commits(self):
        first = self.make_task("backend", ["src/poller.js"], "A")
        self.deliver(first["id"], "backend", "line1\nA\nline3\n")
        self.assertEqual(tasks.find_task(store.load(self.path), first["id"])["status"], "review")

        # QA 自己的任务：在自己的 worktree 里写测试，要能看到 backend 已交付、还没合并的改动
        qa_task = self.make_task("qa", ["tests/a.test.js"], "补测试")
        assign = next(
            m for m in store.find_group(store.load(self.path), self.gid)["messages"]
            if m.get("tag") == "ASSIGN" and m.get("to") == "qa"
            and qa_task["id"] in (m.get("text") or "")
        )
        self.fake("RESULT: 写完了", {"tests/a.test.js": "test('a', () => {});\n"})
        runtime.run_role(self.path, self.gid, "qa", f"任务 {qa_task['id']}", assign["id"],
                         entity_task_id=qa_task["id"])
        qa_wt = worktrees.worktree_path(self.repo, "qa")
        self.assertEqual(self.seen[-1], ("qa", str(qa_wt)))
        self.assertEqual(
            (qa_wt / "src" / "poller.js").read_text(encoding="utf-8"), "line1\nA\nline3\n",
            "QA 的 worktree 应该能看到 backend 已交付的改动",
        )
        # QA 的改动只提交在 dev/qa 上，不影响别人
        self.assertEqual(
            (qa_wt / "tests" / "a.test.js").read_text(encoding="utf-8"), "test('a', () => {});\n"
        )
        self.assertEqual(
            (worktrees.worktree_path(self.repo, "backend") / "tests" / "a.test.js").read_text(encoding="utf-8"),
            "ok\n",
        )

    # ── 7. 仓库没提交时把话说清楚 ─────────────────────────────────────────
    def test_repo_without_commit_is_rejected(self):
        empty = self.dir / "empty"
        empty.mkdir()
        worktrees._git(empty, ["init", "-q", "-b", "main"])
        group = store.create_group(self.path, "空仓库", str(empty), root=str(self.dir))
        projects.create_team(self.path, {
            "groupId": group["id"], "kind": "backend", "leadId": "pm", "members": ["backend"],
            "ownership": {"src/**": "backend"},
        })
        store.set_group_worktree_mode(self.path, group["id"], True)
        task = tasks.create_task(self.path, {
            "groupId": group["id"], "kind": "implementation", "title": "改",
            "owner": "backend", "leadId": "pm", "teamId": "team-2", "files": ["src/a.js"],
        })["task"]
        with self.assertRaises(store.StoreError) as ctx:
            runtime.start_task(self.path, task["id"])
        self.assertEqual(ctx.exception.code, "WORKSPACE_NO_COMMIT")


if __name__ == "__main__":
    unittest.main()
