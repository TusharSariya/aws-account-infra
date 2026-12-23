"""Inventory and reconcile private Supabase runtime roles."""

import json
import os
import re
import sys
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.request import Request, urlopen

import psycopg
from psycopg import sql

ROOT = Path(__file__).resolve().parent
POOL = "aws-2-us-east-1.pooler.supabase.com"
ORG = "wyoevncfldummiilqdpd"
API_ROLES = ("anon", "authenticated", "service_role", "authenticator")
PORTAL_SCHEMAS = (
    "portal_app", "portal_auth", "portal_catalog", "portal_kubernetes",
    "portal_permission", "portal_search", "portal_user-settings",
)
DATABASE_QUOTA = 500_000_000
# Migration records live outside `gemini`: Studio recovery rejects unreviewed tables there.
LEDGER_SCHEMA = "gemini_ledger"
OBSERVER_SETTINGS = (
    ("statement_timeout", "5s"),
    ("lock_timeout", "1s"),
    ("idle_in_transaction_session_timeout", "5s"),
    ("default_transaction_read_only", "on"),
)


@dataclass(frozen=True)
class Runtime:
    role: str
    schemas: tuple[str, ...]
    limit: int
    password_key: str | None
    existing: bool = False
    access: str = "owner"
    # Created only by the reviewed Gemini schema path (gemini_schema.py).
    deferred: bool = False

    @property
    def marker(self):
        if self.role == "chat_runtime":
            return "homelab-llm-chat restricted login"
        if self.role == "portal_runtime":
            return "homelab-backstage restricted login"
        return f"homelab-{self.role} restricted login"

    @property
    def search_path(self):
        return (*self.schemas, "extensions") if self.schemas == ("chat",) else self.schemas[:1]


@dataclass(frozen=True)
class Project:
    ref: str
    name: str
    admin_key: str
    runtimes: tuple[Runtime, ...]


def gemini_roles(environment, runtime_limit):
    return (
        Runtime(f"gemini_{environment}_runtime", ("gemini",), runtime_limit,
                f"SUPABASE_GEMINI_{environment.upper()}_RUNTIME_PASSWORD", access="write"),
        Runtime(f"gemini_{environment}_migration", ("gemini",), 1,
                f"SUPABASE_GEMINI_{environment.upper()}_MIGRATION_PASSWORD"),
        Runtime(f"gemini_{environment}_recovery", ("gemini",), 1,
                f"SUPABASE_GEMINI_{environment.upper()}_RECOVERY_PASSWORD", access="read"),
        Runtime(f"gemini_{environment}_backlog", ("gemini",), 2,
                f"SUPABASE_GEMINI_{environment.upper()}_BACKLOG_PASSWORD", access="observe",
                deferred=True),
    )


PROJECTS = {
    "production": Project(
        "mbodjqdemlvzhbjzzjhv", "homelab-llm-chat", "SUPABASE_LLM_CHAT_DB_PASSWORD",
        (
            Runtime("chat_runtime", ("chat",), 12, "SUPABASE_LLM_CHAT_RUNTIME_PASSWORD", True),
            *gemini_roles("prod", 6),
            Runtime("portal_prod_runtime", PORTAL_SCHEMAS, 0, None),
        ),
    ),
    "sandbox": Project(
        "bsgsghhqcveikeciqbgl", "homelab-backstage", "SUPABASE_BACKSTAGE_DB_PASSWORD",
        (
            Runtime("portal_runtime", PORTAL_SCHEMAS, 20, "SUPABASE_BACKSTAGE_RUNTIME_PASSWORD"),
            Runtime("chat_sandbox_runtime", ("chat",), 4, "SUPABASE_CHAT_SANDBOX_RUNTIME_PASSWORD"),
            *gemini_roles("sandbox", 4),
        ),
    ),
}


def api(path):
    request = Request(
        "https://api.supabase.com/v1/" + path,
        headers={"Authorization": "Bearer " + os.environ["SUPABASE_ACCESS_TOKEN"]},
    )
    with urlopen(request, timeout=20) as response:
        return json.load(response)


