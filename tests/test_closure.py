"""P2：收口自动核验（main hash / 父提交 / 变更清单 / blob）回归测试。"""

import json
import shutil
import subprocess
import sys
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
TMP_ROOT = ROOT / "data"
sys.path.insert(0, str(APP))
import closure  # noqa: E402
import store  # noqa: E402


class ClosureVerification(unittest.TestCase):
    def setUp(self):
        self.dir = TMP_ROOT / f"tests-tmp-closure-{uuid.uuid4().hex[:8]}"
        self.repo = self.dir / "repo"
        self.repo.mkdir(parents=True)
        self.git("init", "-q")
        self.git("symbolic-ref", "HEAD", "refs/heads/main")
        self.git("config", "user.email", "test@local")
        self.git("config", "user.name", "test")
        (self.repo / "README.md").write_text("base\n", encoding="utf-8")
        self.git("add", "README.md")
        self.git("commit", "-q", "-m", "base")
        self.base = self.git("rev-parse", "HEAD")
        evidence = self.repo / "tools" / "selftest" / "测试证据_t-1.md"
        evidence.parent.mkdir(parents=True)
        evidence.write_text("证据\n", encoding="utf-8")
        prog = self.repo / "tools" / "selftest" / "Program.cs"
        prog.write_text("class Program {}\n", encoding="utf-8")
        self.git("add", "tools")
        self.git("commit", "-q", "-m", "merge t-1")
        self.main = self.git("rev-parse", "HEAD")
        self.paths = ["tools/selftest/Program.cs", "tools/selftest/测试证据_t-1.md"]
        self.payload = {
            "task": "t-1", "main": self.main, "parent": self.base, "base": self.base,
            "files": [
                {"path": p, "blob": self.git("rev-parse", f"HEAD:{p}")} for p in self.paths
            ],
        }

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def git(self, *args):
        out = subprocess.run(
            ["git", *args], cwd=self.repo, capture_output=True, text=True,
            encoding="utf-8", errors="replace", check=True,
        )
        return out.stdout.strip()

    def test_receipt_verifies_against_git_facts(self):
        result = closure.verify_receipt(str(self.repo), self.payload)
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual(result["mainSha"], self.main)
        self.assertEqual(result["parentSha"], self.base)
        self.assertEqual(result["changed"], sorted(self.paths))
        self.assertTrue(all(row["blobOk"] for row in result["files"]))

    def test_tampered_main_or_blob_fails(self):
        bad_main = dict(self.payload, main="0" * 40)
        self.assertFalse(closure.verify_receipt(str(self.repo), bad_main)["ok"])
        bad_files = json.loads(json.dumps(self.payload))
        bad_files["files"][0]["blob"] = "1" * 40
        result = closure.verify_receipt(str(self.repo), bad_files)
        self.assertFalse(result["ok"])
        self.assertTrue(any("blob 不符" in error for error in result["errors"]))

    def test_extra_unchanged_file_outside_receipt_fails(self):
        payload = json.loads(json.dumps(self.payload))
        payload["files"] = payload["files"][:1]
        result = closure.verify_receipt(str(self.repo), payload)
        self.assertFalse(result["ok"])
        self.assertTrue(any("回执之外的变更" in error for error in result["errors"]))

    def test_receipt_message_updates_closure_and_notifies(self):
        data_path = self.dir / "groups.json"
        store.save(data_path, store.default_doc())
        group = store.create_group(data_path, "项目", str(self.repo), root=str(self.dir))
        gid = group["id"]

        def add_task(doc):
            doc["tasks"].append({
                "id": "t-1", "name": "t-1", "groupId": gid, "kind": "implementation",
                "status": "done", "closure": {"state": "pending_receipt"},
            })
            return None

        store.mutate(data_path, add_task)
        text = "RESULT: 已合入 main，请核验。\nMERGE_RECEIPT: " + json.dumps(
            self.payload, ensure_ascii=False
        )
        done = closure.verify_messages(
            data_path, group, "dev-manager",
            [{"id": "m-1", "text": text, "tag": "RESULT"}],
        )
        self.assertEqual(done[0]["ok"], True)
        doc = store.load(data_path)
        task = next(item for item in doc["tasks"] if item["id"] == "t-1")
        self.assertEqual(task["closure"]["state"], "verified")
        self.assertEqual(task["closure"]["mainSha"], self.main)
        self.assertEqual(task["status"], "done")
        msgs = store.find_group(doc, gid)["messages"]
        self.assertTrue(any("系统自动核验" in m.get("text", "") and m.get("to") == "pm" for m in msgs))

    def test_bad_receipt_marks_failed(self):
        data_path = self.dir / "groups2.json"
        store.save(data_path, store.default_doc())
        group = store.create_group(data_path, "项目", str(self.repo), root=str(self.dir))
        gid = group["id"]

        def add_task(doc):
            doc["tasks"].append({
                "id": "t-2", "name": "t-2", "groupId": gid, "kind": "implementation",
                "status": "done", "closure": {"state": "pending_receipt"},
            })
            return None

        store.mutate(data_path, add_task)
        bad = dict(self.payload, task="t-2", main="f" * 40)
        done = closure.verify_messages(
            data_path, group, "dev-manager",
            [{"id": "m-1", "text": "RESULT: x\nMERGE_RECEIPT: " + json.dumps(bad), "tag": "RESULT"}],
        )
        self.assertFalse(done[0]["ok"])
        task = next(item for item in store.load(data_path)["tasks"] if item["id"] == "t-2")
        self.assertEqual(task["closure"]["state"], "failed")
        self.assertTrue(task["closure"]["errors"])


if __name__ == "__main__":
    unittest.main()
