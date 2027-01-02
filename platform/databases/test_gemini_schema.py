"""Exercise the Gemini schema path on two disposable PostgreSQL 17 servers.

Migrations here are synthetic stand-ins that follow the private files' shape. Set
STUDIO_REPOSITORY and STUDIO_REVISION to also apply the real ones from a local clone.
"""

import json
import os
import secrets
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg import sql

import gemini_handoff as handoff
import gemini_schema as schema
from bootstrap import API_ROLES, PROJECTS, inventory, reconcile
from test_runtime import IMAGE, denied, docker, legacy_role

CATALOG = """-- catalog; COMMIT; in a comment
BEGIN;
CREATE TABLE gemini.records (id int PRIMARY KEY, note text NOT NULL DEFAULT 'a;b COMMIT; c');
ALTER TABLE gemini.records ENABLE ROW LEVEL SECURITY;
DO $grant$
DECLARE runtime name;
BEGIN
  SELECT rolname INTO STRICT runtime FROM pg_roles
    WHERE rolname IN ('gemini_prod_runtime', 'gemini_sandbox_runtime');
  EXECUTE format('GRANT SELECT, INSERT ON gemini.records TO %I', runtime);
END
$grant$;
COMMIT;
"""
BACKLOG = """begin;
create view gemini.background_backlog with (security_barrier = true) as
select role, count(r.id)::integer as runnable
from (values ('compression'), ('sync')) as roles(role) left join gemini.records r on false group by role;
revoke all on gemini.background_backlog from public, anon, authenticated, service_role;
commit;
"""
BASE = {"20260101000001_catalog.sql": CATALOG, "20260101000002_backlog.sql": BACKLOG}
THIRD = "20260101000003_more.sql"
GOOD = "BEGIN;\nCREATE TABLE gemini.more (id int);\nCOMMIT;\n"
BROKEN = "BEGIN;\nCREATE TABLE gemini.more (id int);\nSELECT 1/0;\nCOMMIT;\n"
SLOW = "BEGIN;\nSELECT pg_sleep(3);\nCREATE TABLE gemini.more (id int);\nCOMMIT;\n"
INFRA = "0" * 40


def commit(repo, files):
    directory = repo / schema.MIGRATIONS
    directory.mkdir(parents=True, exist_ok=True)
    for old in directory.iterdir():
        old.unlink()
    for name, text in files.items():
        (directory / name).write_text(text)
    for args in (["add", "-A"], ["commit", "-qm", "fixture", "--allow-empty"]):
        subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=fixture", "-c", "user.email=fixture@invalid",
             "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args], check=True,
        )
    return schema.git(repo, "rev-parse", "HEAD").decode().strip()


def refused(action, text):
    try:
        action()
    except (schema.Refused, RuntimeError) as error:
        assert text in str(error), f"expected {text!r}, got {error}"
        return
    raise AssertionError(f"Expected refusal: {text}")


