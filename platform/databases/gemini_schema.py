"""Plan and apply the private Studio migrations to one hosted Gemini environment.

The SQL is read from the private commit pinned by the Studio gitlink. Output holds
file names, checksums and aggregate measurements only. See README.md.
"""

import hashlib
import json
import os
import re
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass

import psycopg
from psycopg import sql

from bootstrap import (
    API_ROLES, LEDGER_SCHEMA, OBSERVER_SETTINGS, ORG, PROJECTS, ROOT,
    api, check_project, check_roles, configure_runtime, connect, get_role,
)

SUBMODULE = "apps/platform/gemini-studio"
MIGRATIONS = "supabase/migrations"
# docs/plans/gemini-durable-storage.md: projected peak and spare connection bounds.
GATE_BYTES = 350_000_000
MIN_SPARE_CONNECTIONS = 10
SUPPORTED_MAJORS = (17,)
RUN_LOCK = 6243793  # Shared with bootstrap.py reconciliation.
MIGRATION_LOCK = 6243794
CONFIRMATION = "apply gemini schema to production"
VIEW = "background_backlog"


class Refused(RuntimeError):
    """A precondition failed. Messages are safe for public logs."""


@dataclass(frozen=True)
class Migration:
    version: str
    name: str
    sha256: str
    statements: tuple[str, ...]


TOKEN = re.compile(
    r"""(?P<line>--[^\n]*)
      |(?P<block>/\*)
      |(?P<escape>(?<![A-Za-z0-9_$])[eE]'(?:\\.|''|[^'\\])*')
      |(?P<string>'(?:''|[^'])*')
      |(?P<identifier>"(?:""|[^"])*")
      |(?P<dollar>(?<![A-Za-z0-9_$])\$(?P<tag>(?:[A-Za-z_][A-Za-z_0-9]*)?)\$.*?\$(?P=tag)\$)
      |(?P<end>;)
      |(?P<word>[A-Za-z_][A-Za-z_0-9$]*)
      |(?P<unterminated>['"]|(?<![A-Za-z0-9_$])\$(?:[A-Za-z_][A-Za-z_0-9]*)?\$)
      |(?P<other>\s+|.)""",
    re.VERBOSE | re.DOTALL,
)


def split_statements(text):
    """Return (statement, leading keywords) pairs, ignoring quoted and commented text."""
    statements, words, start, position = [], [], 0, 0
    content = False
    while position < len(text):
        match = TOKEN.match(text, position)
        position = match.end()
        kind = match.lastgroup
        if kind == "block":
            depth = 1
            while depth:
                edge = re.compile(r"/\*|\*/").search(text, position)
                if edge is None:
                    raise Refused("Unterminated comment in a migration")
                depth += 1 if edge.group() == "/*" else -1
                position = edge.end()
        elif kind == "unterminated":
            raise Refused("Unterminated quoted text in a migration")
        elif kind == "end":
            if content:
                statements.append((text[start:match.start()], tuple(words)))
            words, start, content = [], position, False
        elif kind != "line" and not match.group().isspace():
            content = True
            if kind == "word" and len(words) < 3:
                words.append(match.group().lower())
    if content:
        statements.append((text[start:], tuple(words)))
    return statements


def transaction_body(name, text):
    """Strip one outer BEGIN/COMMIT so the ledger record commits with the SQL."""
    statements = split_statements(text)
    if statements and statements[0][1] in (("begin",), ("begin", "transaction")):
        if len(statements) < 2 or statements[-1][1] != ("commit",):
            raise Refused(f"Unbalanced transaction in {name}")
        statements = statements[1:-1]
    forbidden = {
        "begin", "start", "commit", "end", "rollback", "abort", "savepoint", "release",
        "prepare", "set", "reset", "discard",
    }
    if not statements or any(not words or words[0] in forbidden for _, words in statements):
        raise Refused(f"Unsupported transaction or session control in {name}")
    return tuple(statement for statement, _ in statements)


def git(repo, *args):
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=False)
    if result.returncode:
        raise Refused("The pinned Studio source is unavailable")
    return result.stdout


def pinned_revision(root):
    """The Studio commit recorded by the checked out infrastructure revision."""
    fields = git(root, "ls-tree", "HEAD", SUBMODULE).decode().split()
    if len(fields) != 4 or fields[:2] != ["160000", "commit"]:
        raise Refused("Studio gitlink is missing")
    return fields[2]