def check_project(project):
    path = "projects/" + project.ref
    info = api(path)
    if (
        info["organization_id"] != ORG
        or info["name"] != project.name
        or info["region"] != "us-east-1"
        or info["status"] != "ACTIVE_HEALTHY"
        or api(path + "/ssl-enforcement")["currentConfig"]["database"] is not True
    ):
        raise RuntimeError(f"Unexpected project identity, health or TLS for {project.name}")
    config = api(path + "/postgrest")
    for key in ("db_schema", "db_extra_search_path"):
        if any(is_app_schema(name.strip()) for name in (config[key] or "").split(",")):
            raise RuntimeError(f"Private schemas appear in Data API configuration for {project.name}")


def is_app_schema(name):
    return name in ("chat", "gemini", LEDGER_SCHEMA) or name.startswith("portal_")


def connect(project, role, password):
    conn = psycopg.connect(
        host=POOL,
        port=5432,
        dbname="postgres",
        user=f"{role}.{project.ref}",
        password=password,
        sslmode="verify-full",
        sslrootcert=str(ROOT / "prod-ca-2021.crt"),
        connect_timeout=15,
        autocommit=True,
        prepare_threshold=None,
    )
    try:
        if conn.info.server_version < 160000:
            raise RuntimeError(f"Unsupported PostgreSQL role membership semantics for {project.name}")
        conn.execute("SET statement_timeout = '15s'")
    except BaseException:
        conn.close()
        raise
    return conn


def get_role(conn, runtime):
    return conn.execute(
        """SELECT shobj_description(r.oid, 'pg_authid'), rolcanlogin, rolconnlimit,
                  rolsuper OR rolcreatedb OR rolcreaterole OR rolinherit
                    OR rolreplication OR rolbypassrls
                    OR EXISTS (SELECT FROM pg_auth_members m WHERE member=r.oid
                         OR (roleid=r.oid AND m.member <> current_user::regrole))
                    OR has_database_privilege(r.oid, current_database(), 'CREATE')
                    OR has_schema_privilege(r.oid, 'public', 'CREATE')
           FROM pg_roles r WHERE rolname=%s""",
        (runtime.role,),
    ).fetchone()


def check_roles(conn, project, foreign_roles):
    if conn.execute("SELECT count(*) FROM pg_roles WHERE rolname = ANY(%s)", (foreign_roles,)).fetchone() != (0,):
        raise RuntimeError(f"Unexpected cross-environment login in {project.name}")
    for runtime in project.runtimes:
        record = get_role(conn, runtime)
        if record is None and not runtime.existing:
            continue
        if record != (runtime.marker, runtime.password_key is not None, runtime.limit, False):
            raise RuntimeError(f"Unexpected role ownership or attributes for {runtime.role}")
        if runtime.access != "owner" and conn.execute(
            """SELECT EXISTS (
                 SELECT FROM pg_shdepend
                 WHERE refclassid='pg_authid'::regclass AND refobjid=%s::regrole AND deptype='o'
                   AND classid <> 'pg_default_acl'::regclass
                   AND dbid=(SELECT oid FROM pg_database WHERE datname=current_database()))""",
            (runtime.role,),
        ).fetchone()[0]:
            raise RuntimeError(f"Objects owned by restricted role {runtime.role} need a separate review")