class Cluster:
    """One disposable server standing in for one hosted project."""

    def __init__(self, environment, credentials):
        self.environment = environment
        self.project = PROJECTS[environment]
        self.credentials = credentials
        self.admin_password = secrets.token_hex(32)
        self.superuser_password = secrets.token_hex(32)
        self.name = f"gemini-schema-test-{environment}-{secrets.token_hex(6)}"

    def __enter__(self):
        docker(
            "run", "-d", "--name", self.name, "--pull=missing", "-p", "127.0.0.1::5432",
            "-e", "POSTGRES_PASSWORD=" + self.superuser_password, IMAGE,
        )
        try:
            self.port = docker("port", self.name, "5432/tcp").split(":")[-1]
            for _ in range(60):
                try:
                    self.superuser().close()
                    break
                except psycopg.OperationalError:
                    time.sleep(1)
            else:
                raise TimeoutError("Database unavailable")
            self.reset()
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_):
        docker("rm", "-fv", self.name)

    def login(self, user, password, database="postgres"):
        return psycopg.connect(
            host="127.0.0.1", port=self.port, user=user, password=password, dbname=database,
            autocommit=True, prepare_threshold=None,
        )

    def superuser(self, database="postgres"):
        return self.login("postgres", self.superuser_password, database)

    def open(self, role, password):
        return self.login("project_admin" if role == "postgres" else role, password)

    def reset(self):
        """Return to the state portal-databases configure leaves behind, with live Chat rows."""
        roles = [item.role for item in self.project.runtimes]
        with self.login("postgres", self.superuser_password, "template1") as conn:
            conn.execute("DROP DATABASE postgres WITH (FORCE)")
            conn.execute("CREATE DATABASE postgres")
            for role in (*roles, "project_admin", *API_ROLES):
                conn.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))
        with self.superuser() as conn:
            for role in API_ROLES:
                conn.execute(sql.SQL("CREATE ROLE {}").format(sql.Identifier(role)))
            conn.execute(sql.SQL("CREATE ROLE project_admin LOGIN CREATEROLE PASSWORD {}").format(
                sql.Literal(self.admin_password)))
            conn.execute("ALTER DATABASE postgres OWNER TO project_admin")
            conn.execute("CREATE SCHEMA extensions AUTHORIZATION project_admin")
            conn.execute("CREATE EXTENSION vector WITH SCHEMA extensions")
        app = "llm-chat" if self.environment == "production" else "backstage"
        legacy = self.project.runtimes[0]
        with self.open("postgres", self.admin_password) as admin:
            legacy_role(admin, legacy, self.credentials[legacy.password_key], app)
            reconcile(admin, self.project, self.foreign_roles(), self.credentials)
        chat = next(item for item in self.project.runtimes if item.schemas == ("chat",))
        with self.open(chat.role, self.credentials[chat.password_key]) as db:
            db.execute("CREATE TABLE chat.history (id int PRIMARY KEY, body text)")
            db.execute("INSERT INTO chat.history VALUES (1, 'live row')")

    def foreign_roles(self):
        return [item.role for name, other in PROJECTS.items() if name != self.environment for item in other.runtimes]

    def state(self):
        """Independent superuser view of Chat and of everything the path may create."""
        with self.superuser() as conn:
            chat = schema.chat_snapshot(conn, self.project)
            chat["rows"] = conn.execute("SELECT * FROM chat.history ORDER BY id").fetchall()
            chat["passwords"] = conn.execute(
                "SELECT rolname, rolpassword, xmin::text FROM pg_authid WHERE rolname LIKE 'chat%' ORDER BY 1"
            ).fetchall()
            gemini = conn.execute(
                """SELECT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                   WHERE n.nspname IN ('gemini', 'gemini_ledger') ORDER BY 1, 2"""
            ).fetchall()
            roles = conn.execute("SELECT rolname FROM pg_roles ORDER BY 1").fetchall()
        return chat, gemini, roles


def passwords():
    values = {}
    for project in PROJECTS.values():
        values[project.admin_key] = secrets.token_hex(32)
        for runtime in project.runtimes:
            if runtime.password_key:
                values[runtime.password_key] = secrets.token_hex(32)
    return values


class Harness:
    def __init__(self, clusters, credentials, repo):
        self.clusters, self.credentials, self.repo = clusters, credentials, repo
        self.output = []

    def run(self, operation, environment, revision, **options):
        credentials = {**self.credentials}
        for cluster in self.clusters.values():
            credentials[cluster.project.admin_key] = cluster.admin_password
        return schema.run(
            operation, environment, repo=options.pop("repo", self.repo), revision=revision,
            infra_revision=INFRA, secrets=credentials, report=self.output.append,
            open_connection=lambda project, role, password: self.clusters[
                "production" if project.ref == PROJECTS["production"].ref else "sandbox"
            ].open(role, password),
            **options,
        )

    def apply(self, environment, revision, **options):
        digest = self.run("plan", environment, revision, repo=options.get("repo", self.repo))
        if environment == "production":
            options.setdefault("confirmation", schema.CONFIRMATION)
        return self.run("apply", environment, revision, reviewed_digest=digest, **options)

    def applied(self, environment):
        with self.clusters[environment].superuser() as conn:
            if conn.execute("SELECT to_regclass('gemini_ledger.migrations')").fetchone() == (None,):
                return []
            return [row[0] for row in conn.execute("SELECT name FROM gemini_ledger.migrations ORDER BY 1")]


