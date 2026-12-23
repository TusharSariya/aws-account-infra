"""Exercise both project layouts, repeated plans and restore on disposable PostgreSQL 17."""

import secrets
import subprocess
import time

import psycopg
from psycopg import sql

from contextlib import contextmanager

from bootstrap import (
    API_ROLES, PROJECTS, ROOT, inventory, reconcile, verify_boundaries, verify_login,
)

IMAGE = "pgvector/pgvector@sha256:5b07d56d9dff59b4dcfa6bb385f1870c9c4a2f30389bab4444e8d361e0739061"


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True).strip()


def legacy_role(conn, runtime, password, app):
    role = sql.Identifier(runtime.role)
    conn.execute(
        sql.SQL("CREATE ROLE {} LOGIN NOINHERIT CONNECTION LIMIT {} PASSWORD {}").format(
            role, sql.Literal(runtime.limit), sql.Literal(password)
        )
    )
    conn.execute(sql.SQL("COMMENT ON ROLE {} IS {}").format(role, sql.Literal(runtime.marker)))
    (migration,) = (ROOT / app / "supabase/migrations").glob("*_private_runtime.sql")
    conn.execute(migration.read_text())


def read_catalog(conn, project):
    roles = [runtime.role for runtime in project.runtimes]
    rows = conn.execute(
        """SELECT rolname, rolpassword, rolconnlimit, xmin::text
           FROM pg_authid WHERE rolname = ANY(%s) ORDER BY rolname""",
        (roles,),
    ).fetchall()
    return rows


def denied(conn, query):
    try:
        with conn.transaction(force_rollback=True):
            conn.execute(query)
    except psycopg.errors.InsufficientPrivilege:
        return
    raise AssertionError("Cross-boundary access succeeded")


@contextmanager
def session(login, runtime, database="postgres"):
    if runtime.password_key:
        with login(runtime.role, database) as conn:
            yield conn
        return
    with login("postgres", database) as conn:
        assert conn.execute("SELECT rolcanlogin FROM pg_roles WHERE rolname=%s", (runtime.role,)).fetchone() == (False,)
        conn.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(runtime.role)))
        conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(runtime.schemas[0])))
        yield conn


def exercise(project, conn, login):
    for runtime in project.runtimes:
        schema = sql.Identifier(runtime.schemas[0])
        with session(login, runtime) as db:
            verify_login(db, runtime)
            db.execute("CREATE TABLE sample (id int GENERATED ALWAYS AS IDENTITY, value int NOT NULL)")
            db.execute("INSERT INTO sample (value) VALUES (42)")
            db.execute("CREATE FUNCTION sample_value() RETURNS int LANGUAGE SQL AS 'SELECT 42'")
            assert db.execute("SELECT value FROM sample").fetchone() == (42,)
            assert db.execute("SELECT sample_value()").fetchone() == (42,)
            denied(db, "CREATE TABLE public.unexpected (id int)")
            denied(db, "CREATE SCHEMA unexpected")
            for other in project.runtimes:
                if other != runtime:
                    other_schema = sql.Identifier(other.schemas[0])
                    denied(db, sql.SQL("CREATE TABLE {}.unexpected (id int)").format(other_schema))
        for outsider in (*API_ROLES, *(other.role for other in project.runtimes if other != runtime)):
            permissions = conn.execute(
                """SELECT has_table_privilege(%s, %s, 'SELECT'),
                          has_sequence_privilege(%s, %s, 'USAGE'),
                          has_function_privilege(%s, %s, 'EXECUTE')""",
                (
                    outsider, schema.as_string(conn) + ".sample",
                    outsider, schema.as_string(conn) + ".sample_id_seq",
                    outsider, schema.as_string(conn) + ".sample_value()",
                ),
            ).fetchone()
            assert permissions == (False, False, False)
    for runtime in project.runtimes:
        with session(login, runtime) as db:
            for other in project.runtimes:
                if other != runtime:
                    denied(db, sql.SQL("SELECT value FROM {}.sample").format(sql.Identifier(other.schemas[0])))


