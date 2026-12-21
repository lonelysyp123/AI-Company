"""委派（包工头模式）：角色写工单 → 免费模型执行 → 编排器跑验收 → 结果回灌。"""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
sys.path.insert(0, str(APP))

import runtime  # noqa: E402
import store  # noqa: E402
import tasks  # noqa: E402


def make_result(text: str, session: str, model: str = "deepseek-flash"):
    return {
        "text": text, "sessionId": session, "usage": {}, "events": 1,
        "requests": 1, "log": "", "model": model,
        "provider": runtime.provider_for(model), "reasoningEffort": "off",
        "writes": [], "toolCalls": [],
    }


DELEGATE_OK = """DELEGATE:
goal: 把 hello.txt 改名成 hi.txt
context: 文件在仓库根目录
do: 1) git mv hello.txt hi.txt
constraints: 不改其他文件
acceptance: python -c "import os,sys; sys.exit(0 if os.path.exists('hi.txt') else 1)"
files: hello.txt
"""


class DelegateParse(unittest.TestCase):
    def test_parse_full(self):
        spec = runtime.parse_delegate(DELEGATE_OK)
        self.assertIsNotNone(spec)
        self.assertEqual(spec["goal"], "把 hello.txt 改名成 hi.txt")
        self.assertIn("git mv", spec["do"])
        self.assertIn("acceptance", spec)

    def test_parse_none(self):
        self.assertIsNone(runtime.parse_delegate("RESULT: 做完了"))

    def test_validate_missing_acceptance(self):
        spec = runtime.parse_delegate("DELEGATE:\ngoal: x\ndo: 1) y\n")
        self.assertIn("acceptance", runtime.validate_delegate(spec))

    def test_validate_too_many_files(self):
        spec = runtime.parse_delegate(
            "DELEGATE:\ngoal: x\ndo: 1) y\nacceptance: echo ok\nfiles: a,b,c,d\n"
        )
        self.assertIn("文件", runtime.validate_delegate(spec))

    def test_acceptance_runs(self):
        result = runtime.run_acceptance("echo ok", str(ROOT))
        self.assertTrue(result["ok"])
        self.assertIn("ok", result["output"])
        failed = runtime.run_acceptance("exit 1", str(ROOT))
        self.assertFalse(failed["ok"])