def load_migrations(repo, revision):
    if not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise Refused("Invalid Studio revision")
    entries = git(repo, "ls-tree", "-z", revision, MIGRATIONS + "/").split(b"\0")
    migrations = []
    for entry in filter(None, entries):
        meta, path = entry.decode().split("\t", 1)
        mode, kind, blob = meta.split()
        name = path.removeprefix(MIGRATIONS + "/")
        match = re.fullmatch(r"([0-9]{14})_[a-z0-9_]+\.sql", name)
        if not match or kind != "blob" or mode != "100644":
            raise Refused("Unexpected entry in the Studio migration directory")
        data = git(repo, "cat-file", "blob", blob)
        migrations.append(Migration(
            match[1], name, hashlib.sha256(data).hexdigest(),
            transaction_body(name, data.decode()),
        ))
    migrations.sort(key=lambda item: item.version)
    if not migrations or len({item.version for item in migrations}) != len(migrations):
        raise Refused("Missing or duplicate Studio migration versions")
    return migrations


def digest_of(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def release_digest(revision, migrations):
    """Identity of what sandbox proves: the SQL and the code that applies it."""
    return digest_of({
        "studio_revision": revision,
        "migrations": [[item.name, item.sha256] for item in migrations],
        "runner": [
            hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
            for name in ("gemini_schema.py", "bootstrap.py")
        ],
    })


CHAT_SNAPSHOT = {
    "schema": """SELECT nspname, pg_get_userbyid(nspowner), nspacl::text FROM pg_namespace
                 WHERE nspname IN ('chat', 'extensions')""",
    "relations": """SELECT c.relname, c.relkind, pg_get_userbyid(c.relowner), c.relacl::text,
                      c.relrowsecurity, c.relforcerowsecurity, c.reloptions::text
                    FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='chat'""",
    "columns": """SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull, a.attacl::text
                  FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid
                  JOIN pg_namespace n ON n.oid=c.relnamespace
                  WHERE n.nspname='chat' AND a.attnum > 0 AND NOT a.attisdropped""",
    "functions": """SELECT p.oid::regprocedure::text, pg_get_userbyid(p.proowner), p.proacl::text, md5(p.prosrc)
                    FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='chat'""",
    "types": """SELECT t.typname, pg_get_userbyid(t.typowner), t.typacl::text
                FROM pg_type t JOIN pg_namespace n ON n.oid=t.typnamespace WHERE n.nspname='chat'""",
    "policies": "SELECT * FROM pg_policies WHERE schemaname='chat'",
    "default_privileges": """SELECT pg_get_userbyid(d.defaclrole), n.nspname, d.defaclobjtype, d.defaclacl::text
                             FROM pg_default_acl d LEFT JOIN pg_namespace n ON n.oid=d.defaclnamespace
                             WHERE n.nspname='chat' OR pg_get_userbyid(d.defaclrole) = ANY(%(roles)s)""",
    "roles": """SELECT r.rolname, r.rolsuper, r.rolinherit, r.rolcreaterole, r.rolcreatedb, r.rolcanlogin,
                  r.rolreplication, r.rolbypassrls, r.rolconnlimit, r.rolvaliduntil::text,
                  shobj_description(r.oid, 'pg_authid')
                FROM pg_roles r WHERE r.rolname = ANY(%(roles)s)""",
    "role_settings": """SELECT pg_get_userbyid(setrole), setdatabase, setconfig::text
                        FROM pg_db_role_setting WHERE pg_get_userbyid(setrole) = ANY(%(roles)s)""",
    "memberships": """SELECT pg_get_userbyid(roleid), pg_get_userbyid(member), admin_option
                      FROM pg_auth_members WHERE pg_get_userbyid(roleid) = ANY(%(roles)s)
                        OR pg_get_userbyid(member) = ANY(%(roles)s)""",
    "database_grants": """SELECT CASE a.grantee WHEN 0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END,
                            a.privilege_type
                          FROM pg_database d, aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) a
                          WHERE d.datname=current_database()
                            AND (a.grantee=0 OR pg_get_userbyid(a.grantee) = ANY(%(roles)s))""",
}


def chat_snapshot(conn, project):
    """Catalog state of Chat: structure, ownership and privileges, never rows."""
    params = {"roles": [item.role for item in project.runtimes if item.schemas == ("chat",)]}
    return {
        name: sorted(repr(row) for row in conn.execute(query, params if "%(roles)s" in query else None).fetchall())
        for name, query in CHAT_SNAPSHOT.items()
    }


def roles_of(project):
    return {item.access: item for item in project.runtimes if item.schemas == ("gemini",)}


def database_size(conn):
    return conn.execute("SELECT pg_database_size(current_database())").fetchone()[0]


def inspect(admin, project, foreign_roles):
    """Read-only measurements and privilege preconditions for one project."""
    roles = roles_of(project)
    with admin.transaction():
        admin.execute("SET TRANSACTION READ ONLY")
        check_roles(admin, project, foreign_roles)
        for access in ("owner", "write", "read"):
            if get_role(admin, roles[access]) is None:
                raise Refused("Gemini logins are missing. Run portal-databases configure first")
        if admin.info.server_version // 10000 not in SUPPORTED_MAJORS:
            raise Refused("Unsupported PostgreSQL major version")
        schema = admin.execute(
            """SELECT has_schema_privilege(%(role)s, oid, 'USAGE'), has_schema_privilege(%(role)s, oid, 'CREATE'),
                      has_database_privilege(%(role)s, current_database(), 'CREATE')
               FROM pg_namespace WHERE nspname='gemini'""",
            {"role": roles["owner"].role},
        ).fetchone()
        if schema != (True, True, False):
            raise Refused("Unexpected migration login privileges")
        for item in project.runtimes:
            if item.schemas == ("gemini",) and get_role(admin, item) is not None and admin.execute(
                "SELECT bool_or(has_schema_privilege(%s, oid, 'USAGE')) FROM pg_namespace WHERE nspname='chat'",
                (item.role,),
            ).fetchone()[0]:
                raise Refused("A Gemini login can reach the chat schema")
        limit, reserved, other = admin.execute(
            """SELECT current_setting('max_connections')::int,
                      current_setting('superuser_reserved_connections')::int
                        + coalesce(current_setting('reserved_connections', true)::int, 0),
                      (SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend'
                         AND usename <> ALL(%s) AND pid <> pg_backend_pid())""",
            ([item.role for item in project.runtimes],),
        ).fetchone()
        budget = sum(item.limit for item in project.runtimes)
        return {
            "server_major": admin.info.server_version // 10000,
            "database_bytes": database_size(admin),
            "database_gate_bytes": GATE_BYTES,
            "max_connections": limit,
            "reserved_connections": reserved,
            "other_client_sessions": other,
            "role_connection_budget": budget,
            "spare_connections": limit - reserved - other - budget,
        }


def check_capacity(facts):
    if facts["database_bytes"] >= GATE_BYTES:
        raise Refused("Database size is at or above the gate")
    if facts["spare_connections"] < MIN_SPARE_CONNECTIONS:
        raise Refused("Insufficient connection headroom")


def relation_exists(conn, schema, name):
    return conn.execute(
        """SELECT EXISTS (SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
             WHERE n.nspname=%s AND c.relname=%s)""",
        (schema, name),
    ).fetchone()[0]


def read_ledger(db, environment, project):
    """Applied migrations, after confirming the ledger belongs to this target."""
    with db.transaction():
        db.execute("SET TRANSACTION READ ONLY")
        if not relation_exists(db, LEDGER_SCHEMA, "migrations"):
            occupied = db.execute(
                """SELECT EXISTS (SELECT FROM pg_class c WHERE c.relnamespace=n.oid)
                       OR EXISTS (SELECT FROM pg_proc p WHERE p.pronamespace=n.oid)
                       OR EXISTS (SELECT FROM pg_type t WHERE t.typnamespace=n.oid)
                   FROM pg_namespace n WHERE n.nspname='gemini'"""
            ).fetchone()
            if occupied != (False,):
                raise Refused("The gemini schema holds objects that no ledger records")
            return []
        if db.execute(f"SELECT environment, project_ref FROM {LEDGER_SCHEMA}.target").fetchall() != [
            (environment, project.ref)
        ]:
            raise Refused("The ledger was written for a different target")
        return db.execute(f"SELECT version, name, sha256 FROM {LEDGER_SCHEMA}.migrations ORDER BY version").fetchall()


def pending_migrations(applied, migrations):
    known = {item.version: item for item in migrations}
    for version, name, checksum in applied:
        if version not in known:
            raise Refused(f"Applied version {version} is unknown to the pinned revision")
        if (known[version].name, known[version].sha256) != (name, checksum):
            raise Refused(f"Checksum or name changed for applied version {version}")
    done = {row[0] for row in applied}
    pending = [item for item in migrations if item.version not in done]
    if done and pending and pending[0].version < max(done):
        raise Refused("A pending version precedes an applied version")
    return pending


def provisioning_actions(admin, project):
    observer = roles_of(project)["observe"]
    actions = []
    if not admin.execute("SELECT EXISTS (SELECT FROM pg_namespace WHERE nspname=%s)", (LEDGER_SCHEMA,)).fetchone()[0]:
        actions.append(f"create schema {LEDGER_SCHEMA}")
    if get_role(admin, observer) is None:
        actions.append(f"create role {observer.role}")
    return actions


def provision(admin, project, password):
    """Create the ledger schema and backlog login in one transaction that leaves Chat alone."""
    roles = roles_of(project)
    schema = sql.Identifier(LEDGER_SCHEMA)
    with admin.transaction():
        admin.execute("SET LOCAL lock_timeout = '5s'")
        before = chat_snapshot(admin, project)
        admin.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(schema))
        admin.execute(sql.SQL("REVOKE ALL ON SCHEMA {} FROM {}").format(
            schema, sql.SQL(", ").join([sql.SQL("PUBLIC"), *map(sql.Identifier, API_ROLES)])
        ))
        admin.execute(sql.SQL("GRANT USAGE, CREATE ON SCHEMA {} TO {}").format(
            schema, sql.Identifier(roles["owner"].role)
        ))
        admin.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(schema, sql.Identifier(roles["read"].role)))
        configure_runtime(admin, roles["observe"], password)
        if chat_snapshot(admin, project) != before:
            raise Refused("Provisioning would change the chat catalog")


