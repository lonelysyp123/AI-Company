"""M5.7 回归：附件上传、类型校验、文本抽取、消息引用、agent 可见路径。"""

import json
import shutil
import sys
import threading
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import unittest

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
TMP_ROOT = ROOT / "data"
sys.path.insert(0, str(APP))
import attachments  # noqa: E402
import runtime  # noqa: E402
import server  # noqa: E402
import store  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


def new_db(tag="m5g"):
    d = TMP_ROOT / f"tests-tmp-{tag}-{uuid.uuid4().hex[:8]}"
    d.mkdir(parents=True, exist_ok=True)
    path = d / "groups.json"
    store.save(path, store.default_doc())
    return d, path


def multipart(fields: dict, files: list[tuple[str, str, bytes]]):
    boundary = "----vc" + uuid.uuid4().hex
    chunks = []
    for key, value in fields.items():
        chunks.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{value}\r\n".encode()
        )
    for filename, ctype, data in files:
        chunks.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"files\"; "
            f"filename=\"{filename}\"\r\nContent-Type: {ctype}\r\n\r\n".encode() + data + b"\r\n"
        )
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


class AttachmentHttp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir, cls.path = new_db("http")
        cls.ws = cls.dir / "ws"
        cls.ws.mkdir()
        cls.group = store.create_group(cls.path, "项目", str(cls.ws), root=str(cls.dir))
        cls.httpd = server.Server(("127.0.0.1", 0), cls.path, str(ROOT.parent), False)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        shutil.rmtree(cls.dir, ignore_errors=True)

    def http(self, method, endpoint, body=None, ctype="application/json"):
        data = body
        if isinstance(body, (dict, list)):
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{endpoint}", data,
            {"Content-Type": ctype} if data else {}, method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as res:
                return res.status, res.read(), dict(res.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), dict(exc.headers)

    def upload(self, filename, data, ctype="image/png"):
        body, ctype_header = multipart({"groupId": self.group["id"]}, [(filename, ctype, data)])
        return self.http("POST", "/api/attachments", body, ctype_header)

    def test_upload_and_serve_png(self):
        status, raw, _ = self.upload("shot.png", PNG)
        self.assertEqual(status, 200, raw)
        records = json.loads(raw)["attachments"]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["kind"], "image")
        self.assertIn("url", records[0])

        status, data, headers = self.http("GET", records[0]["url"])
        self.assertEqual(status, 200)
        self.assertEqual(data, PNG)
        self.assertIn("image/png", headers.get("Content-Type", ""))

    def test_reject_bad_types_and_magic(self):
        status, raw, _ = self.upload("evil.svg", b"<svg></svg>", "image/svg+xml")
        self.assertEqual(status, 400)
        self.assertIn("ATTACHMENT_TYPE_INVALID", raw.decode("utf-8"))

        status, raw, _ = self.upload("fake.png", b"not a png", "image/png")
        self.assertEqual(status, 400)
        self.assertIn("ATTACHMENT_TYPE_MISMATCH", raw.decode("utf-8"))

        status, raw, _ = self.upload("../../escape.png", PNG)
        self.assertEqual(status, 200, raw)
        record = json.loads(raw)["attachments"][0]
        self.assertEqual(record["name"], "escape.png")

    def test_count_and_size_limits(self):
        body, ctype_header = multipart(
            {"groupId": self.group["id"]},
            [(f"f{i}.png", "image/png", PNG) for i in range(6)],
        )
        status, raw, _ = self.http("POST", "/api/attachments", body, ctype_header)
        self.assertEqual(status, 400)
        self.assertIn("ATTACHMENT_COUNT_LIMIT", raw.decode("utf-8"))

        old = attachments.MAX_FILE
        attachments.MAX_FILE = 10
        try:
            with self.assertRaises(store.StoreError) as ctx:
                attachments.save_upload(self.path, self.group["id"], "big.png", PNG)
            self.assertEqual(ctx.exception.code, "ATTACHMENT_TOO_LARGE")
        finally:
            attachments.MAX_FILE = old

    def test_docx_and_xlsx_extraction(self):
        from docx import Document
        from openpyxl import Workbook

        docx_path = self.dir / "spec.docx"
        document = Document()
        document.add_paragraph("设备接入需求：支持 Modbus")
        document.save(docx_path)
        record = attachments.save_upload(
            self.path, self.group["id"], "spec.docx", docx_path.read_bytes()
        )
        self.assertIn("Modbus", Path(record["extractedPath"]).read_text(encoding="utf-8"))

        xlsx_path = self.dir / "points.xlsx"
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "点位"
        sheet.append(["tag", "addr"])
        sheet.append(["AI-01", "40001"])
        workbook.save(xlsx_path)
        record = attachments.save_upload(
            self.path, self.group["id"], "points.xlsx", xlsx_path.read_bytes()
        )
        text = Path(record["extractedPath"]).read_text(encoding="utf-8")
        self.assertIn("AI-01", text)
        self.assertIn("40001", text)

    def test_message_with_attachment_and_context(self):
        status, raw, _ = self.upload("diagram.png", PNG)
        record = json.loads(raw)["attachments"][0]

        status, raw, _ = self.http("POST", "/api/messages", {
            "groupId": self.group["id"], "from": "user", "text": "",
            "attachments": [record["id"]], "autoCto": False,
        })
        self.assertEqual(status, 200, raw)
        message = json.loads(raw)["message"]
        self.assertEqual(len(message["attachments"]), 1)
        self.assertTrue(Path(message["attachments"][0]["localPath"]).is_file())

        doc = store.load(self.path)
        group = store.find_group(doc, self.group["id"])
        context = runtime._role_context(group, "cto", doc=doc)
        self.assertIn("附件", context)
        self.assertIn("diagram.png", context)

    def test_bad_attachment_reference(self):
        status, raw, _ = self.http("POST", "/api/messages", {
            "groupId": self.group["id"], "from": "user", "text": "x",
            "attachments": ["a-999"], "autoCto": False,
        })
        self.assertEqual(status, 404)
        self.assertIn("ATTACHMENT_NOT_FOUND", raw.decode("utf-8"))


