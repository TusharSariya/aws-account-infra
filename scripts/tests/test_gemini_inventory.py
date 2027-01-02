from contextlib import closing
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "gemini-inventory.py"
SPEC = importlib.util.spec_from_file_location("gemini_inventory", SCRIPT)
inventory = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(inventory)


class GeminiInventoryTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name)
        self.snapshot = self.work / "current"
        self.asset = "fixture-image.png"
        self.write("generated-images/images/" + self.asset, b"synthetic original")
        self.write("generated-images/jpegxl-max/images/" + self.asset + ".jxl", b"encoded")
        self.write("generated-images/metadata/" + self.asset + ".meta.json", b"{}")
        self.write("generated-images/stars.json", json.dumps({"entries": {self.asset: {"starred": True}}}))
        summary = {"id": "synthetic-id", "name": "synthetic title", "updatedAt": "fixture-time",
                   "modelId": "fixture-model"}
        self.write("saved-chats/index.json", json.dumps({"chats": [{**summary, "messageCount": 2}]}))
        self.session = {**summary, "createdAt": "fixture-time", "paramValues": {"fixture-param": 10},
                        "messages": [{"text": "synthetic first", "images": [{"base64": "AQI="}]},
                                     {"text": "synthetic second", "toolEvents": [{"name": "fixture"}]}]}
        self.write("saved-chats/synthetic-id.json", json.dumps(self.session))
        with closing(sqlite3.connect(self.snapshot / inventory.CATALOG)) as database, database:
            database.executescript("""
                CREATE TABLE image_storage(fileName TEXT, sourceHash TEXT, archived INTEGER,
                    jxlHash TEXT, jxlBytes INTEGER, handle TEXT, deleted INTEGER, retained INTEGER);
                CREATE TABLE library_entries(fileName TEXT, prompt TEXT, embedding BLOB);
                CREATE VIRTUAL TABLE library_fts USING fts5(prompt,content='library_entries',content_rowid='rowid');
                CREATE TABLE compression_jobs(status TEXT, lease_until INTEGER, token TEXT);
                CREATE TABLE remote_ops(status TEXT, key TEXT);
                CREATE TABLE catalog_backups(day TEXT, objectKey TEXT);
            """)
            database.execute("INSERT INTO image_storage VALUES (?, ?, 0, ?, 7, NULL, 0, 1)",
                             (self.asset, hashlib.sha256(b"synthetic original").hexdigest(),
                              hashlib.sha256(b"encoded").hexdigest()))
            database.execute("INSERT INTO library_entries VALUES (?, ?, ?)",
                             (self.asset, "synthetic prompt", b"fixture"))
            database.execute("INSERT INTO library_fts(library_fts) VALUES ('rebuild')")
            database.execute("INSERT INTO compression_jobs VALUES ('running', 10, 'fixture-token')")
            database.execute("INSERT INTO remote_ops VALUES ('done', 'fixture-remote-key')")

    def write(self, relative, data):
        path = self.snapshot / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data.encode() if isinstance(data, str) else data)

    def test_repeatability_and_order_sensitivity(self):
        before = {p: p.stat().st_mtime_ns for p in self.snapshot.rglob("*")}
        summary, manifest = inventory.inventory(self.snapshot)
        self.assertEqual(inventory.inventory(self.snapshot), (summary, manifest))
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in self.snapshot.rglob("*")})
        self.assertEqual(summary["counts"]["chat_attachment_bytes"], 2)
        self.assertEqual(summary["counts"]["chat_tool_events"], 1)
        self.assertEqual(summary["counts"]["library_fts_term_occurrences"], 2)
        self.assertEqual(summary["counts"]["current_verified_encoded_copies"], 1)
        self.assertEqual(summary["gaps"], {})
        self.session["messages"].reverse()
        self.write("saved-chats/synthetic-id.json", json.dumps(self.session))
        new_summary, new_manifest = inventory.inventory(self.snapshot)
        self.assertEqual(summary, new_summary)
        self.assertNotEqual(manifest["logical_sha256"], new_manifest["logical_sha256"])

    def test_historical_copy_does_not_clear_missing_current_bytes(self):
        historical = self.work / "retained"
        shutil.copytree(self.snapshot, historical)
        (self.snapshot / "generated-images/images" / self.asset).unlink()
        self.write("generated-images/images/fixture-orphan.png", b"orphan")
        summary, _ = inventory.inventory(self.snapshot, retained=historical)
        self.assertEqual(summary["gaps"]["pending_original_missing_current_bytes"], 1)
        self.assertEqual(summary["gaps"]["unregistered_originals"], 1)
        self.assertEqual(summary["counts"]["retained_verified_original_copies"], 1)

    def test_rejects_sidecars_and_external_links(self):
        self.write(inventory.CATALOG + "-wal", b"fixture WAL")
        with self.assertRaisesRegex(inventory.InventoryError, "finalized"):
            inventory.inventory(self.snapshot)
        (self.snapshot / (inventory.CATALOG + "-wal")).unlink()
        (self.snapshot / "saved-chats/external").symlink_to(self.work)
        with self.assertRaisesRegex(inventory.InventoryError, "symbolic link"):
            inventory.inventory(self.snapshot)

    @unittest.skipUnless(shutil.which("age") and shutil.which("age-keygen"), "age not installed")
    def test_cli_public_summary_and_encrypted_manifest(self):
        identity = self.work / "identity"
        subprocess.run(["age-keygen", "-o", identity], capture_output=True, check=True)
        recipient = subprocess.check_output(["age-keygen", "-y", identity], text=True).strip()
        output = self.work / "baseline.age"
        cmd = [sys.executable, str(SCRIPT), str(self.snapshot),
               "--recipient", recipient, "--manifest", str(output)]
        public = subprocess.check_output(cmd)
        private = subprocess.check_output(["age", "-d", "-i", identity, output])
        self.assertEqual(json.loads(public)["schema_version"], 1)
        self.assertIn(self.asset.encode(), private)
        self.assertNotIn(self.asset.encode(), output.read_bytes())
        self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)
        for value in (self.asset, "synthetic title", "synthetic-id", "fixture-token",
                      "fixture-remote-key", "logical_sha256", str(self.snapshot)):
            self.assertNotIn(value.encode(), public)
        original = output.read_bytes()
        result = subprocess.run(cmd, capture_output=True)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(output.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
