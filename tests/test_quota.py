"""额度只统计免费模型的请求；付费模型不占额度。"""

import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

import runtime  # noqa: E402
import store  # noqa: E402


class QuotaOnlyFree(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="quota-"))
        self.path = self.tmp / "groups.json"
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        store.save(self.path, store.default_doc())
        group = store.create_group(self.path, "额度测试", str(self.ws), root=str(self.tmp))
        doc = store.load(self.path)
        doc["settings"]["roleModels"] = {"qa": "deepseek-flash"}
        store.save(self.path, doc)
        self.gid = group["id"]
        self._limit = runtime._quota_limit
        runtime.set_quota_limit(27)
        runtime._stamps.clear()
        runtime._running.clear()

    def tearDown(self):
        runtime._stamps.clear()
        runtime._running.clear()
        runtime.set_quota_limit(self._limit)

    def test_is_free_model(self):
        doc = store.load(self.path)
        self.assertTrue(runtime._is_free_model(doc, "JAI-WORK"))
        self.assertFalse(runtime._is_free_model(doc, "deepseek-flash"))
        self.assertFalse(runtime._is_free_model(doc, "deepseek-v4-pro"))
        self.assertFalse(runtime._is_free_model(doc, ""))

    def test_paid_role_does_not_consume_quota(self):
        runtime._reserve(self.path, self.gid, "qa", None)
        self.assertEqual(runtime.quota_state()["used"], 0)
        runtime._finish(self.path, self.gid, "qa", f"{self.gid}:qa")

    def test_free_role_consumes_quota(self):
        runtime._reserve(self.path, self.gid, "backend", None)
        self.assertEqual(runtime.quota_state()["used"], 1)
        runtime._finish(self.path, self.gid, "backend", f"{self.gid}:backend")

    def test_paid_role_not_blocked_when_quota_is_full(self):
        runtime.set_quota_limit(1)
        runtime._stamps.append(time.monotonic())
        runtime._reserve(self.path, self.gid, "qa", None)   # 付费：照常放行
        runtime._finish(self.path, self.gid, "qa", f"{self.gid}:qa")
        with self.assertRaises(runtime.RuntimeErrorBusy):
            runtime._reserve(self.path, self.gid, "backend", None)  # 免费：被额度挡住

    def test_queue_head_matches_dequeue_order(self):
        store.enqueue(self.path, self.gid, "qa", "role",
                      {"instruction": "x", "taskId": None}, 2)
        store.enqueue(self.path, self.gid, "backend", "role",
                      {"instruction": "y", "taskId": None}, 1)
        head = runtime._queue_head(store.load(self.path))
        self.assertEqual(head["role"], "backend")

    def test_delegate_refused_when_free_quota_is_full(self):
        runtime.set_quota_limit(1)
        runtime._stamps.append(time.monotonic())
        calls = []
        real = runtime._run_process
        runtime._run_process = lambda *a, **k: calls.append(a) or {}
        try:
            spec = {
                "goal": "x", "do": "y", "acceptance": "echo ok",
            }
            text, error, requests = runtime._run_delegate(
                {"workspace": str(self.ws), "id": self.gid}, "pm", spec, "JAI-WORK"
            )
        finally:
            runtime._run_process = real
        self.assertEqual(calls, [])
        self.assertIn("额度", error or "")
        self.assertEqual(requests, 0)

    def test_task_request_budget_is_configurable(self):
        doc = store.load(self.path)
        self.assertEqual(store.merge_settings(doc)["maxRequestsPerTask"], 40)
        settings = store.update_settings(
            self.path, None, None, max_requests_per_task=80
        )
        self.assertEqual(settings["maxRequestsPerTask"], 80)
        with self.assertRaises(store.StoreError):
            store.update_settings(self.path, None, None, max_requests_per_task=5)


if __name__ == "__main__":
    unittest.main()
