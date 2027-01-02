import gzip
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import backup
import snapshot


class BackupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name)
        (root / "vector_db").mkdir()
        (root / "uploads").mkdir()
        db = sqlite3.connect(root / "webui.db")
        self.addCleanup(db.close)
        db.executescript("""
            pragma journal_mode=wal;
            create table user(id text); insert into user values ('u');
            create table auth(id text); insert into auth values ('u');
            create table chat(id integer,user_id text);
            create table file(id text,path text,user_id text);
            create table chat_file(file_id integer,chat_id integer);
            create table config(key text,value text); insert into config values ('k','v');
            create table chat_view_state(chat_id integer);
            create table auth_session(user_id text);
            create table chat_message(chat_id integer);
        """)
        for i in range(5):
            db.execute("insert into chat values (?,'u')", (i,))
        for i in range(3):
            f = root / "uploads" / str(i)
            f.write_bytes(bytes([i]))
            db.execute("insert into file values (?,?,'u')", (i, str(f)))
            db.execute("insert into chat_file values (?,?)", (i, i))
        db.commit()
        self.db = db
        vectors = sqlite3.connect(root / "vector_db/chroma.sqlite3")
        vectors.executescript(
            "create table embeddings(id int); create table collections(id int);"
        )
        vectors.close()

    def test_wal_capture_and_authenticated_restore(self):
        payload = snapshot.capture(self.root, "fixture")
        self.assertEqual(snapshot.verify(payload)["chat"], 5)
        key = self.root / "key"
        backup.run(["age-keygen", "-o", str(key)])
        run = backup.run

        def mock_ssh(argv, data=None):
            return (
                gzip.compress(json.dumps(payload).encode())
                if argv[0] == "ssh"
                else run(argv, data)
            )

        with patch.object(backup, "run", mock_ssh):
            backup.backup(self.root, key)
        (out,) = self.root.glob("*.age")
        self.assertEqual(backup.restore(out, key), payload)
        out.write_bytes(out.read_bytes()[:-1])
        with self.assertRaises(ValueError):
            backup.restore(out, key)

    def test_linked_file_is_refused(self):
        item = self.root / "uploads" / "1"
        item.unlink()
        item.symlink_to(self.root / "webui.db")
        with self.assertRaises(ValueError):
            snapshot.capture(self.root, "fixture")

    def test_untracked_file(self):
        (self.root / "uploads" / "extra").touch()
        with self.assertRaises(ValueError):
            snapshot.capture(self.root, "fixture")

    def test_checksum_and_association(self):
        payload = snapshot.capture(self.root, "fixture")
        payload["blobs"]["uploads/0"]["data"] = "YQ=="
        with self.assertRaises(ValueError):
            snapshot.verify(payload)
        self.db.execute("delete from chat_file where file_id=0")
        self.db.execute("insert into chat_file values (9,0)")
        self.db.commit()
        with self.assertRaises(ValueError):
            snapshot.capture(self.root, "fixture")


class FrozenSourceTests(unittest.TestCase):
    def test_changed_source_and_signing_key(self):
        case = BackupTests("test_wal_capture_and_authenticated_restore")
        case.setUp()
        self.addCleanup(case.doCleanups)

        def digest(secret="one"):
            return snapshot.fingerprint(snapshot.capture(case.root, secret))

        original = digest()
        self.assertEqual(original, digest())
        self.assertEqual(
            original,
            snapshot.fingerprint(snapshot.capture(case.root, "one", frozen=True)),
        )
        self.assertNotEqual(original, digest("two"))
        case.db.execute("update config set value='other'")
        case.db.commit()
        self.assertNotEqual(original, digest())