def create_ledger(db, environment, project):
    recovery = sql.Identifier(roles_of(project)["read"].role)
    with db.transaction():
        db.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK,))
        db.execute(f"""CREATE TABLE IF NOT EXISTS {LEDGER_SCHEMA}.target (
            singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
            environment text NOT NULL, project_ref text NOT NULL)""")
        db.execute(f"""CREATE TABLE IF NOT EXISTS {LEDGER_SCHEMA}.migrations (
            version text PRIMARY KEY, name text NOT NULL, sha256 text NOT NULL,
            studio_revision text NOT NULL, infra_revision text NOT NULL,
            applied_at timestamptz NOT NULL DEFAULT statement_timestamp())""")
        db.execute(f"""CREATE TABLE IF NOT EXISTS {LEDGER_SCHEMA}.runs (
            release_digest text PRIMARY KEY, studio_revision text NOT NULL, infra_revision text NOT NULL,
            plan_digest text NOT NULL, completed_at timestamptz NOT NULL DEFAULT statement_timestamp())""")
        db.execute(
            f"INSERT INTO {LEDGER_SCHEMA}.target (environment, project_ref) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (environment, project.ref),
        )
        db.execute(sql.SQL("GRANT SELECT ON {s}.target, {s}.migrations, {s}.runs TO {r}").format(
            s=sql.Identifier(LEDGER_SCHEMA), r=recovery
        ))