def test_parser():
    body = schema.transaction_body("ok", CATALOG)
    assert len(body) == 3 and "COMMIT; c" in body[0]
    assert len(schema.transaction_body("bare", "create table a (b int);")) == 1
    assert len(schema.transaction_body("nested", "/* a /* b; */ commit; */ select E'it\\'s;', \"x;y\";")) == 1
    for text in (
        "begin; select 1;", "select 1; commit;", "begin; commit; select 1; commit;", "begin; rollback; commit;",
        "set role other; select 1;", "begin; savepoint a; commit;", "select '", "/* open", "", "begin; commit;",
    ):
        refused(lambda: schema.transaction_body("bad", text), "")


def test_plan_apply_repeat(harness, revision):
    sandbox = harness.clusters["sandbox"]
    before = sandbox.state()
    digest = harness.run("plan", "sandbox", revision)
    assert sandbox.state() == before, "plan wrote to the database"
    report = json.loads(harness.output[-1])
    assert [item["name"] for item in report["pending"]] == sorted(BASE)
    assert all(len(item["sha256"]) == 64 for item in report["pending"])
    assert report["provisioning"] == ["create schema gemini_ledger", "create role gemini_sandbox_backlog"]
    assert report["database_bytes"] < report["database_gate_bytes"]
    text = "".join(harness.output)
    assert "CREATE" not in text and "live row" not in text
    assert not any(value in text for value in harness.credentials.values())

    refused(lambda: harness.run("apply", "sandbox", revision), "reviewed plan digest")
    refused(lambda: harness.run("apply", "sandbox", revision, reviewed_digest="f" * 64), "plan changed")
    refused(lambda: harness.run(
        "apply", "sandbox", revision, reviewed_digest=digest, confirmation=schema.CONFIRMATION,
    ), "sandbox takes none")
    assert sandbox.state() == before

    harness.run("apply", "sandbox", revision, reviewed_digest=digest)
    first = sandbox.state()
    assert first[0] == before[0], "chat changed"
    assert harness.applied("sandbox") == sorted(BASE)
    refused(lambda: harness.run("apply", "sandbox", revision, reviewed_digest=digest), "plan changed")
    harness.apply("sandbox", revision)
    assert sandbox.state() == first
    with sandbox.superuser() as conn:
        assert conn.execute("SELECT count(*) FROM gemini_ledger.runs").fetchone() == (1,)

    # The bootstrap workflow keeps working once the deferred login exists.
    with sandbox.open("postgres", sandbox.admin_password) as admin:
        inventory(admin, sandbox.project, sandbox.foreign_roles())
        reconcile(admin, sandbox.project, sandbox.foreign_roles(), harness.credentials)
    assert sandbox.state()[1:] == first[1:]
    harness.apply("sandbox", revision)


def test_role_denials(harness, revision):
    sandbox = harness.clusters["sandbox"]
    sandbox.reset()
    harness.apply("sandbox", revision)
    password = harness.credentials["SUPABASE_GEMINI_SANDBOX_BACKLOG_PASSWORD"]
    with sandbox.open("gemini_sandbox_backlog", password) as db:
        assert db.execute("SELECT role FROM gemini.background_backlog ORDER BY 1").fetchall() == [
            ("compression",), ("sync",)]
        assert db.execute("SHOW statement_timeout").fetchone() == ("5s",)
        assert db.execute("SHOW default_transaction_read_only").fetchone() == ("on",)
        # Even with the overridable session defaults lifted, grants deny every write.
        db.execute("SET default_transaction_read_only = off")
        for query in (
            "SELECT * FROM gemini.records", "SELECT * FROM chat.history", "SELECT * FROM gemini_ledger.migrations",
            "CREATE TABLE gemini.denied (id int)", "CREATE TABLE public.denied (id int)", "CREATE SCHEMA denied",
            "INSERT INTO gemini.records VALUES (2)", "SET ROLE gemini_sandbox_runtime",
        ):
            denied(db, query)
        try:
            db.execute("SELECT pg_sleep(7)")
        except psycopg.errors.QueryCanceled:
            pass
        else:
            raise AssertionError("Statement timeout did not apply")
        with sandbox.open("gemini_sandbox_backlog", password):
            try:
                sandbox.open("gemini_sandbox_backlog", password).close()
            except psycopg.OperationalError:
                pass
            else:
                raise AssertionError("Connection limit did not apply")
    recovery = harness.credentials["SUPABASE_GEMINI_SANDBOX_RECOVERY_PASSWORD"]
    with sandbox.open("gemini_sandbox_recovery", recovery) as db:
        assert db.execute("SELECT count(*) FROM gemini_ledger.migrations").fetchone() == (2,)
        denied(db, "DELETE FROM gemini_ledger.runs")
    runtime = harness.credentials["SUPABASE_GEMINI_SANDBOX_RUNTIME_PASSWORD"]
    with sandbox.open("gemini_sandbox_runtime", runtime) as db:
        denied(db, "SELECT * FROM gemini_ledger.migrations")
        denied(db, "CREATE TABLE gemini.denied (id int)")
    # Any extra privilege on the backlog login is detected.
    with sandbox.superuser() as conn:
        conn.execute("GRANT SELECT ON gemini.records TO gemini_sandbox_backlog")
    refused(lambda: harness.apply("sandbox", revision), "single backlog view")


