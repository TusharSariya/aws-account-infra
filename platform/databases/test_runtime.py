"""Run each migration twice in disposable PostgreSQL 17, including pgvector."""

import secrets
import subprocess
import time

import psycopg
from recovery import preflight
from bootstrap import PROJECTS, configure, verify

IMAGE = "pgvector/pgvector@sha256:5b07d56d9dff59b4dcfa6bb385f1870c9c4a2f30389bab4444e8d361e0739061"


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True).strip()


def run(app):
    password = secrets.token_hex(32)
    admin = secrets.token_hex(32)
    role = PROJECTS[app][1]
    db = docker(
        "run", "-d", "-p", "127.0.0.1::5432", "-e", "POSTGRES_PASSWORD=" + admin, IMAGE
    )
    try:
        port = docker("port", db, "5432/tcp").split(":")[-1]
        for _ in range(60):
            try:
                conn = psycopg.connect(
                    host="127.0.0.1",
                    port=port,
                    user="postgres",
                    dbname="postgres",
                    password=admin,
                    autocommit=True,
                )
                break
            except psycopg.OperationalError:
                time.sleep(1)
        else:
            raise TimeoutError("Database unavailable")
        with conn:
            conn.execute(
                "CREATE ROLE anon; CREATE ROLE authenticated; CREATE SCHEMA extensions"
            )
            configure(conn, app, password)
            configure(conn, app, password)
            with psycopg.connect(
                host="127.0.0.1",
                port=port,
                user=role,
                dbname="postgres",
                password=password,
                autocommit=True,
            ) as runtime:
                preflight(runtime)
                verify(runtime, app)
                runtime.execute("CREATE TABLE occupied (id int)")
                try:
                    preflight(runtime)
                except RuntimeError:
                    pass
                else:
                    raise AssertionError("Pause drill accepted a populated project")
            print(app, "passed")
    finally:
        docker("rm", "-fv", db)


for name in PROJECTS:
    run(name)
