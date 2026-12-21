"""模型分级路由：付费角色的简单活交给免费模型（不联网，_run_process 用假实现）。"""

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


class RoutingUnit(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="route-"))
        self.path = self.tmp / "groups.json"
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        doc = store.default_doc()
        store.save(self.path, doc)
        group = store.create_group(self.path, "路由测试", str(self.ws), root=str(self.tmp))
        doc = store.load(self.path)
        doc["settings"]["roleModels"] = {"qa": "deepseek-flash"}
        doc["settings"]["modelRouting"] = {
            "enabled": True, "cheapModel": "JAI-WORK", "exemptRoles": [],
        }
        store.save(self.path, doc)
        self.doc = store.load(self.path)
        self.group = store.find_group(self.doc, group["id"])
        self.member = next(m for m in self.group["members"] if m["role"] == "qa")
        task = tasks.create_task(self.path, {
            "groupId": group["id"], "kind": "implementation", "title": "路由测试任务",
            "owner": "qa", "files": ["README.md"], "status": "queued",
        })
        self.task_id = task["task"]["id"]
        assign = store.append_message(
            self.path, group["id"], "cto", "qa", "任务：按指令自测", tag="ASSIGN",
        )
        self.assign_id = assign["id"]
        self.calls = []
        self.fail_first_free = False
        self._real = runtime._run_process

        def fake(group, role, prompt, session_id, timeout, model, effort, **kwargs):
            self.calls.append({"model": model, "session": session_id, "prompt": prompt})
            if self.fail_first_free and model == "JAI-WORK" and len(self.calls) == 1:
                raise RuntimeError("模型调用失败：模拟")
            return {
                "text": "ACTION: 看过了，下一步继续",
                "sessionId": f"session-{len(self.calls)}",
                "usage": {}, "events": 1, "requests": 1, "log": "",
                "model": model, "provider": runtime.provider_for(model),
                "reasoningEffort": effort, "writes": [], "toolCalls": [],
            }

        runtime._run_process = fake
        self.addCleanup(lambda: setattr(runtime, "_run_process", self._real))

    def run_role(self, text, task_id=None):
        doc = store.load(self.path)
        group = store.find_group(doc, self.group["id"])
        member = next(m for m in group["members"] if m["role"] == "qa")
        return runtime._execute(self.path, group, "qa", text,
                                task_id or self.assign_id, member)

    def test_simple_task_uses_free_model(self):
        self.run_role("读一下 README.md 第一行，回报给我")
        self.assertEqual(self.calls[-1]["model"], "JAI-WORK")

    def test_complex_task_keeps_paid_model(self):
        self.run_role("分析并修复登录接口的并发问题")
        self.assertEqual(self.calls[-1]["model"], "deepseek-flash")

    def test_force_markers(self):
        self.run_role("[付费] 跑一下测试")
        self.assertEqual(self.calls[-1]["model"], "deepseek-flash")
        self.run_role("[免费] 重构登录逻辑")
        self.assertEqual(self.calls[-1]["model"], "JAI-WORK")

    def test_free_runs_get_their_own_session(self):
        self.run_role("读一下 README.md 第一行")
        self.run_role("统计一下 tests 目录有几个文件")
        self.assertIsNone(self.calls[0]["session"])
        self.assertEqual(self.calls[1]["session"], "session-1")  # 免费活复用免费会话
        doc = store.load(self.path)
        group = store.find_group(doc, self.group["id"])
        member = next(m for m in group["members"] if m["role"] == "qa")
        keys = sorted((member.get("sessions") or {}).keys())
        self.assertEqual(len(keys), 1)
        self.assertTrue(keys[0].endswith("|free"))
        # 复杂活另开付费会话，不复用免费会话
        self.run_role("分析并修复并发问题")
        doc = store.load(self.path)
        group = store.find_group(doc, self.group["id"])
        member = next(m for m in group["members"] if m["role"] == "qa")
        self.assertEqual(len(member.get("sessions") or {}), 2)

    def test_free_failure_escalates_to_paid(self):
        self.fail_first_free = True
        self.run_role("读一下 README.md 第一行")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[0]["model"], "JAI-WORK")
        self.assertEqual(self.calls[1]["model"], "deepseek-flash")

    def test_routing_can_be_disabled(self):
        doc = store.load(self.path)
        doc["settings"]["modelRouting"] = {"enabled": False}
        store.save(self.path, doc)
        self.run_role("读一下 README.md 第一行")
        self.assertEqual(self.calls[-1]["model"], "deepseek-flash")

    def test_exempt_roles_always_paid(self):
        doc = store.load(self.path)
        doc["settings"]["modelRouting"] = {
            "enabled": True, "cheapModel": "JAI-WORK", "exemptRoles": ["qa"],
        }
        store.save(self.path, doc)
        self.run_role("读一下 README.md 第一行")
        self.assertEqual(self.calls[-1]["model"], "deepseek-flash")

    def test_free_model_is_not_routed(self):
        doc = store.load(self.path)
        doc["settings"]["roleModels"] = {"qa": "JAI-WORK"}
        store.save(self.path, doc)
        self.run_role("读一下 README.md 第一行")
        self.assertEqual(self.calls[-1]["model"], "JAI-WORK")
        self.assertEqual(len(self.calls), 1)


class ProviderMappingUnit(unittest.TestCase):
    """付费模型统一走 OpenCode Go：规范 ID 和老名字都要落到同一个 provider。"""

    def test_paid_models_route_to_opencode_go(self):
        for model in (
            "deepseek-flash",
            "deepseek-v4.1-flash",
            "deepseek-v4-pro",
            "MiniMax-M4",
            "minimax-m4",
            "MiniMax-M3.1-Flash",
        ):
            self.assertEqual(runtime.provider_for(model), "opencode-go", model)

    def test_old_names_map_to_opencode_ids(self):
        self.assertEqual(runtime.served_model("deepseek-flash"), "deepseek-v4.1-flash")
        self.assertEqual(runtime.served_model("MiniMax-M4"), "minimax-m4")
        self.assertEqual(runtime.served_model("deepseek-v4-pro"), "deepseek-v4-pro")

    def test_unmapped_models_keep_old_providers(self):
        self.assertEqual(runtime.provider_for("JAI-WORK"), "jai")
        self.assertEqual(runtime.provider_for("MiniMax-M2.7"), "m4")
        self.assertEqual(runtime.provider_for("deepseek-chat"), "deepseek-account")

    def test_off_effort_becomes_high_on_opencode_go(self):
        self.assertEqual(runtime.effective_reasoning_effort("opencode-go", "off"), "high")
        self.assertEqual(runtime.effective_reasoning_effort("opencode-go", ""), "high")
        self.assertEqual(runtime.effective_reasoning_effort("opencode-go", "high"), "high")
        # 其他 provider 不受影响
        self.assertEqual(runtime.effective_reasoning_effort("jai", "off"), "off")
        self.assertEqual(runtime.effective_reasoning_effort("deepseek-account", "off"), "off")


if __name__ == "__main__":
    unittest.main()