def apply_migration(db, migration, revision, infra_revision):
    try:
        with db.transaction():
            db.execute("SET LOCAL lock_timeout = '5s'")
            db.execute("SET LOCAL statement_timeout = '60s'")
            db.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK,))
            for statement in migration.statements:
                db.execute(statement)
            db.execute(
                f"""INSERT INTO {LEDGER_SCHEMA}.migrations
                    (version, name, sha256, studio_revision, infra_revision) VALUES (%s, %s, %s, %s, %s)""",
                (migration.version, migration.name, migration.sha256, revision, infra_revision),
            )
            if database_size(db) >= GATE_BYTES:
                raise Refused(f"Database size reached the gate during {migration.name}")
    except psycopg.Error as error:
        # Server messages can quote private SQL.
        raise Refused(f"Migration {migration.name} rolled back: {type(error).__name__} {error.sqlstate}") from None


OBSERVER_REACH = """
    SELECT n.nspname || '.' || c.relname
    FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
    WHERE (n.nspname IN ('chat', 'gemini', 'public', %(ledger)s) OR left(n.nspname, 7)='portal_')
      AND has_schema_privilege(%(role)s, n.oid, 'USAGE')
      AND CASE WHEN c.relkind IN ('r','p','v','m','f') THEN
            has_table_privilege(%(role)s, c.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
            OR has_any_column_privilege(%(role)s, c.oid, 'SELECT,INSERT,UPDATE,REFERENCES')
          WHEN c.relkind='S' THEN has_sequence_privilege(%(role)s, c.oid, 'USAGE,SELECT,UPDATE')
          ELSE false END
    UNION ALL
    SELECT p.oid::regprocedure::text
    FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
    WHERE n.nspname IN ('chat', 'gemini', %(ledger)s)
      AND has_schema_privilege(%(role)s, n.oid, 'USAGE') AND has_function_privilege(%(role)s, p.oid, 'EXECUTE')
"""