def inventory(conn, project, foreign_roles):
    with conn.transaction():
        conn.execute("SET TRANSACTION READ ONLY")
        check_roles(conn, project, foreign_roles)
        size, limit, reserved, other_sessions = conn.execute(
            """SELECT pg_database_size(current_database()),
                      current_setting('max_connections')::int,
                      current_setting('superuser_reserved_connections')::int
                        + coalesce(current_setting('reserved_connections', true)::int, 0),
                      count(*) FILTER (WHERE usename <> ALL(%s) AND pid <> pg_backend_pid())
               FROM pg_stat_activity WHERE backend_type='client backend'""",
            ([runtime.role for runtime in project.runtimes],),
        ).fetchone()
        schemas = conn.execute(
            """SELECT n.nspname,
                      count(c.oid) FILTER (WHERE c.relkind IN ('r','p','m','f')),
                      coalesce(sum(pg_total_relation_size(c.oid))
                        FILTER (WHERE c.relkind IN ('r','m')), 0)::bigint
               FROM pg_namespace n LEFT JOIN pg_class c ON c.relnamespace=n.oid
               WHERE n.nspname IN ('chat', 'gemini', 'public')
                 OR left(n.nspname, 7) = 'portal_'
               GROUP BY n.nspname ORDER BY n.nspname"""
        ).fetchall()
        runtime_sessions = conn.execute(
            """SELECT usename, count(*), count(*) FILTER (WHERE state='active')
               FROM pg_stat_activity WHERE backend_type='client backend'
               AND usename = ANY(%s) GROUP BY usename ORDER BY usename""",
            ([runtime.role for runtime in project.runtimes],),
        ).fetchall()
        budget = sum(runtime.limit for runtime in project.runtimes)
        print(json.dumps({
            "project": project.name,
            "database_bytes": size,
            "database_quota_bytes": DATABASE_QUOTA,
            "max_connections": limit,
            "reserved_connections": reserved,
            "other_client_sessions": other_sessions,
            "runtime_connection_budget": budget,
            "runtime_sessions_by_role": runtime_sessions,
            "schema_relations_and_bytes": schemas,
            "roles_to_create": [
                runtime.role for runtime in provisioned(conn, project) if get_role(conn, runtime) is None
            ],
        }), flush=True)
        if size >= DATABASE_QUOTA or other_sessions + budget + reserved + 1 >= limit:
            raise RuntimeError(f"Insufficient free-tier headroom for {project.name}")
        realtime = conn.execute(
            """SELECT puballtables FROM pg_publication WHERE pubname='supabase_realtime'"""
        ).fetchone()
        if realtime == (True,) or conn.execute(
            """SELECT EXISTS (
                 SELECT 1 FROM pg_publication_tables WHERE pubname='supabase_realtime'
                   AND (schemaname IN ('chat', 'gemini') OR left(schemaname, 7)='portal_')
                 UNION ALL
                 SELECT 1 FROM pg_publication p JOIN pg_publication_namespace pn ON p.oid=pn.pnpubid
                   JOIN pg_namespace n ON pn.pnnspid=n.oid WHERE p.pubname='supabase_realtime'
                   AND (n.nspname IN ('chat', 'gemini') OR left(n.nspname, 7)='portal_'))"""
        ).fetchone()[0]:
            raise RuntimeError(f"Private schemas or tables are published by Realtime in {project.name}")
        known = {name for runtime in project.runtimes for name in runtime.schemas}
        if any(is_app_schema(name) and name not in known for name, _, _ in schemas):
            raise RuntimeError(f"Unmanaged application namespace in {project.name}")


def provisioned(conn, project):
    """Roles this workflow manages: every role except a deferred one not yet created."""
    return [
        runtime for runtime in project.runtimes
        if not runtime.deferred or get_role(conn, runtime) is not None
    ]