def restore(db, project, login):
    docker("exec", db, "createdb", "-U", "postgres", "restore_test")
    schemas = [name for runtime in project.runtimes for name in runtime.schemas]
    dump = ["docker", "exec", db, "pg_dump", "-U", "postgres", "--format=custom", "postgres"]
    for name in schemas:
        dump.extend(["--schema", name])
    with subprocess.Popen(dump, stdout=subprocess.PIPE) as backup:
        subprocess.run(
            ["docker", "exec", "-i", db, "pg_restore", "-U", "postgres",
             "--exit-on-error", "--single-transaction", "--dbname=restore_test"],
            stdin=backup.stdout,
            check=True,
        )
        if backup.wait() != 0:
            raise RuntimeError("Disposable backup failed")
    with login("postgres", "restore_test") as conn:
        verify_boundaries(conn, project)
    for runtime in project.runtimes:
        with session(login, runtime, "restore_test") as conn:
            query = sql.SQL("SELECT value FROM {}.sample").format(sql.Identifier(runtime.schemas[0]))
            assert conn.execute(query).fetchone() == (42,)


def run(environment, project):
    passwords = {runtime.password_key: secrets.token_hex(32) for runtime in project.runtimes if runtime.password_key}
    users = {runtime.role: passwords[runtime.password_key] for runtime in project.runtimes if runtime.password_key}
    users["postgres"] = secrets.token_hex(32)
    users["project_admin"] = secrets.token_hex(32)
    app = "llm-chat" if environment == "production" else "backstage"
    foreign_roles = [
        runtime.role for other in PROJECTS.values() if other != project for runtime in other.runtimes
    ]
    db = docker(
        "run", "-d", "--pull=missing", "-p", "127.0.0.1::5432", "-e",
        "POSTGRES_PASSWORD=" + users["postgres"], IMAGE,
    )
    try:
        port = docker("port", db, "5432/tcp").split(":")[-1]

        def login(user, database="postgres"):
            return psycopg.connect(
                host="127.0.0.1", port=port, user=user, dbname=database,
                password=users[user], autocommit=True
            )

        for _ in range(60):
            try:
                conn = login("postgres")
                break
            except psycopg.OperationalError:
                time.sleep(1)
        else:
            raise TimeoutError("Database unavailable")
        with conn:
            for role in API_ROLES:
                conn.execute(sql.SQL("CREATE ROLE {}").format(sql.Identifier(role)))
            conn.execute(sql.SQL("CREATE ROLE project_admin LOGIN CREATEROLE PASSWORD {}").format(
                sql.Literal(users["project_admin"])
            ))
            conn.execute("ALTER DATABASE postgres OWNER TO project_admin")
            conn.execute("CREATE SCHEMA extensions AUTHORIZATION project_admin")
            conn.execute("CREATE EXTENSION vector WITH SCHEMA extensions")
            legacy = project.runtimes[0]
            with login("project_admin") as admin:
                legacy_role(admin, legacy, users[legacy.role], app)
                before = read_catalog(conn, project)
                inventory(admin, project, foreign_roles)
                assert read_catalog(conn, project) == before
                reconcile(admin, project, foreign_roles, passwords)
                after = read_catalog(conn, project)
                assert before[0] in after
                reconcile(admin, project, foreign_roles, {
                    **passwords, legacy.password_key: secrets.token_hex(32),
                })
                assert read_catalog(conn, project) == after
                inventory(admin, project, foreign_roles)
            exercise(project, conn, login)
            restore(db, project, login)
            print(environment, "passed isolated login, default grant and restore checks")
    finally:
        docker("rm", "-fv", db)


if __name__ == "__main__":
    for name, target in PROJECTS.items():
        run(name, target)