def verify_observer(admin, project):
    observer = roles_of(project)["observe"]
    reach = admin.execute(OBSERVER_REACH, {"role": observer.role, "ledger": LEDGER_SCHEMA}).fetchall()
    if reach != [(f"gemini.{VIEW}",)]:
        raise Refused("Backlog login privileges differ from the single backlog view")
    if admin.execute(
        "SELECT has_table_privilege(%s, %s, 'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')",
        (observer.role, f"gemini.{VIEW}"),
    ).fetchone()[0]:
        raise Refused("Backlog login can do more than read the view")
    record = get_role(admin, observer)
    settings = admin.execute(
        """SELECT setconfig FROM pg_db_role_setting s JOIN pg_database d ON d.oid=s.setdatabase
           WHERE d.datname=current_database() AND s.setrole=%s::regrole""",
        (observer.role,),
    ).fetchone()
    wanted = {f"{name}={value}" for name, value in OBSERVER_SETTINGS}
    if record != (observer.marker, True, observer.limit, False) or not settings or not wanted <= set(settings[0]):
        raise Refused("Backlog login attributes or limits differ")


def sandbox_proof(open_connection, secrets, release, migrations):
    """Ask the sandbox ledger itself whether this exact release completed there."""
    project = PROJECTS["sandbox"]
    recovery = roles_of(project)["read"]
    with open_connection(project, recovery.role, secrets[recovery.password_key]) as db:
        if not relation_exists(db, LEDGER_SCHEMA, "runs"):
            return False
        applied = read_ledger(db, "sandbox", project)
        completed = db.execute(f"SELECT 1 FROM {LEDGER_SCHEMA}.runs WHERE release_digest=%s", (release,)).fetchone()
    return completed is not None and applied == [(item.version, item.name, item.sha256) for item in migrations]


@contextmanager
def run_lock(admin):
    if not admin.execute("SELECT pg_try_advisory_lock(%s)", (RUN_LOCK,)).fetchone()[0]:
        raise Refused("Another database change holds the lock")
    try:
        yield
    finally:
        if not admin.closed:
            admin.execute("SELECT pg_advisory_unlock(%s)", (RUN_LOCK,))