def configure_runtime(conn, runtime, password):
    role = sql.Identifier(runtime.role)
    if get_role(conn, runtime) is None:
        if password is None:
            conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN NOINHERIT CONNECTION LIMIT 0").format(role))
        else:
            verifier = conn.pgconn.encrypt_password(
                password.encode(), runtime.role.encode(), b"scram-sha-256"
            )
            conn.execute(
                sql.SQL("CREATE ROLE {} LOGIN NOINHERIT CONNECTION LIMIT {} PASSWORD {}").format(
                    role, sql.Literal(runtime.limit), sql.Literal(verifier.decode())
                )
            )
        conn.execute(
            sql.SQL("COMMENT ON ROLE {} IS {}").format(role, sql.Literal(runtime.marker))
        )
        conn.execute(
            sql.SQL("ALTER ROLE {} IN DATABASE postgres SET search_path TO {}").format(
                role, sql.SQL(", ").join(map(sql.Identifier, runtime.search_path))
            )
        )
    conn.execute(sql.SQL("GRANT CONNECT ON DATABASE postgres TO {}").format(role))
    if runtime.access == "observe":
        for name, value in OBSERVER_SETTINGS:
            conn.execute(sql.SQL("ALTER ROLE {} IN DATABASE postgres SET {} TO {}").format(
                role, sql.Identifier(name), sql.Literal(value)
            ))
    external = sql.SQL(", ").join([sql.SQL("PUBLIC"), *map(sql.Identifier, API_ROLES)])
    if runtime.schemas == ("chat",):
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA extensions")
        conn.execute(sql.SQL("GRANT USAGE ON SCHEMA extensions TO {}").format(role))
    for name in runtime.schemas:
        schema = sql.Identifier(name)
        conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(schema))
        conn.execute(sql.SQL("REVOKE ALL ON SCHEMA {} FROM {}").format(schema, external))
        if runtime.access == "owner":
            conn.execute(sql.SQL("GRANT USAGE, CREATE ON SCHEMA {} TO {}").format(schema, role))
        else:
            conn.execute(sql.SQL("REVOKE CREATE ON SCHEMA {} FROM {}").format(schema, role))
            conn.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(schema, role))

    restrict_defaults(conn, runtime, external)


def configure_gemini_grants(conn, project):
    roles = [runtime for runtime in project.runtimes if runtime.schemas == ("gemini",)]
    (migration,) = [runtime for runtime in roles if runtime.access == "owner"]
    (recovery,) = [runtime for runtime in roles if runtime.access == "read"]
    role = sql.Identifier(recovery.role)
    with as_runtime(conn, migration):
        for kind in ("TABLES", "SEQUENCES"):
            objects = sql.SQL(kind)
            conn.execute(sql.SQL(
                "ALTER DEFAULT PRIVILEGES IN SCHEMA gemini GRANT SELECT ON {} TO {}"
            ).format(objects, role))


@contextmanager
def as_runtime(conn, runtime):
    role = sql.Identifier(runtime.role)
    admin = sql.Identifier(conn.execute("SELECT current_user").fetchone()[0])
    can_set = conn.execute(
        "SELECT pg_has_role(current_user, %s, 'SET')", (runtime.role,)
    ).fetchone()[0]
    # Hosted postgres has ADMIN on custom roles. The enclosing transaction rolls back on failure.
    if not can_set:
        conn.execute(sql.SQL("GRANT {} TO {} WITH SET TRUE, INHERIT FALSE").format(role, admin))
    conn.execute(sql.SQL("SET LOCAL ROLE {}").format(role))
    yield
    conn.execute("RESET ROLE")
    if not can_set:
        conn.execute(sql.SQL("REVOKE {} FROM {}").format(role, admin))
        if conn.execute(
            "SELECT pg_has_role(current_user, %s, 'SET')", (runtime.role,)
        ).fetchone()[0]:
            raise RuntimeError(f"Unexpected administrator membership for {runtime.role}")


def restrict_defaults(conn, runtime, external):
    # Schema-level revokes cannot override global default grants.
    with as_runtime(conn, runtime):
        for kind in ("TABLES", "SEQUENCES", "FUNCTIONS", "TYPES"):
            object_type = sql.SQL(kind)
            conn.execute(sql.SQL("ALTER DEFAULT PRIVILEGES REVOKE ALL ON {} FROM {}").format(
                object_type, external
            ))
            for schema in runtime.schemas:
                conn.execute(sql.SQL(
                    "ALTER DEFAULT PRIVILEGES IN SCHEMA {} REVOKE ALL ON {} FROM {}"
                ).format(sql.Identifier(schema), object_type, external))


def verify_boundaries(conn, project):
    schemas = {schema for runtime in project.runtimes for schema in runtime.schemas}
    for name in sorted(schemas):
        for role in API_ROLES:
            verify_schema(conn, role, name, (False, False))
        for runtime in provisioned(conn, project):
            own = name in runtime.schemas
            verify_schema(conn, runtime.role, name, (own, own and runtime.access == "owner"))


