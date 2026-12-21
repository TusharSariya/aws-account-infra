"""Install and verify private runtime grants. No application data is transferred."""

import os
import sys
from pathlib import Path

import psycopg
from psycopg import sql

ROOT = Path(__file__).resolve().parent
PROJECTS = {
    "backstage": ("bsgsghhqcveikeciqbgl", "portal_runtime", "portal_app", 20),
    "llm-chat": ("mbodjqdemlvzhbjzzjhv", "chat_runtime", "chat", 12),
}
POOL = "aws-2-us-east-1.pooler.supabase.com"


def configure(conn, app, password):
    _, name, schema, limit = PROJECTS[app]
    role = sql.Identifier(name)
    with conn.transaction():
        conn.execute("SET LOCAL lock_timeout = '5s'")
        conn.execute("SELECT pg_advisory_xact_lock(6243793)")
        existing = conn.execute(
            "SELECT shobj_description(oid, 'pg_authid') FROM pg_roles WHERE rolname=%s",
            (name,),
        ).fetchone()
        marker = "homelab-" + app + " restricted login"
        if existing is None:
            conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(role))
            conn.execute(
                sql.SQL("COMMENT ON ROLE {} IS {}").format(role, sql.Literal(marker))
            )
        elif existing != (marker,):
            raise RuntimeError("Existing unmanaged role")
        unsafe = conn.execute(
            """SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication
                OR rolbypassrls OR EXISTS (SELECT FROM pg_auth_members WHERE member=r.oid)
                FROM pg_roles r WHERE rolname=%s""",
            (name,),
        ).fetchone()
        if unsafe != (False,):
            raise RuntimeError("Unexpected runtime privileges")
        conn.execute(sql.SQL("GRANT CONNECT ON DATABASE postgres TO {}").format(role))
        (migration,) = (ROOT / app / "supabase/migrations").glob(
            "*_private_runtime.sql"
        )
        conn.execute(migration.read_text())
        if not conn.execute(
            """SELECT has_schema_privilege(%s, %s, 'CREATE')
                AND NOT has_database_privilege(%s, current_database(), 'CREATE')
                AND NOT has_schema_privilege(%s, 'public', 'CREATE')
                AND NOT has_schema_privilege('anon', %s, 'USAGE')
                AND NOT has_schema_privilege('authenticated', %s, 'USAGE')""",
            (name, schema, name, name, schema, schema),
        ).fetchone()[0]:
            raise RuntimeError("Schema boundary failed")
        verifier = conn.pgconn.encrypt_password(
            password.encode(), name.encode(), b"scram-sha-256"
        )
        conn.execute(
            sql.SQL(
                "ALTER ROLE {} LOGIN NOINHERIT CONNECTION LIMIT {} PASSWORD {}"
            ).format(role, sql.Literal(limit), sql.Literal(verifier.decode()))
        )


def verify(conn, app):
    _, role, schema, _ = PROJECTS[app]
    if conn.execute("SELECT current_user, current_schema()").fetchone() != (
        role,
        schema,
    ):
        raise RuntimeError("Unexpected session identity or search path")
    with conn.transaction(force_rollback=True):
        conn.execute("CREATE TABLE portal_acceptance_probe (id integer primary key)")
        conn.execute("INSERT INTO portal_acceptance_probe VALUES (1)")
        if app == "llm-chat":
            if conn.execute(
                "SELECT '[1,0]'::vector <-> '[0,0]'::vector"
            ).fetchone() != (1.0,):
                raise RuntimeError("pgvector unavailable")
    for statement in (
        "CREATE SCHEMA unexpected",
        "CREATE TABLE public.unexpected (id int)",
    ):
        try:
            with conn.transaction(force_rollback=True):
                conn.execute(statement)
        except psycopg.errors.InsufficientPrivilege:
            continue
        raise RuntimeError("Unexpected create permission")


def main(app):
    ref, role, _, _ = PROJECTS[app]
    password = os.environ["RUNTIME_PASSWORD"]
    if len(password) < 32 or password == os.environ["ADMIN_PASSWORD"]:
        raise RuntimeError("Use independent generated credentials")

    def connect(user, secret):
        return psycopg.connect(
            host=POOL,
            port=5432,
            dbname="postgres",
            user=user + "." + ref,
            password=secret,
            sslmode="verify-full",
            sslrootcert=str(ROOT / "prod-ca-2021.crt"),
            connect_timeout=15,
            autocommit=True,
            prepare_threshold=None,
        )

    with connect("postgres", os.environ["ADMIN_PASSWORD"]) as conn:
        configure(conn, app, password)
    with connect(role, password) as conn:
        verify(conn, app)
    print(app, "verified login, TLS, private schema and denied cross-schema writes")


if __name__ == "__main__":
    if (
        os.environ.get("GITHUB_REF") != "refs/heads/main"
        or os.environ.get("GITHUB_ACTIONS") != "true"
    ):
        raise SystemExit("Use the protected main workflow")
    try:
        main(sys.argv[1])
    except psycopg.Error as error:
        # PostgreSQL error context can include a password verifier or query parameters.
        raise SystemExit(
            f"Database bootstrap failed: {type(error).__name__} {error.sqlstate}"
        ) from None
