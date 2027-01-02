"""Exercise a fresh WebUI process against only the disposable PostgreSQL copy."""

import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import closing

import psycopg2

from snapshot import load, require, verify
from transfer import convert


def get(path):
    with urllib.request.urlopen("http://127.0.0.1:8080" + path, timeout=3) as response:
        return json.load(response)


def exercise():
    require(
        os.environ["DATABASE_URL"] == "postgresql://chat_runtime@127.0.0.1/postgres",
        "Wrong destination",
    )
    payload = json.load(sys.stdin)
    counts = verify(payload)
    env = dict(
        os.environ,
        WEBUI_SECRET_KEY=payload["signing_key"],
        WEBUI_AUTH="true",
        ENABLE_SIGNUP="false",
        ENABLE_OLLAMA_API="false",
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        RAG_EMBEDDING_ENGINE="openai",
        DATA_DIR="/app/backend/data",
        HOME="/tmp",
        DATABASE_POOL_SIZE="2",
        DATABASE_POOL_MAX_OVERFLOW="1",
        VECTOR_DB="pgvector",
        PGVECTOR_POOL_SIZE="2",
        PGVECTOR_POOL_MAX_OVERFLOW="0",
        PGVECTOR_CREATE_EXTENSION="false",
        STORAGE_PROVIDER="s3",
        S3_KEY_PREFIX="uploads",
        S3_REGION_NAME="us-east-1",
        S3_BUCKET_NAME="rehearsal.invalid",
        AWS_EC2_METADATA_DISABLED="true",
    )
    with tempfile.TemporaryFile(dir="/tmp") as output:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "chat_activity:app",
                "--app-dir",
                "/opt/chat-activity",
                "--host",
                "127.0.0.1",
                "--port",
                "8080",
                "--workers",
                "1",
            ],
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            env=env,
        )
        try:
            for _ in range(150):
                if proc.poll() is not None:
                    output.seek(0)
                    print(
                        "Startup categories",
                        re.findall(
                            rb"^([A-Za-z.]+Error):", output.read(), re.MULTILINE
                        )[-4:],
                    )
                    raise RuntimeError("Startup failed")
                try:
                    if get("/health").get("status") is True:
                        break
                except (OSError, ValueError):
                    pass
                time.sleep(1)
            else:
                raise RuntimeError("Readiness timed out")
            activity = get("/_power/chat-activity")
            require(activity["pending"] == activity["runs"] == 0, "Unexpected work")
            try:
                get("/api/v1/chats/")
            except urllib.error.HTTPError as error:
                require(error.code in (401, 403), "Unexpected status")
            else:
                raise RuntimeError("Unprotected conversations")
            with (
                closing(psycopg2.connect(env["DATABASE_URL"])) as db,
                db.cursor() as cur,
            ):
                for table in (
                    "user",
                    "auth",
                    "chat",
                    "chat_message",
                    "file",
                    "chat_file",
                    "auth_session",
                ):
                    cur.execute(f'select count(*) from chat."{table}"')
                    require(cur.fetchone() == (counts[table],), "Count changed")
                with closing(
                    load(base64.b64decode(payload["blobs"]["webui.db"]["data"]))
                ) as source:
                    for table, projection in [
                        ("auth", "id, password, session_stamp"),
                        ("chat", "id, title"),
                        ("chat_message", "id, chat_id"),
                        ("chat_file", "chat_id, file_id"),
                    ]:
                        expected = set(
                            source.execute(f'select {projection} from "{table}"')
                        )
                        cur.execute(f'select {projection} from chat."{table}"')
                        require(set(cur.fetchall()) == expected, "Changed records")
                    cur.execute("select key, value::text from chat.config")
                    settings = dict(cur.fetchall())
                    for name, value in source.execute("select key,value from config"):
                        require(
                            name in settings
                            and settings[name] == convert(value, "json"),
                            "Settings changed",
                        )
                cur.execute("select count(*) from chat.document_chunk")
                require(cur.fetchone() == (0,), "Unexpected vectors")
            print(
                "Boot passed. Healthy, idle, private, pgvector initialized and rows retained."
            )
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def redact(error_type, _error, _traceback):
    # Database and application errors may include user data.
    print("Boot failed:", error_type.__name__, file=sys.stderr)


if __name__ == "__main__":
    sys.excepthook = redact
    exercise()
