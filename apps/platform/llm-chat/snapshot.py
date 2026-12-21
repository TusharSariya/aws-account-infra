"""Read-only Open WebUI capture. The caller supplies an encrypted sink over SSH."""

import base64
import hashlib
import json
import os
import sqlite3
import sys
from contextlib import ExitStack, closing
from pathlib import Path


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def connect(path):
    require(not path.is_symlink() and path.is_file(), "Unexpected database path")
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    db.execute("pragma query_only=on")
    return db


def snapshot(db):
    with closing(sqlite3.connect(":memory:")) as copy:
        db.backup(copy)
        data = copy.serialize()
    # sqlite3_deserialize requires a rollback-journal header. The SQLite
    # backup API has already incorporated the WAL in this standalone copy.
    require(data.startswith(b"SQLite format 3\0"), "Unknown SQLite format")
    return data[:18] + b"\x01\x01" + data[20:]


def load(data):
    db = sqlite3.connect(":memory:")
    db.deserialize(data)
    db.execute("pragma trusted_schema=off")
    db.execute("pragma query_only=on")
    require(
        db.execute("pragma integrity_check").fetchall() == [("ok",)],
        "Integrity check failed",
    )
    require(
        not db.execute("pragma foreign_key_check").fetchall(),
        "Broken database references",
    )
    return db


def inventory(db):
    names = [
        r[0] for r in db.execute("select name from sqlite_master where type='table'")
    ]
    require(
        all(n.replace("_", "").isalnum() for n in names), "Unexpected table identifier"
    )
    counts = {
        name: db.execute(f'select count(*) from "{name}"').fetchone()[0]
        for name in names
    }
    for table, minimum in {
        "user": 1,
        "auth": 1,
        "chat": 5,
        "file": 3,
        "chat_file": 3,
        "config": 1,
    }.items():
        require(counts[table] >= minimum, "Missing required application records")
    for table, column, parent in [
        ("auth", "id", "user"),
        ("chat", "user_id", "user"),
        ("file", "user_id", "user"),
        ("chat_file", "file_id", "file"),
        ("chat_file", "chat_id", "chat"),
        ("chat_message", "chat_id", "chat"),
        ("chat_view_state", "chat_id", "chat"),
        ("auth_session", "user_id", "user"),
    ]:
        orphan = db.execute(
            f'select 1 from "{table}" t left join "{parent}" p on p.id=t."{column}" where p.id is null limit 1'
        ).fetchone()
        require(not orphan, "Application reference check failed")
    return counts


def verify(payload):
    with ExitStack() as stack:
        return _verify(payload, stack)


def _verify(payload, stack):
    require(payload["format"] == 1 and payload["signing_key"], "Incomplete backup")
    blobs = {}
    for name, entry in payload["blobs"].items():
        data = base64.b64decode(entry["data"], validate=True)
        require(
            hashlib.sha256(data).hexdigest() == entry["sha256"],
            "Payload checksum mismatch",
        )
        blobs[name] = data
    db = stack.enter_context(closing(load(blobs.pop("webui.db"))))
    vectors = stack.enter_context(closing(load(blobs.pop("chroma.sqlite3"))))
    for table in ("embeddings", "collections"):
        require(
            vectors.execute(f"select count(*) from {table}").fetchone()[0] == 0,
            "Rehearse vector export before proceeding",
        )
    counts = inventory(db)
    require(counts == payload["counts"], "Unexpected database counts")
    files = {
        key: Path(path).name for key, path in db.execute("select id,path from file")
    }
    require(
        files == payload["files"]
        and set(blobs) == {"uploads/" + f for f in files.values()}
        and len(blobs) == counts["file"],
        "Upload association mismatch",
    )
    return counts


def capture(root, signing_key):
    with ExitStack() as stack:
        return _capture(root, signing_key, stack)


def _capture(root, signing_key, stack):
    db = stack.enter_context(closing(connect(root / "webui.db")))
    require(not (root / "vector_db").is_symlink(), "Vector store symlink")
    vectors = stack.enter_context(closing(connect(root / "vector_db/chroma.sqlite3")))
    version = db.execute("pragma data_version").fetchone()
    vector_version = vectors.execute("pragma data_version").fetchone()
    data = snapshot(db)
    copy = stack.enter_context(closing(load(data)))
    payload = {
        "format": 1,
        "signing_key": signing_key,
        "counts": inventory(copy),
        "files": {},
        "blobs": {},
    }

    def add(name, raw):
        payload["blobs"][name] = {
            "data": base64.b64encode(raw).decode(),
            "sha256": hashlib.sha256(raw).hexdigest(),
        }

    add("webui.db", data)
    add("chroma.sqlite3", snapshot(vectors))
    uploads = root / "uploads"
    require(not uploads.is_symlink(), "Uploads symlink")
    for key, path in copy.execute("select id,path from file"):
        src = Path(path)
        require(
            src.parent == uploads and not src.is_symlink() and src.is_file(),
            "Unexpected upload path",
        )
        before = src.stat()
        add("uploads/" + src.name, src.read_bytes())
        after = src.stat()
        require(
            (before.st_ino, before.st_mtime_ns, before.st_size)
            == (after.st_ino, after.st_mtime_ns, after.st_size),
            "Upload changed",
        )
        payload["files"][key] = src.name
    require(
        {f.name for f in uploads.iterdir()} == set(payload["files"].values()),
        "Untracked uploads",
    )
    # A file already read could have changed while a later upload was copied.
    for name in payload["files"].values():
        path = uploads / name
        require(
            not path.is_symlink()
            and path.is_file()
            and hashlib.sha256(path.read_bytes()).hexdigest()
            == payload["blobs"]["uploads/" + name]["sha256"],
            "Upload changed during capture",
        )
    require(
        db.execute("pragma data_version").fetchone() == version
        and vectors.execute("pragma data_version").fetchone() == vector_version,
        "Concurrent database write",
    )
    verify(payload)
    return payload


if __name__ == "__main__":
    require(
        not sys.stdout.isatty() and sys.argv[1:] == ["--encrypted-backup"],
        "Use backup.py",
    )
    json.dump(
        capture(Path(os.environ["DATA_DIR"]), os.environ["WEBUI_SECRET_KEY"]),
        sys.stdout,
    )
