"""Rehearse a pause only on a free, empty project before first deployment."""

import json
import os
import sys
import time
from urllib.request import Request, urlopen

import psycopg
from bootstrap import POOL, PROJECTS, ROOT, verify

ORG = "wyoevncfldummiilqdpd"


def api(path, method="GET"):
    req = Request(
        "https://api.supabase.com/v1/" + path,
        method=method,
        headers={
            "Authorization": "Bearer " + os.environ["SUPABASE_ACCESS_TOKEN"],
            "User-Agent": "homelab-recovery",
        },
    )
    with urlopen(req, timeout=30) as response:
        return json.loads(response.read() or "{}")


def preflight(conn):
    # This workflow must stop working once the first application table exists.
    if conn.execute("""
        SELECT pg_database_size(current_database()) < 250000000
        AND NOT EXISTS (
            SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE (n.nspname IN ('chat','public') OR n.nspname LIKE 'portal_%')
              AND c.relkind IN ('r','p','m','f'))
        AND NOT EXISTS (
            SELECT FROM pg_stat_activity WHERE datname=current_database()
              AND usename IN ('portal_runtime','chat_runtime') AND state='active'
              AND pid<>pg_backend_pid())
    """).fetchone() != (True,):
        raise RuntimeError("Requires an unused project before application deployment")


def drill(app):
    ref, role, _, _ = PROJECTS[app]
    path = "projects/" + ref
    project = api(path)
    if (
        api("organizations/" + ORG)["plan"] != "free"
        or project["organization_id"] != ORG
        or project["name"] != "homelab-" + app
        or project["region"] != "us-east-1"
        or project["status"] != "ACTIVE_HEALTHY"
    ):
        raise RuntimeError("Project not eligible for rehearsal")

    def check():
        with psycopg.connect(
            host=POOL,
            dbname="postgres",
            port=5432,
            user=role + "." + ref,
            password=os.environ["RUNTIME_PASSWORD"],
            sslmode="verify-full",
            sslrootcert=str(ROOT / "prod-ca-2021.crt"),
            autocommit=True,
            connect_timeout=10,
            prepare_threshold=None,
        ) as conn:
            preflight(conn)
            verify(conn, app)

    def wait(wanted):
        for _ in range(60):
            time.sleep(10)
            try:
                status = api(path)["status"]
            except OSError:
                continue
            if status == wanted:
                print(app, status, flush=True)
                return
            if status.endswith("_FAILED"):
                raise RuntimeError(status)
        raise TimeoutError("Check project status and restore from the dashboard")

    check()
    start = time.monotonic()
    print(app, "empty, free and verified before pause", flush=True)
    api(path + "/pause", "POST")
    wait("INACTIVE")
    api(path + "/restore", "POST")
    wait("ACTIVE_HEALTHY")
    if api(path + "/ssl-enforcement")["currentConfig"]["database"] is not True:
        raise RuntimeError("TLS enforcement changed")
    for _ in range(12):
        try:
            check()
            print(
                app,
                "recovered with grants and verified TLS in",
                round(time.monotonic() - start),
                "seconds",
            )
            return
        except psycopg.OperationalError:
            time.sleep(10)
    raise RuntimeError("Restored project connection unavailable")


if __name__ == "__main__":
    if (
        os.environ.get("GITHUB_REF") != "refs/heads/main"
        or os.environ.get("GITHUB_ACTIONS") != "true"
    ):
        raise SystemExit("Use the protected main workflow")
    drill(sys.argv[1])