def run(operation, environment, *, repo, revision, infra_revision, secrets,
        reviewed_digest="", confirmation="", open_connection=connect, report=print):
    if operation not in ("plan", "apply") or environment not in PROJECTS:
        raise Refused("Unknown operation or environment")
    if operation == "apply":
        if not re.fullmatch(r"[a-f0-9]{64}", reviewed_digest):
            raise Refused("Apply requires the reviewed plan digest")
        if confirmation != (CONFIRMATION if environment == "production" else ""):
            raise Refused(f"Production requires the confirmation '{CONFIRMATION}', sandbox takes none")
    project = PROJECTS[environment]
    foreign_roles = [item.role for name, other in PROJECTS.items() if name != environment for item in other.runtimes]
    roles = roles_of(project)
    migrations = load_migrations(repo, revision)
    release = release_digest(revision, migrations)

    with open_connection(project, "postgres", secrets[project.admin_key]) as admin, run_lock(admin):
        facts = inspect(admin, project, foreign_roles)
        with open_connection(project, roles["owner"].role, secrets[roles["owner"].password_key]) as db:
            applied = read_ledger(db, environment, project)
        pending = pending_migrations(applied, migrations)
        actions = provisioning_actions(admin, project)
        plan = {
            "environment": environment,
            "project_ref": project.ref,
            "infra_revision": infra_revision,
            "studio_revision": revision,
            "release_digest": release,
            "applied": [{"name": row[1], "sha256": row[2]} for row in applied],
            "pending": [{"name": item.name, "sha256": item.sha256} for item in pending],
            "provisioning": actions,
        }
        plan_digest = digest_of(plan)
        proven = None
        if environment == "production":
            proven = sandbox_proof(open_connection, secrets, release, migrations)
        report(json.dumps({**plan, **facts, "plan_digest": plan_digest, "sandbox_proof": proven}, indent=2))
        check_capacity(facts)
        if operation == "plan":
            return plan_digest
        if reviewed_digest != plan_digest:
            raise Refused("The plan changed since review. Run plan again")
        if environment == "production" and not proven:
            raise Refused("This release has not completed in sandbox")

        password = secrets[roles["observe"].password_key]
        if len(password) < 32 or password in [
            value for key, value in secrets.items() if key != roles["observe"].password_key
        ]:
            raise Refused("The backlog login needs its own generated credential")
        before = chat_snapshot(admin, project)
        if actions:
            provision(admin, project, password)
        with open_connection(project, roles["owner"].role, secrets[roles["owner"].password_key]) as db:
            create_ledger(db, environment, project)
            if pending_migrations(read_ledger(db, environment, project), migrations) != pending:
                raise Refused("The ledger changed during apply")
            for migration in pending:
                apply_migration(db, migration, revision, infra_revision)
                report(f"applied {migration.name} {migration.sha256}")
            if not relation_exists(db, "gemini", VIEW):
                raise Refused("The pinned migrations provide no backlog view")
            db.execute(sql.SQL("GRANT SELECT ON gemini.{} TO {}").format(
                sql.Identifier(VIEW), sql.Identifier(roles["observe"].role)
            ))
            verify_observer(admin, project)
            with open_connection(project, roles["observe"].role, password) as observer:
                if observer.execute(f"SELECT count(*) FROM gemini.{VIEW}").fetchone() != (2,):
                    raise Refused("Unexpected backlog sample")
            if chat_snapshot(admin, project) != before:
                raise Refused("The chat catalog changed during apply. Investigate before any further run")
            db.execute(
                f"""INSERT INTO {LEDGER_SCHEMA}.runs (release_digest, studio_revision, infra_revision, plan_digest)
                    VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                (release, revision, infra_revision, plan_digest),
            )
        report(json.dumps({
            "completed": environment,
            "release_digest": release,
            "database_bytes": database_size(admin),
            "chat_catalog_sha256": digest_of(before),
            "chat_catalog_unchanged": True,
        }))
        return plan_digest


def main(operation):
    environment = os.environ["TARGET_ENVIRONMENT"]
    if environment not in PROJECTS:
        raise Refused("Unknown environment")
    if api("organizations/" + ORG)["plan"] != "free":
        raise Refused("Expected the approved free organization")
    for name in {environment, "sandbox"}:
        check_project(PROJECTS[name])
    repo = os.environ["STUDIO_REPOSITORY"]
    run(
        operation, environment,
        repo=repo,
        revision=pinned_revision(ROOT.parents[1]),
        infra_revision=os.environ["GITHUB_SHA"],
        secrets={key: value for key, value in os.environ.items() if key.startswith("SUPABASE_") and value
                 and key.endswith("_PASSWORD")},
        reviewed_digest=os.environ.get("REVIEWED_DIGEST", ""),
        confirmation=os.environ.get("PRODUCTION_CONFIRMATION", ""),
    )


if __name__ == "__main__":
    if os.environ.get("GITHUB_REF") != "refs/heads/main" or os.environ.get("GITHUB_ACTIONS") != "true":
        raise SystemExit("Use the protected main workflow")
    try:
        main(sys.argv[1])
    except Refused as error:
        raise SystemExit(f"Refused: {error}") from None
    except psycopg.Error as error:
        raise SystemExit(f"Database check failed: {type(error).__name__} {error.sqlstate}") from None
    except KeyError as error:
        raise SystemExit(f"Refused: missing protected input {error.args[0]}") from None
    except RuntimeError as error:
        # bootstrap.py preconditions carry fixed messages with role or project names.
        raise SystemExit(f"Refused: {error}") from None