def test_partial_failure(harness, repo, revision):
    sandbox = harness.clusters["sandbox"]
    sandbox.reset()
    broken = commit(repo, {**BASE, THIRD: BROKEN})
    before = sandbox.state()[0]
    refused(lambda: harness.apply("sandbox", broken), f"{THIRD} rolled back: DivisionByZero 22012")
    assert harness.applied("sandbox") == sorted(BASE)
    _, relations, _ = sandbox.state()
    assert ("gemini", "more") not in relations
    assert sandbox.state()[0] == before
    with sandbox.superuser() as conn:
        assert conn.execute("SELECT count(*) FROM gemini_ledger.runs").fetchone() == (0,)
    fixed = commit(repo, {**BASE, THIRD: GOOD})
    harness.apply("sandbox", fixed)
    assert harness.applied("sandbox") == sorted([*BASE, THIRD])


def test_history_refusals(harness, repo, revision):
    sandbox = harness.clusters["sandbox"]
    sandbox.reset()
    harness.apply("sandbox", revision)
    settled = sandbox.state()
    for files, message in (
        ({**BASE, "20260101000001_catalog.sql": CATALOG + "-- edited\n"}, "Checksum or name changed"),
        ({"20260101000002_backlog.sql": BACKLOG}, "unknown to the pinned revision"),
        ({**BASE, "20260101000000_early.sql": GOOD}, "precedes an applied version"),
    ):
        changed = commit(repo, files)
        refused(lambda: harness.run("plan", "sandbox", changed), message)
    refused(lambda: harness.run("plan", "sandbox", "1" * 40), "unavailable")
    assert sandbox.state() == settled
    commit(repo, BASE)


def test_wrong_target_and_preconditions(harness, revision):
    sandbox = harness.clusters["sandbox"]
    sandbox.reset()
    # A production run pointed at the sandbox server.
    crossed = Harness({"production": sandbox, "sandbox": sandbox}, dict(harness.credentials), harness.repo)
    crossed.credentials["SUPABASE_LLM_CHAT_DB_PASSWORD"] = sandbox.admin_password
    before = sandbox.state()
    refused(lambda: schema.run(
        "plan", "production", repo=harness.repo, revision=revision, infra_revision=INFRA,
        secrets={**harness.credentials, "SUPABASE_LLM_CHAT_DB_PASSWORD": sandbox.admin_password},
        open_connection=lambda project, role, password: sandbox.open(role, password),
    ), "cross-environment")
    assert sandbox.state() == before

    for grant, revoke, message in (
        ("GRANT USAGE ON SCHEMA chat TO gemini_sandbox_runtime",
         "REVOKE USAGE ON SCHEMA chat FROM gemini_sandbox_runtime", "reach the chat schema"),
        ("GRANT CREATE ON DATABASE postgres TO gemini_sandbox_migration",
         "REVOKE CREATE ON DATABASE postgres FROM gemini_sandbox_migration", "role ownership or attributes"),
        ("REVOKE CREATE ON SCHEMA gemini FROM gemini_sandbox_migration",
         "GRANT CREATE ON SCHEMA gemini TO gemini_sandbox_migration", "migration login privileges"),
        ("CREATE TABLE gemini.stray (id int)", "DROP TABLE gemini.stray", "no ledger records"),
    ):
        with sandbox.superuser() as conn:
            conn.execute(grant)
        refused(lambda: harness.run("plan", "sandbox", revision), message)
        with sandbox.superuser() as conn:
            conn.execute(revoke)

    for attribute, value, message in (
        ("GATE_BYTES", 1, "size is at or above"),
        ("MIN_SPARE_CONNECTIONS", 10_000, "connection headroom"),
        ("SUPPORTED_MAJORS", (16,), "major version"),
    ):
        original = getattr(schema, attribute)
        setattr(schema, attribute, value)
        try:
            refused(lambda: harness.apply("sandbox", revision), message)
        finally:
            setattr(schema, attribute, original)
    assert sandbox.state() == before

    harness.apply("sandbox", revision)
    with sandbox.superuser() as conn:
        conn.execute("UPDATE gemini_ledger.target SET project_ref='elsewhere'")
    refused(lambda: harness.run("plan", "sandbox", revision), "different target")