def verify_schema(conn, role, schema, expected):
    result = conn.execute(
        """SELECT has_schema_privilege(%s, %s, 'USAGE'),
                  has_schema_privilege(%s, %s, 'CREATE')""",
        (role, schema, role, schema),
    ).fetchone()
    if result != expected:
        raise RuntimeError(f"Unexpected schema access for {role} in {schema}")


def reconcile(conn, project, foreign_roles, passwords):
    with conn.transaction():
        conn.execute("SET LOCAL lock_timeout = '5s'")
        conn.execute("SELECT pg_advisory_xact_lock(6243793)")
        check_roles(conn, project, foreign_roles)
        for runtime in provisioned(conn, project):
            configure_runtime(conn, runtime, passwords.get(runtime.password_key))
        configure_gemini_grants(conn, project)
        verify_boundaries(conn, project)


def verify_login(conn, runtime):
    with conn.transaction():
        conn.execute("SET TRANSACTION READ ONLY")
        if conn.execute("SELECT current_user, current_schema(), current_schemas(false)").fetchone() != (
            runtime.role, runtime.schemas[0], list(runtime.search_path)
        ):
            raise RuntimeError(f"Unexpected session identity or path for {runtime.role}")
        if runtime.schemas == ("chat",) and conn.execute(
            "SELECT '[1,0]'::vector <-> '[0,0]'::vector"
        ).fetchone() != (1.0,):
            raise RuntimeError("pgvector unavailable")


def verify_existing_logins(conn, project, passwords):
    for runtime in project.runtimes:
        if runtime.password_key and get_role(conn, runtime) is not None:
            with connect(project, runtime.role, passwords[runtime.password_key]) as login:
                verify_login(login, runtime)


def main(operation, evidence):
    if api("organizations/" + ORG)["plan"] != "free":
        raise RuntimeError("Expected the approved free organization")
    if operation == "configure" and not re.fullmatch(
        r"https://github\.com/TusharSariya/aws-account-infra/issues/495#issuecomment-[0-9]+",
        evidence,
    ):
        raise RuntimeError("Configure requires reviewed inventory and restore evidence linked on #495")
    with ExitStack() as stack:
        connections = []
        for project in PROJECTS.values():
            check_project(project)
            conn = stack.enter_context(connect(project, "postgres", os.environ[project.admin_key]))
            foreign_roles = [
                runtime.role for other in PROJECTS.values() if other != project for runtime in other.runtimes
            ]
            inventory(conn, project, foreign_roles)
            connections.append((conn, project, foreign_roles))
        all_keys = [project.admin_key for project in PROJECTS.values()]
        passwords = {}
        for conn, project, _ in connections:
            for runtime in project.runtimes:
                if runtime.password_key and (
                    (operation == "configure" and not runtime.deferred) or get_role(conn, runtime) is not None
                ):
                    passwords[runtime.password_key] = os.environ[runtime.password_key]
            verify_existing_logins(conn, project, passwords)
        supplied = [os.environ[key] for key in all_keys] + list(passwords.values())
        if len(set(supplied)) != len(supplied) or any(len(value) < 32 for value in passwords.values()):
            raise RuntimeError("Use independent generated credentials")
        if operation == "inventory":
            return
        print(f"Reviewed evidence: {evidence}", flush=True)
        for conn, project, foreign_roles in connections:
            reconcile(conn, project, foreign_roles, passwords)
            verify_existing_logins(conn, project, passwords)
            check_project(project)
            print(project.name, "verified TLS, runtime logins, capacity and schema isolation", flush=True)


if __name__ == "__main__":
    if (
        os.environ.get("GITHUB_REF") != "refs/heads/main"
        or os.environ.get("GITHUB_ACTIONS") != "true"
    ):
        raise SystemExit("Use the protected main workflow")
    try:
        main(sys.argv[1], sys.argv[2])
    except psycopg.Error as error:
        # PostgreSQL error context can contain a password verifier or query parameters.
        raise SystemExit(
            f"Database check failed: {type(error).__name__} {error.sqlstate}"
        ) from None