class DelegateFlow(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="delegate-"))
        self.path = self.tmp / "groups.json"
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        store.save(self.path, store.default_doc())
        group = store.create_group(self.path, "委派测试", str(self.ws), root=str(self.tmp))
        doc = store.load(self.path)
        doc["settings"]["roleModels"] = {"qa": "deepseek-flash"}
        doc["settings"]["delegation"] = {"enabled": True, "maxPerTask": 3}
        store.save(self.path, doc)
        tasks.create_task(self.path, {
            "groupId": group["id"], "kind": "implementation", "title": "委派测试",
            "owner": "qa", "files": ["hello.txt"], "status": "queued",
        })
        assign = store.append_message(
            self.path, group["id"], "cto", "qa", "任务：按指令自测", tag="ASSIGN",
        )
        self.assign_id = assign["id"]
        self.group_id = group["id"]
        self.calls = []
        self.paid_turns = 0
        self.free_reply = make_result("RESULT: 已改名", "session-free", "JAI-WORK")
        self.paid_reply = make_result("RESULT: 完成，验收通过", "session-paid")
        self.always_delegate = False
        self._real_run = runtime._run_process
        self._real_accept = runtime.run_acceptance

        def fake_run(group, role, prompt, session_id, timeout, model, effort, **kwargs):
            self.calls.append({"role": role, "model": model, "prompt": prompt})
            if str(role).endswith("-delegate"):
                return dict(self.free_reply)
            self.paid_turns += 1
            if self.always_delegate or self.paid_turns == 1:
                return dict(self.paid_reply, text=DELEGATE_OK, sessionId=f"session-{self.paid_turns}")
            return dict(self.paid_reply, sessionId=f"session-{self.paid_turns}")

        runtime._run_process = fake_run
        runtime.run_acceptance = lambda command, cwd: {"ok": True, "code": 0, "output": "PASS"}
        self.addCleanup(lambda: setattr(runtime, "_run_process", self._real_run))
        self.addCleanup(lambda: setattr(runtime, "run_acceptance", self._real_accept))

    def run_role(self):
        doc = store.load(self.path)
        group = store.find_group(doc, self.group_id)
        member = next(m for m in group["members"] if m["role"] == "qa")
        return runtime._execute(self.path, group, "qa", "把 hello.txt 改名成 hi.txt",
                                self.assign_id, member)

    def test_delegate_then_finish(self):
        result = self.run_role()
        models = [c["model"] for c in self.calls]
        self.assertEqual(models, ["deepseek-flash", "JAI-WORK", "deepseek-flash"])
        self.assertIn("DELEGATE:", self.calls[0]["prompt"])
        self.assertIn("验收结果：PASS", self.calls[-1]["prompt"])
        self.assertEqual(result["messages"][-1]["tag"], "RESULT")
        events = [a for a in store.read_audit(self.path, 20) if a.get("event") == "delegate.end"]
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0]["ok"])

    def test_delegate_budget_is_three(self):
        self.always_delegate = True
        with self.assertRaises(RuntimeError):
            self.run_role()
        free_calls = [c for c in self.calls if c["role"].endswith("-delegate")]
        self.assertEqual(len(free_calls), 3)
        starts = [a for a in store.read_audit(self.path, 50) if a.get("event") == "delegate.start"]
        self.assertEqual(len(starts), 3)

    def test_delegation_can_be_disabled(self):
        doc = store.load(self.path)
        doc["settings"]["delegation"] = {"enabled": False, "maxPerTask": 3}
        store.save(self.path, doc)
        # 关掉后不会跑免费模型；模型仍吐 DELEGATE 时，群里只留一句提示，不贴工单原文
        result = self.run_role()
        self.assertFalse([c for c in self.calls if c["role"].endswith("-delegate")])
        last = result["messages"][-1]
        self.assertEqual(last["tag"], "CLARIFY")
        self.assertNotIn("DELEGATE", last["text"])


    def test_free_model_roles_get_no_helper(self):
        # 本来就跑免费模型的角色（如后端研发）不配免费帮手
        doc = store.load(self.path)
        doc["settings"]["roleModels"] = {"qa": "JAI-WORK"}
        store.save(self.path, doc)
        result = self.run_role()
        self.assertFalse([c for c in self.calls if c["role"].endswith("-delegate")])
        self.assertNotIn("如果任务里有适合交给免费执行助手", self.calls[0]["prompt"])
        self.assertEqual(result["messages"][-1]["tag"], "CLARIFY")


class DelegatePrompting(unittest.TestCase):
    """A/B/C：委派是合法标签、不算派子代理、每步有预算提醒、委派后有正反馈。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="delegprompt-"))
        self.path = self.tmp / "groups.json"
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        store.save(self.path, store.default_doc())
        group = store.create_group(self.path, "提示测试", str(self.ws), root=str(self.tmp))
        doc = store.load(self.path)
        doc["settings"]["roleModels"] = {"qa": "deepseek-flash", "backend": "JAI-WORK"}
        store.save(self.path, doc)
        self.doc = store.load(self.path)
        self.group = store.find_group(self.doc, group["id"])

    def test_rules_say_delegate_is_a_legal_tag(self):
        rules = runtime.DELEGATE_RULES.format(limit=3)
        plain = rules.replace("**", "")
        self.assertIn("DELEGATE 是合法的第一行标签", plain)
        self.assertIn("不是派子代理", plain)

    def test_role_prompt_allows_delegate_and_explains(self):
        text = runtime._prompt(self.group, "qa", "第 1 步", None, self.doc)
        self.assertIn("DELEGATE:", text)
        self.assertIn("不算派子代理", text)

    def test_budget_nudge_only_for_paid_roles(self):
        paid = runtime._budget_nudge(self.doc, "qa", 12, 40)
        self.assertIn("已用 12 次请求", paid)
        self.assertIn("还剩 28", paid)
        self.assertIn("DELEGATE", paid)
        self.assertEqual(runtime._budget_nudge(self.doc, "backend", 12, 40), "")

    def test_followup_rewards_saving(self):
        spec = {"goal": "x", "do": "y", "acceptance": "echo ok"}
        text = runtime._delegate_followup(
            spec, "RESULT: 改完了", None,
            {"ok": True, "code": 0, "output": "ok"},
            {"used": 1, "limit": 3}, saved=2,
        )
        self.assertIn("省下 2 次", text)
        no_save = runtime._delegate_followup(
            spec, "RESULT: 改完了", None,
            {"ok": True, "code": 0, "output": "ok"},
            {"used": 1, "limit": 3}, saved=0,
        )
        self.assertNotIn("省下", no_save)


if __name__ == "__main__":
    unittest.main()