def test_concurrent_runs(harness, repo):
    sandbox = harness.clusters["sandbox"]
    sandbox.reset()
    slow = commit(repo, {**BASE, THIRD: SLOW})
    digest = harness.run("plan", "sandbox", slow)

    def attempt(_):
        try:
            harness.run("apply", "sandbox", slow, reviewed_digest=digest)
            return "applied"
        except schema.Refused as error:
            return str(error)

    with ThreadPoolExecutor(2) as pool:
        results = sorted(pool.map(attempt, range(2)))
    assert results == ["Another database change holds the lock", "applied"], results
    assert harness.applied("sandbox") == sorted([*BASE, THIRD])
    commit(repo, BASE)


def test_production_requires_sandbox(harness, repo, revision):
    sandbox, production = harness.clusters["sandbox"], harness.clusters["production"]
    sandbox.reset()
    before = production.state()
    digest = harness.run("plan", "production", revision)
    assert json.loads(harness.output[-1])["sandbox_proof"] is False

    def apply(**options):
        return harness.run("apply", "production", revision, reviewed_digest=digest, **options)

    refused(apply, "requires the confirmation")
    refused(lambda: apply(confirmation=schema.CONFIRMATION), "not completed in sandbox")
    other = commit(repo, {**BASE, THIRD: GOOD})
    harness.apply("sandbox", other)
    refused(lambda: apply(confirmation=schema.CONFIRMATION), "not completed in sandbox")
    assert production.state() == before

    sandbox.reset()
    harness.apply("sandbox", revision)
    apply(confirmation=schema.CONFIRMATION)
    assert harness.applied("production") == sorted(BASE)
    assert production.state()[0] == before[0], "chat changed"


HANDOFF = """BEGIN;
CREATE TABLE gemini.mega_ownership (
  singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
  handoff_initialized boolean NOT NULL DEFAULT false, owner_token uuid);
INSERT INTO gemini.mega_ownership DEFAULT VALUES;
ALTER TABLE gemini.mega_ownership ENABLE ROW LEVEL SECURITY;
CREATE TABLE gemini.catalog_receipts (operation text NOT NULL);
ALTER TABLE gemini.catalog_receipts ENABLE ROW LEVEL SECURITY;
COMMIT;
"""


def test_mega_handoff(harness, repo):
    sandbox = harness.clusters["sandbox"]
    sandbox.reset()
    owner = schema.roles_of(sandbox.project)["owner"]
    output = []

    def move(direction, confirmation=None, environment="sandbox"):
        handoff.run(
            direction, environment, password=harness.credentials[owner.password_key], report=output.append,
            confirmation=handoff.CONFIRMATIONS.get(direction, "") if confirmation is None else confirmation,
            open_connection=lambda project, role, password: sandbox.open(owner.role, password),
        )

    def flag():
        with sandbox.superuser() as conn:
            return conn.execute("SELECT handoff_initialized FROM gemini.mega_ownership").fetchall()

    refused(lambda: move("on"), "No Studio migrations")
    harness.apply("sandbox", commit(repo, {**BASE, THIRD: HANDOFF}))
    before = sandbox.state()
    refused(lambda: move("on", ""), "requires the confirmation")
    refused(lambda: move("on", handoff.CONFIRMATIONS["off"]), "requires the confirmation")
    refused(lambda: move("sideways"), "Unknown handoff")
    refused(lambda: move("on", environment="production"), "different target")
    refused(lambda: move("on"), "not been published")
    assert flag() == [(False,)]
    with sandbox.superuser() as conn:
        conn.execute("INSERT INTO gemini.catalog_receipts VALUES ('migration.baseline')")
    for direction, value in (("on", True), ("on", True), ("off", False), ("off", False), ("on", True)):
        move(direction)
        assert flag() == [(value,)]
    assert [json.loads(line)["changed"] for line in output] == [True, False, True, False, True]
    with sandbox.superuser() as conn:
        conn.execute("UPDATE gemini.mega_ownership SET owner_token=gen_random_uuid()")
    refused(lambda: move("off"), "still holds")
    assert flag() == [(True,)] and sandbox.state() == before
    commit(repo, BASE)