class AttachmentUnit(unittest.TestCase):
    def setUp(self):
        self.dir, self.path = new_db("unit")
        self.ws = self.dir / "ws"
        self.ws.mkdir()
        self.group = store.create_group(self.path, "项目", str(self.ws), root=str(self.dir))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_safe_name_and_pdf_placeholder(self):
        self.assertEqual(attachments.safe_name("../../a.png"), "a.png")
        self.assertEqual(attachments.safe_name('bad<>:"|?.png'), "bad______.png")
        record = attachments.save_upload(
            self.path, self.group["id"], "manual.pdf", b"%PDF-1.4\nfake"
        )
        self.assertEqual(record["kind"], "doc")
        self.assertTrue(record.get("extractError"))

    def test_attachment_survives_group_delete(self):
        record = attachments.save_upload(self.path, self.group["id"], "keep.png", PNG)
        path = Path(record["localPath"])
        self.assertTrue(path.is_file())
        store.delete_group(self.path, self.group["id"])
        self.assertTrue(path.is_file())


class AttachmentUiContract(unittest.TestCase):
    def test_attachment_ui_contract(self):
        html = (APP / "index.html").read_text(encoding="utf-8")
        src = (APP / "app.js").read_text(encoding="utf-8")
        css = (APP / "styles.css").read_text(encoding="utf-8")
        server_src = (APP / "server.py").read_text(encoding="utf-8")
        for marker in ('id="btn-attach"', 'id="file-input"', 'id="attach-list"'):
            self.assertIn(marker, html)
        for text in ("uploadAttachments", "addFiles", "msg-attach-img", "msg-attachments"):
            self.assertIn(text, src)
        self.assertIn(".attach-chip", css)
        self.assertIn(".msg-attach-img", css)
        for route in ('"/api/attachments"', "api_attachment_get"):
            self.assertIn(route, server_src)


if __name__ == "__main__":
    unittest.main()
