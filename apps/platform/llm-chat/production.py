"""One-shot process inside the pinned WebUI image. No application data in logs."""

import json
import os
import sys
from contextlib import closing
from pathlib import Path

from snapshot import capture, fingerprint, require


def check_connection(db):
    with db, db.cursor() as cur:
        cur.execute("""
            select current_user, current_schema(), current_database(),
            has_schema_privilege('anon','chat','usage'),
            has_schema_privilege('authenticated','chat','usage'),
            '[1,2]'::vector <-> '[1,2]'::vector
        """)
        require(
            db.info.ssl_in_use
            and cur.fetchone()
            == ("chat_runtime", "chat", "postgres", False, False, 0.0),
            "Wrong runtime identity or grants",
        )
        cur.execute(
            "select count(*) from information_schema.tables where table_schema='chat'"
        )
        return cur.fetchone()[0]


def execute():
    import boto3
    import psycopg2
    from objects import transfer_s3, OWNER
    from transfer import BUCKET

    session = boto3.Session()
    require(
        session.get_credentials().method == "custom-process", "Incorrect AWS identity"
    )
    client = session.client("s3", region_name="us-east-1")
    client.list_objects_v2(
        Bucket=BUCKET, Prefix="uploads/", MaxKeys=1, ExpectedBucketOwner=OWNER
    )
    with closing(
        psycopg2.connect(os.environ["DATABASE_URL"], connect_timeout=15)
    ) as db:
        tables = check_connection(db)
    if sys.argv[1:] == ["probe"]:
        return {"probe": "ok", "tables": tables}
    require(sys.argv[1:] == ["transfer"], "Unknown mode")
    data = capture(
        Path("/app/backend/data"), os.environ["WEBUI_SECRET_KEY"], frozen=True
    )
    require(fingerprint(data) == os.environ["BACKUP_DIGEST"], "Frozen source changed")
    if not tables:
        # The database is empty. Use only the migration scripts from this image.
        from alembic import command
        from alembic.config import Config

        cfg = Config("open_webui/alembic.ini")
        cfg.set_main_option("script_location", "open_webui/migrations")
        command.upgrade(cfg, "head")
    with closing(
        psycopg2.connect(os.environ["DATABASE_URL"], connect_timeout=15)
    ) as db:
        check_connection(db)
        rows = transfer_s3(data, db, client)
    return {"rows": rows, "files": len(data["files"])}


if __name__ == "__main__":
    import traceback

    # Libraries can print URLs or SQL. Only expose aggregate completion or a
    # code location, including when Alembic or the driver raises an exception.
    fd = os.dup(1)
    with open(os.devnull, "wb") as sink:
        os.dup2(sink.fileno(), 1)
        os.dup2(sink.fileno(), 2)
    try:
        result = execute()
    except BaseException as exc:
        frames = [
            (Path(f.filename).name, f.lineno)
            for f in traceback.extract_tb(exc.__traceback__)
        ]
        os.write(
            fd,
            json.dumps({"error": type(exc).__name__, "frames": frames[-10:]}).encode(),
        )
        sys.exit(1)
    os.write(fd, json.dumps(result).encode())