def test_private_migrations(harness):
    """Optional local run of the real files. Reports names and checksums only."""
    repo, revision = os.environ["STUDIO_REPOSITORY"], os.environ["STUDIO_REVISION"]
    for cluster in harness.clusters.values():
        cluster.reset()
    for environment in ("sandbox", "production"):
        before = harness.clusters[environment].state()[0]
        harness.apply(environment, revision, repo=repo)
        harness.apply(environment, revision, repo=repo)
        assert harness.clusters[environment].state()[0] == before
    print("private revision", revision, "applied", len(harness.applied("production")), "migrations twice")


def test_workflow_entry(repo, revision):
    """main() reads only the named protected inputs, and the workflow supplies them."""
    root = Path(__file__).resolve().parents[2]
    assert schema.pinned_revision(root)
    workflow = (root / ".github/workflows/gemini-schema.yml").read_text()
    needed = [schema.roles_of(PROJECTS["sandbox"])["read"].password_key]
    for project in PROJECTS.values():
        roles = schema.roles_of(project)
        needed += [project.admin_key, roles["owner"].password_key, roles["observe"].password_key]
    for key in needed:
        assert f"secrets.{key} " in workflow, key
    assert "RUNTIME_PASSWORD" not in workflow
    for confirmation in handoff.CONFIRMATIONS.values():
        assert f"type '{confirmation}'" in workflow
    seen = {}
    originals = {name: getattr(schema, name) for name in ("api", "check_project", "run", "pinned_revision")}
    environment = dict(os.environ)
    try:
        schema.api = lambda path: {"plan": "free"}
        schema.check_project = lambda project: seen.setdefault("checked", []).append(project.name)
        schema.run = lambda operation, target, **options: seen.update(operation=operation, target=target, **options)
        schema.pinned_revision = lambda root: revision
        os.environ.update(
            TARGET_ENVIRONMENT="sandbox", STUDIO_REPOSITORY=str(repo), GITHUB_SHA=INFRA,
            SUPABASE_BACKSTAGE_DB_PASSWORD="admin", SUPABASE_LLM_CHAT_DB_PASSWORD="",
        )
        schema.main("plan")
    finally:
        os.environ.clear()
        os.environ.update(environment)
        for name, value in originals.items():
            setattr(schema, name, value)
    assert seen["checked"] == ["homelab-backstage"] and seen["revision"] == revision
    assert seen["secrets"]["SUPABASE_BACKSTAGE_DB_PASSWORD"] == "admin"
    assert "SUPABASE_LLM_CHAT_DB_PASSWORD" not in seen["secrets"]


@contextmanager
def clusters(credentials):
    with Cluster("sandbox", credentials) as sandbox, Cluster("production", credentials) as production:
        yield {"sandbox": sandbox, "production": production}


def main():
    test_parser()
    credentials = passwords()
    with tempfile.TemporaryDirectory() as directory, clusters(credentials) as servers:
        repo = Path(directory)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        revision = commit(repo, BASE)
        harness = Harness(servers, credentials, repo)
        test_workflow_entry(repo, revision)
        for test, arguments in (
            (test_plan_apply_repeat, (revision,)),
            (test_role_denials, (revision,)),
            (test_partial_failure, (repo, revision)),
            (test_history_refusals, (repo, revision)),
            (test_wrong_target_and_preconditions, (revision,)),
            (test_concurrent_runs, (repo,)),
            (test_production_requires_sandbox, (repo, revision)),
            (test_mega_handoff, (repo,)),
        ):
            # Every case resets its server, and fixture commits stay readable by revision.
            test(harness, *arguments)
            print("passed", test.__name__, flush=True)
        if os.environ.get("STUDIO_REPOSITORY"):
            test_private_migrations(harness)


if __name__ == "__main__":
    main()
