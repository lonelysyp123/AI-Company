"""群附件：CTO（其他角色同样可用）通过 ATTACH 行把工作区文件发成群附件。"""

import shutil
import sys
import threading
import unittest
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
TMP_ROOT = ROOT / "data"
sys.path.insert(0, str(APP))
import runtime  # noqa: E402
import server  # noqa: E402
import store  # noqa: E402


class RoleAttachments(unittest.TestCase):
    def setUp(self):
        self.dir = TMP_ROOT / f"tests-tmp-roleattach-{uuid.uuid4().hex[:8]}"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "groups.json"
        store.save(self.path, store.default_doc())
        self.ws = self.dir / "ws"
        (self.ws / "docs" / "company").mkdir(parents=True)
        (self.ws / "docs" / "company" / "结项报告.md").write_text(
            "# 结项报告\n内容\n", encoding="utf-8"
        )
        self.group = store.create_group(
            self.path, "储能数据分析平台", str(self.ws), root=str(self.dir)
        )
        self.gid = self.group["id"]
        store.set_paused(self.path, True)
        self._real = runtime._run_process

    def tearDown(self):
        runtime._run_process = self._real
        shutil.rmtree(self.dir, ignore_errors=True)

    def fake(self, text):
        def fake_run(group, role, prompt, session_id, timeout=None, model=None,
                     effort="off", run_id=None, data_path=None, beat=None):
            return {
                "text": text, "sessionId": f"sess-{role}", "requests": 1,
                "log": "", "usage": None,
            }
        runtime._run_process = fake_run

    def test_cto_sends_workspace_doc_as_group_attachment(self):
        self.fake("RESULT: 结项文档如下，请审阅。\nATTACH: docs/company/结项报告.md")
        runtime.run_role(self.path, self.gid, "cto", "把结项文档发出来我看一下")
        doc = store.load(self.path)
        group = store.find_group(doc, self.gid)
        message = group["messages"][-1]
        self.assertEqual(message["from"], "cto")
        self.assertEqual(message["to"], "user")
        self.assertEqual(len(message.get("attachments") or []), 1)
        attachment = message["attachments"][0]
        self.assertEqual(attachment["name"], "结项报告.md")
        self.assertEqual(attachment["url"], "/api/attachments/" + attachment["id"])
        self.assertNotIn("ATTACH:", message["text"])
        self.assertIn("结项文档如下", message["text"])
        record = next(item for item in doc["attachments"] if item["id"] == attachment["id"])
        self.assertEqual(record["messageId"], message["id"])
        self.assertTrue(Path(attachment["localPath"]).is_file())
        self.assertTrue(Path(record["path"]).is_file())

    def test_outside_workspace_and_missing_file_are_rejected_with_note(self):
        (self.dir / "secret.txt").write_text("secret", encoding="utf-8")
        self.fake(
            "RESULT: 见附件\nATTACH: ../secret.txt\nATTACH: docs/company/不存在.md"
        )
        runtime.run_role(self.path, self.gid, "cto", "发附件")
        doc = store.load(self.path)
        message = store.find_group(doc, self.gid)["messages"][-1]
        self.assertFalse(message.get("attachments"))
        self.assertIn("附件添加失败", message["text"])
        self.assertIn("只能发送当前群工作区内的文件", message["text"])
        self.assertIn("文件不存在", message["text"])
        self.assertEqual(doc.get("attachments") or [], [])

    def test_more_than_max_attachments_only_first_five_sent(self):
        for index in range(7):
            (self.ws / "docs" / f"附件{index}.md").write_text(f"doc {index}\n", encoding="utf-8")
        lines = ["RESULT: 全部附件如下"] + [f"ATTACH: docs/附件{i}.md" for i in range(7)]
        self.fake("\n".join(lines))
        runtime.run_role(self.path, self.gid, "cto", "把附件都发出来")
        doc = store.load(self.path)
        message = store.find_group(doc, self.gid)["messages"][-1]
        self.assertEqual(len(message.get("attachments") or []), 5)
        self.assertIn("最多 5 个附件", message["text"])

    def test_chinese_named_attachment_can_be_downloaded(self):
        """中文文件名不能把 HTTP 头编码爆掉：RFC 5987 filename* + ASCII 兜底。"""
        self.fake("RESULT: 结项报告\nATTACH: docs/company/结项报告.md")
        runtime.run_role(self.path, self.gid, "cto", "发结项报告")
        doc = store.load(self.path)
        message = store.find_group(doc, self.gid)["messages"][-1]
        attachment = (message.get("attachments") or [])[0]
        httpd = server.Server(("127.0.0.1", 0), self.path, str(ROOT.parent), False)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{httpd.server_address[1]}{attachment['url']}"
            with urllib.request.urlopen(url, timeout=10) as res:
                body = res.read().decode("utf-8")
                self.assertEqual(res.status, 200)
                disposition = res.headers.get("Content-Disposition") or ""
                self.assertEqual(body.replace("\r\n", "\n"), "# 结项报告\n内容\n")
                self.assertIn("filename*=UTF-8''", disposition)
                self.assertIn(
                    urllib.parse.quote("结项报告.md", safe=""), disposition
                )
                disposition.encode("latin-1")  # 头必须仍可被 HTTP 服务器编码
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
