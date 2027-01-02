"""Run only inside the offline rehearsal with synthetic data."""

import json
import os
import resource
import subprocess
import sys
import tempfile
import time
import urllib.request
from contextlib import closing
from pathlib import Path

import psycopg2
from snapshot import require

DATABASE_URL = "postgresql://chat_runtime@127.0.0.1/postgres"
CACHE = "/opt/offline-embeddings"
MODEL = "sentence-transformers/all-MiniLM-L6-v2"
TEXT = b"The atlas conservatory grows rare blue orchids in a glass greenhouse."
ACCOUNT = {"email": "embeddings@example.test", "password": "synthetic-local-fixture"}
FILE_NAME = "offline-embeddings-fixture.txt"


def request(path, data=None, token=None, content_type="application/json"):
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if data is not None:
        headers["Content-Type"] = content_type
        if isinstance(data, dict):
            data = json.dumps(data).encode()
    req = urllib.request.Request("http://127.0.0.1:8080" + path, data, headers)
    with urllib.request.urlopen(req, timeout=30) as response:
        return json.load(response)


def exercise(mode):
    require(
        os.environ.get("DATABASE_URL") == DATABASE_URL,
        "Use the isolated PostgreSQL fixture",
    )
    require(os.environ.get("OFFLINE_MODE") == "true", "Offline mode is required")
    size = sum(p.stat().st_size for p in Path(CACHE).rglob("*") if p.is_file())
    print(f"Cache contains {size} bytes")
    env = dict(
        os.environ,
        DATA_DIR="/app/backend/data",
        HOME="/tmp",
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        SENTENCE_TRANSFORMERS_HOME=CACHE,
        RAG_EMBEDDING_ENGINE="" if mode == "index" else "openai",
        RAG_EMBEDDING_MODEL=MODEL,
        RAG_EMBEDDING_MODEL_AUTO_UPDATE="false",
        RAG_EMBEDDING_MODEL_TRUST_REMOTE_CODE="false",
        WEBUI_SECRET_KEY="synthetic-offline-fixture-signing-key",
        WEBUI_AUTH="true",
        ENABLE_SIGNUP="false",
        ENABLE_OPENAI_API="false",
        ENABLE_OLLAMA_API="false",
        STORAGE_PROVIDER="local",
        VECTOR_DB="pgvector",
        PGVECTOR_CREATE_EXTENSION="false",
        DATABASE_POOL_SIZE="2",
        DATABASE_POOL_MAX_OVERFLOW="1",
        PGVECTOR_POOL_SIZE="2",
        PGVECTOR_POOL_MAX_OVERFLOW="0",
    )
    start = time.monotonic()
    with tempfile.TemporaryFile() as output:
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
            cwd="/app/backend",
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
        )
        try:
            for _ in range(150):
                require(proc.poll() is None, "WebUI exited before readiness")
                try:
                    if request("/health").get("status") is True:
                        break
                except (OSError, ValueError):
                    pass
                time.sleep(1)
            else:
                raise RuntimeError("WebUI readiness timed out")
            print(f"Fresh WebUI ready in {time.monotonic() - start:.2f}s")
            start = time.monotonic()
            with closing(psycopg2.connect(DATABASE_URL)) as db, db.cursor() as cur:
                if mode == "index":
                    token = request(
                        "/api/v1/auths/signup", dict(ACCOUNT, name="Fixture")
                    )["token"]
                    # Store exactly the two values expected in the migrated configuration.
                    cur.executemany(
                        "insert into chat.config (key, value) values (%s, %s) "
                        "on conflict (key) do update set value=excluded.value",
                        [
                            ("rag.embedding_engine", json.dumps("")),
                            ("rag.embedding_model", json.dumps(MODEL)),
                        ],
                    )
                    db.commit()
                    body = (
                        (
                            f'--fixture\r\nContent-Disposition: form-data; name="file"; filename="{FILE_NAME}"\r\n'
                            "Content-Type: text/plain\r\n\r\n"
                        ).encode()
                        + TEXT
                        + b"\r\n--fixture--\r\n"
                    )
                    uploaded = request(
                        "/api/v1/files/?process=true&process_in_background=false",
                        body,
                        token,
                        "multipart/form-data; boundary=fixture",
                    )
                    require(
                        uploaded.get("data", {}).get("status") == "completed",
                        "Upload indexing failed",
                    )
                else:
                    token = request("/api/v1/auths/signin", ACCOUNT)["token"]
                cur.execute(
                    "select id from chat.file where filename = %s", (FILE_NAME,)
                )
                collection = f"file-{cur.fetchone()[0]}"
                cur.execute(
                    "select vector::real[] from chat.document_chunk where collection_name = %s",
                    (collection,),
                )
                ((vector,),) = cur.fetchall()
                require(
                    len(vector) == 1536 and any(vector[:384]) and not any(vector[384:]),
                    "Expected one MiniLM vector padded to the existing pgvector width",
                )
                result = request(
                    "/api/v1/retrieval/query/doc",
                    {
                        "collection_name": collection,
                        "query": "Where are the blue orchids grown?",
                        "k": 1,
                    },
                    token,
                )
                require(
                    result["documents"] == [[TEXT.decode()]],
                    "Wrong top retrieved passage",
                )
                cur.execute(
                    "select key, value from chat.config where key in ('rag.embedding_engine','rag.embedding_model')"
                )
                require(
                    dict(cur.fetchall())
                    == {"rag.embedding_engine": "", "rag.embedding_model": MODEL},
                    "Persisted embedding settings changed",
                )
            print(f"Offline {mode} passed in {time.monotonic() - start:.2f}s")
        except Exception:
            output.seek(0)
            print(output.read().decode(errors="replace"), file=sys.stderr)
            raise
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    rss = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    print(f"WebUI peak child RSS {rss} KiB")


if __name__ == "__main__":
    require(sys.argv[1:] in (["index"], ["query"]), "Expected index or query")
    exercise(sys.argv[1])
