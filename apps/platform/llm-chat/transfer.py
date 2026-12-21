"""Replay a verified snapshot into an empty, version-matched Chat database."""

import base64
import datetime
import hashlib
import json
import os
import sys
from collections import Counter
from contextlib import closing

from snapshot import load, require, verify

BUCKET = "homelab-llm-chat-992382747916-us-east-1-an"
# Only reviewed, populated tables. Stop if the source starts using another feature.
ORDER = (
    "user",
    "auth",
    "auth_session",
    "config",
    "tag",
    "chat",
    "file",
    "chat_file",
    "chat_message",
    "chat_view_state",
    "resource_tag",
)


def convert(value, kind):
    if value is None:
        return None
    if kind == "bool":
        require(value in (0, 1), "Invalid Boolean")
        return bool(value)
    if kind == "date":
        return datetime.date.fromisoformat(value)
    if kind == "json":
        if type(value) in (int, float):
            return json.dumps(value, allow_nan=False)
        json.loads(value)
        # Preserve the input including JSON null vs SQL NULL and decimal precision.
        return value
    require(kind in ("varchar", "text", "int8", "int4", "int2"), "Unhandled type")
    return value


def files(payload):
    for filename in payload["files"].values():
        require("/" not in filename and filename not in ("", ".", ".."), "Invalid key")
        key = "uploads/" + filename
        blob = payload["blobs"][key]
        yield key, base64.b64decode(blob["data"], validate=True), blob["sha256"]


def transfer(payload, db, read_object):
    counts = verify(payload)
    require(
        {k for k, v in counts.items() if v} <= set(ORDER) | {"alembic_version"},
        "Unexpected populated table",
    )
    with (
        closing(load(base64.b64decode(payload["blobs"]["webui.db"]["data"]))) as source,
        db,
        db.cursor() as cur,
    ):
        cur.execute("select current_user, current_schema()")
        require(cur.fetchone() == ("chat_runtime", "chat"), "Wrong destination")
        cur.execute("select pg_advisory_xact_lock(32851012)")
        cur.execute(
            "select table_name, column_name, udt_name from information_schema.columns where table_schema='chat'"
        )
        schema = {}
        for table, col, kind in cur.fetchall():
            require(
                all(n.replace("_", "").isalnum() for n in (table, col)),
                "Invalid identifier",
            )
            schema.setdefault(table, {})[col] = kind
        require(set(schema) == set(counts), "Unexpected destination schema")
        cur.execute("select version_num from chat.alembic_version")
        require(
            cur.fetchall()
            == source.execute("select version_num from alembic_version").fetchall(),
            "Revision mismatch",
        )
        tables = sorted(set(counts) - {"alembic_version"})
        cur.execute(
            "lock table "
            + ",".join(f'chat."{t}"' for t in tables)
            + " in share row exclusive mode nowait"
        )
        for table in tables:
            cur.execute(f'select 1 from chat."{table}" limit 1')
            require(cur.fetchone() is None, "Refusing nonempty destination")
        for table in ORDER:
            cols = schema[table]
            result = source.execute(f'select * from "{table}"')
            names = [d[0] for d in result.description]
            require(set(names) == set(cols), "Column mismatch")
            columns = ",".join(f'"{n}"' for n in names)
            projection = ",".join(
                f'"{n}"::text' if cols[n] == "json" else f'"{n}"' for n in names
            )
            args = ",".join(["%s"] * len(names))
            expected = []
            for row in result:
                values = dict(zip(names, row, strict=True))
                if table == "file":
                    values["path"] = (
                        f"s3://{BUCKET}/uploads/" + payload["files"][values["id"]]
                    )
                expected.append(tuple(convert(values[n], cols[n]) for n in names))
            cur.executemany(
                f'insert into chat."{table}" ({columns}) values ({args})', expected
            )
            cur.execute(f'select {projection} from chat."{table}"')
            require(Counter(cur.fetchall()) == Counter(expected), "Row mismatch")
        for key, _, digest in files(payload):
            require(
                hashlib.sha256(read_object(key)).hexdigest() == digest,
                "Object mismatch",
            )
        cur.execute("select '[1,2]'::vector <-> '[1,2]'::vector")
        require(cur.fetchone() == (0.0,), "Vector support missing")
    return sum(counts.values()) - counts["alembic_version"]


def rehearsal():
    import psycopg2

    require(
        os.environ["DATABASE_URL"] == "postgresql://chat_runtime@127.0.0.1/postgres",
        "Isolated DB only",
    )
    payload = json.load(sys.stdin)
    verify(payload)
    # Model object keys on tmpfs. Real storage gets a separate synthetic identity test.
    from pathlib import Path

    objects = Path("/objects")
    (objects / "uploads").mkdir()
    for key, content, _ in files(payload):
        (objects / key).write_bytes(content)
    with closing(psycopg2.connect(os.environ["DATABASE_URL"])) as db:

        def read(key):
            return (objects / key).read_bytes()

        # Force a late failure and prove a fresh import still works after rollback.
        try:
            transfer(payload, db, lambda key: read(key) + b"corrupt")
        except ValueError as exc:
            require(str(exc) == "Object mismatch", "Rollback check failed")
        else:
            raise RuntimeError("Corruption accepted")
        rows = transfer(payload, db, read)
        try:
            transfer(payload, db, read)
        except ValueError as exc:
            require(str(exc) == "Refusing nonempty destination", "Replay check failed")
        else:
            raise RuntimeError("Unsafe replay")
    print(
        "Rehearsal verified",
        rows,
        "application rows and",
        len(payload["files"]),
        "objects. Corruption rolled back and replay refused.",
    )


if __name__ == "__main__":
    try:
        rehearsal()
    except Exception as error:
        import traceback

        print(
            [
                (frame.name, frame.lineno)
                for frame in traceback.extract_tb(error.__traceback__)
            ]
        )
        # Never let a database exception print a statement, row or object name.
        raise SystemExit("Rehearsal failed: " + type(error).__name__) from None
