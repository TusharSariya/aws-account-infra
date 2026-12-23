"""Exercise both project layouts, repeated plans and restore on disposable PostgreSQL 17."""

import secrets
import subprocess
import time
from dataclasses import replace

import psycopg
from psycopg import sql

from contextlib import contextmanager

from bootstrap import (
    API_ROLES, PROJECTS, ROOT, as_runtime, configure_runtime, inventory, reconcile, verify_boundaries, verify_login,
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
    owners = [runtime for runtime in project.runtimes if runtime.access == "owner"]
    for runtime in owners:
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
                if other.schemas != runtime.schemas:
                    other_schema = sql.Identifier(other.schemas[0])
                    denied(db, sql.SQL("CREATE TABLE {}.unexpected (id int)").format(other_schema))
        for outsider in (*API_ROLES, *(other.role for other in project.runtimes if other.schemas != runtime.schemas)):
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
                if other.schemas != runtime.schemas:
                    denied(db, sql.SQL("SELECT value FROM {}.sample").format(sql.Identifier(other.schemas[0])))


    (migration,) = [runtime for runtime in owners if runtime.schemas == ("gemini",)]
    (writer,) = [runtime for runtime in project.runtimes if runtime.access == "write"]
    (recovery,) = [runtime for runtime in project.runtimes if runtime.access == "read"]
    with login(migration.role) as db:
        db.execute("ALTER TABLE sample ENABLE ROW LEVEL SECURITY")
        db.execute("ALTER TABLE sample FORCE ROW LEVEL SECURITY")
        db.execute(sql.SQL("CREATE POLICY sample_migration ON sample TO {} USING (true)").format(
            sql.Identifier(migration.role)
        ))
        db.execute(sql.SQL("CREATE POLICY sample_recovery ON sample FOR SELECT TO {} USING (true)").format(
            sql.Identifier(recovery.role)
        ))
        db.execute(sql.SQL("GRANT SELECT, INSERT ON sample TO {}").format(sql.Identifier(writer.role)))
        db.execute(sql.SQL("GRANT USAGE ON SEQUENCE sample_id_seq TO {}").format(sql.Identifier(writer.role)))
        db.execute(sql.SQL("CREATE POLICY sample_writer_insert ON sample FOR INSERT TO {} WITH CHECK (true)").format(
            sql.Identifier(writer.role)
        ))
        db.execute(sql.SQL("CREATE POLICY sample_writer_read ON sample FOR SELECT TO {} USING (true)").format(
            sql.Identifier(writer.role)
        ))
    for runtime in (writer, recovery):
        with login(runtime.role) as db:
            verify_login(db, runtime)
            assert db.execute("SELECT value FROM sample").fetchone() == (42,)
            denied(db, "CREATE TABLE unexpected (id int)")
            denied(db, "ALTER TABLE sample ADD COLUMN unexpected int")
            denied(db, "UPDATE sample SET value=41")
            denied(db, "DELETE FROM sample")
            denied(db, "TRUNCATE sample")
            denied(db, "SELECT sample_value()")
            if runtime == recovery:
                denied(db, "INSERT INTO sample(value) VALUES (43)")
                denied(db, "SELECT nextval('sample_id_seq')")
            else:
                with db.transaction(force_rollback=True):
                    db.execute("INSERT INTO sample(value) VALUES (43)")


def restore(db, project, login):
    docker("exec", db, "createdb", "-U", "postgres", "restore_test")
    schemas = sorted({name for runtime in project.runtimes for name in runtime.schemas})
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

    (recovery,) = [runtime for runtime in project.runtimes if runtime.access == "read"]
    # Superuser uses SET ROLE to exercise the recovery role's real dump permissions.
    # The disposable restore target already contains schema and role definitions.
    dump = [
        "docker", "exec", db, "pg_dump", "-U", "postgres", "--role=" + recovery.role,
        "--data-only", "--enable-row-security", "--inserts", "--schema=gemini", "postgres",
    ]
    recovery_data = subprocess.check_output(dump, text=True)
    with login("postgres", "restore_test") as conn:
        conn.execute("TRUNCATE TABLE gemini.sample RESTART IDENTITY")
    (migration,) = [
        runtime for runtime in project.runtimes if runtime.schemas == ("gemini",) and runtime.access == "owner"
    ]
    subprocess.run(
        ["docker", "exec", "-i", "-e", "PGOPTIONS=-c role=" + migration.role, db,
         "psql", "-U", "postgres", "-d", "restore_test", "--single-transaction", "-v", "ON_ERROR_STOP=1"],
        input=recovery_data, text=True, stdout=subprocess.DEVNULL, check=True,
    )
    with login(recovery.role, "restore_test") as conn:
        assert conn.execute("SELECT id, value FROM gemini.sample").fetchone() == (1, 42)


def test_transition(admin, project, foreign_roles, passwords):
    (writer,) = [runtime for runtime in project.runtimes if runtime.access == "write"]
    with admin.transaction():
        configure_runtime(admin, replace(writer, access="owner"), passwords[writer.password_key])
        with as_runtime(admin, writer):
            admin.execute("CREATE TABLE gemini.unexpected_owner (id int)")
    try:
        inventory(admin, project, foreign_roles)
    except RuntimeError as error:
        if "Objects owned by restricted role" not in str(error):
            raise
    else:
        raise AssertionError("Transition would strand runtime-owned objects")
    with admin.transaction():
        with as_runtime(admin, writer):
            admin.execute("DROP TABLE gemini.unexpected_owner")


def run(environment, project):
    foreign_roles = [
        runtime.role for other in PROJECTS.values() if other != project for runtime in other.runtimes
    ]
    # Deferred logins are created and tested by test_gemini_schema.py.
    project = replace(project, runtimes=tuple(item for item in project.runtimes if not item.deferred))
    passwords = {runtime.password_key: secrets.token_hex(32) for runtime in project.runtimes if runtime.password_key}
    users = {runtime.role: passwords[runtime.password_key] for runtime in project.runtimes if runtime.password_key}
    users["postgres"] = secrets.token_hex(32)
    users["project_admin"] = secrets.token_hex(32)
    app = "llm-chat" if environment == "production" else "backstage"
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
                if environment == "production":
                    test_transition(admin, project, foreign_roles, passwords)
                before = read_catalog(conn, project)
                inventory(admin, project, foreign_roles)
                assert read_catalog(conn, project) == before
                reconcile(admin, project, foreign_roles, passwords)
                after = read_catalog(conn, project)
                assert set(before).issubset(after)
                reconcile(admin, project, foreign_roles, {
                    **passwords, legacy.password_key: secrets.token_hex(32),
                })
                assert read_catalog(conn, project) == after
                inventory(admin, project, foreign_roles)
            exercise(project, conn, login)
            with login("project_admin") as admin:
                reconcile(admin, project, foreign_roles, passwords)
            (writer,) = [runtime for runtime in project.runtimes if runtime.access == "write"]
            with login(writer.role) as writer_conn:
                denied(writer_conn, "UPDATE sample SET value=41")
            restore(db, project, login)
            print(environment, "passed isolated login, default grant and restore checks")
    finally:
        docker("rm", "-fv", db)


if __name__ == "__main__":
    for name, target in PROJECTS.items():
        run(name, target)
