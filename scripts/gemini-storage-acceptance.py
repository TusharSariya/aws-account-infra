#!/usr/bin/env python3
"""Synthetic Gemini storage tests on an internal Docker network."""

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import secrets
import subprocess
import tempfile
import time

POSTGRES = "postgres:17-bookworm"
S3 = "localstack/localstack:4.4.0"
RUNTIME = "gemini_sandbox_runtime"
MIGRATION = "gemini_sandbox_migration"
RECOVERY = "gemini_sandbox_recovery"
CHAT = "chat_sandbox_runtime"
BACKLOG = "gemini_sandbox_backlog"
WORKERS = ("worker-01", "worker-02")


class FixtureError(RuntimeError):
    pass


def command(*args, data=None, expected=None):
    result = subprocess.run(
        args, input=data, capture_output=True, text=True, timeout=45, check=False
    )
    if expected:
        if (
            result.returncode == 0
            or expected.casefold() not in result.stderr.casefold()
        ):
            raise FixtureError("Expected synthetic denial was absent")
    elif result.returncode:
        # Secret fixtures and object data are intentionally omitted.
        raise FixtureError(f"Fixture operation failed ({args[0]} {args[1]})")
    return result.stdout.strip()


def wait_for(service, action):
    end = time.monotonic() + 45
    while time.monotonic() < end:
        try:
            return action()
        except FixtureError:
            time.sleep(0.5)
    raise FixtureError(f"Disposable {service} did not become ready")


def migrations(repo, ref):
    head = command("git", "-C", str(repo), "rev-parse", "--verify", ref + "^{commit}")
    objects = command(
        "git",
        "-C",
        str(repo),
        "ls-tree",
        "-r",
        "--name-only",
        head,
        "supabase/migrations",
    ).splitlines()
    files = [name for name in objects if name.endswith(".sql")]
    if not files:
        raise FixtureError("Studio migration fixtures are required")
    return head, [
        command("git", "-C", str(repo), "show", head + ":" + name)
        for name in sorted(files)
    ]


class Fixture:
    def __init__(self, root):
        self.root = root
        self.client = root / "client"
        self.objects = root / "objects"
        self.client.mkdir()
        self.objects.mkdir()
        self.run_id = "gs445-" + secrets.token_hex(5)
        self.children = []
        self.network = False
        self.passwords = {
            role: secrets.token_hex(20)
            for role in (RUNTIME, MIGRATION, RECOVERY, CHAT, BACKLOG)
        }

    def certificate(self):
        command(
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "2",
            "-subj",
            "/CN=gs445-disposable",
            "-addext",
            "subjectAltName=DNS:db.fixture",
            "-keyout",
            str(self.root / "db.key"),
            "-out",
            str(self.root / "db.crt"),
        )
        command(
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "2",
            "-subj",
            "/CN=gs445-untrusted",
            "-keyout",
            str(self.root / "wrong.key"),
            "-out",
            str(self.root / "wrong.crt"),
        )

        for name in ("db.crt", "wrong.crt"):
            (self.client / name).write_bytes((self.root / name).read_bytes())

    def start(self):
        for image in (POSTGRES, S3):
            command("docker", "image", "inspect", image)
        self.certificate()
        command("docker", "network", "create", "--internal", self.run_id)
        self.network = True
        startup = (
            "install -o postgres -g postgres -m 600 /fixture/db.key /tmp/server.key; "
            "exec docker-entrypoint.sh postgres -c ssl=on -c ssl_cert_file=/fixture/db.crt "
            "-c ssl_key_file=/tmp/server.key"
        )
        self.db = self.service(
            "db",
            POSTGRES,
            "--network-alias",
            "db.fixture",
            "--network-alias",
            "wrong.fixture",
            "-e",
            "POSTGRES_HOST_AUTH_METHOD=scram-sha-256",
            "-e",
            "POSTGRES_PASSWORD=" + secrets.token_hex(20),
            "-v",
            f"{self.root}:/fixture:ro",
            "--entrypoint",
            "sh",
            tail=["-ec", startup],
        )
        self.s3 = self.service(
            "s3",
            S3,
            "--network-alias",
            "s3.fixture",
            "-e",
            "SERVICES=s3",
            "-e",
            "DISABLE_EVENTS=1",
            "-e",
            "EAGER_SERVICE_LOADING=1",
        )
        wait_for("PostgreSQL", lambda: self.admin("SELECT 1;"))
        wait_for("S3", lambda: self.aws("list-buckets"))

    def service(self, name, image, *args, tail=()):
        name = self.run_id + "-" + name
        self.children.append(name)
        command(
            "docker",
            "run",
            "-d",
            "--pull",
            "never",
            "--name",
            name,
            "--network",
            self.run_id,
            *args,
            image,
            *tail,
        )
        return name

    def admin(self, sql, *, role=None, expected=None):
        prefix = f"SET ROLE {role};\n" if role else ""
        return command(
            "docker",
            "exec",
            "-i",
            self.db,
            "psql",
            "-XAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "postgres",
            data=prefix + sql + "\n",
            expected=expected,
        )

    def sql(
        self,
        worker,
        role,
        sql,
        *,
        expected=None,
        host="db.fixture",
        ca="db.crt",
        password=None,
    ):
        return command(
            "docker",
            "run",
            "-i",
            "--rm",
            "--pull",
            "never",
            "--network",
            self.run_id,
            "--hostname",
            worker,
            "-v",
            f"{self.client}:/fixture:ro",
            "-e",
            "PGSSLMODE=verify-full",
            "-e",
            f"PGSSLROOTCERT=/fixture/{ca}",
            "-e",
            "PGCONNECT_TIMEOUT=5",
            "-e",
            "PGPASSWORD=" + (password or self.passwords[role]),
            POSTGRES,
            "psql",
            "-h",
            host,
            "-U",
            role,
            "-d",
            "postgres",
            "-XAt",
            "-v",
            "ON_ERROR_STOP=1",
            data=sql + "\n",
            expected=expected,
        )

    def aws(self, operation, *args, worker="bootstrap", expected=None):
        return command(
            "docker",
            "run",
            "--rm",
            "--pull",
            "never",
            "--network",
            self.run_id,
            "--hostname",
            worker,
            "--entrypoint",
            "aws",
            "-v",
            f"{self.objects}:/fixture",
            "-e",
            "AWS_ACCESS_KEY_ID=test",
            "-e",
            "AWS_SECRET_ACCESS_KEY=test",
            "-e",
            "AWS_DEFAULT_REGION=us-east-1",
            "-e",
            "AWS_EC2_METADATA_DISABLED=true",
            "-e",
            "NO_PROXY=*",
            "-e",
            "AWS_MAX_ATTEMPTS=1",
            S3,
            "--cli-connect-timeout",
            "3",
            "--cli-read-timeout",
            "3",
            "--endpoint-url",
            "http://s3.fixture:4566",
            "s3api",
            operation,
            *args,
            expected=expected,
        )

    def bootstrap(self, sql_migrations):
        roles = "".join(
            f"CREATE ROLE {role} LOGIN CONNECTION LIMIT {limit} PASSWORD '{self.passwords[role]}';\n"
            for role, limit in (
                (RUNTIME, 4),
                (MIGRATION, 1),
                (RECOVERY, 1),
                (CHAT, 4),
                (BACKLOG, 1),
            )
        )
        self.admin(
            roles
            + "CREATE ROLE anon; CREATE ROLE authenticated; CREATE ROLE service_role;"
            "CREATE SCHEMA gemini; REVOKE ALL ON SCHEMA gemini FROM PUBLIC, anon, authenticated, service_role;"
            f"GRANT USAGE, CREATE ON SCHEMA gemini TO {MIGRATION};"
            f"GRANT USAGE ON SCHEMA gemini TO {RUNTIME}, {RECOVERY}, {BACKLOG};"
            f"ALTER DEFAULT PRIVILEGES FOR ROLE {MIGRATION} IN SCHEMA gemini "
            f"GRANT SELECT ON TABLES TO {RECOVERY};"
            f"ALTER DEFAULT PRIVILEGES FOR ROLE {MIGRATION} IN SCHEMA gemini "
            f"GRANT SELECT ON SEQUENCES TO {RECOVERY};"
        )
        # The fixture applies the checked-in application SQL as the migration identity.
        for number, migration in enumerate(sql_migrations, start=1):
            try:
                self.sql("fixture-migration", MIGRATION, migration)
            except FixtureError as error:
                raise FixtureError(
                    f"Studio migration {number} failed as the restricted migration role"
                ) from error
        self.bootstrap_objects()

    def bootstrap_objects(self):
        self.aws("create-bucket", "--bucket", "studio-fixture")
        self.aws(
            "put-bucket-versioning",
            "--bucket",
            "studio-fixture",
            "--versioning-configuration",
            "Status=Enabled",
        )

    def worker(self, name):
        first_id = f"{name}-fixture"
        self.sql(
            name,
            RUNTIME,
            f"INSERT INTO gemini.image_generation_requests (request_id, input_version) "
            f"VALUES ('{('1' if name.endswith('01') else '2') * 8}-0000-0000-0000-000000000000','{first_id}');",
        )
        query = f"SELECT count(*) FROM gemini.image_generation_requests WHERE input_version='{first_id}';"
        if (
            self.sql(name, RUNTIME, query) != "1"
            or self.sql(name, RECOVERY, query) != "1"
        ):
            raise FixtureError("Runtime or recovery read-back differed")
        self.sql(name, MIGRATION, "SELECT current_schema();")
        self.sql(name, CHAT, query, expected="permission denied")
        self.sql(name, BACKLOG, query, expected="permission denied")
        if (
            self.sql(name, BACKLOG, "SELECT count(*) FROM gemini.background_backlog;")
            != "2"
        ):
            raise FixtureError("Scoped observer did not see exactly two aggregate rows")
        if (
            self.sql(
                name,
                RUNTIME,
                "SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid();",
            )
            != "t"
        ):
            raise FixtureError("Runtime connection did not use TLS")
        for role in ("anon", "authenticated", "service_role"):
            self.admin(query, role=role, expected="permission denied")
        self.sql(
            name,
            RECOVERY,
            "UPDATE gemini.image_generation_requests SET input_version='denied';",
            expected="permission denied",
        )
        self.sql(
            name,
            RUNTIME,
            "CREATE TABLE gemini.denied (id int);",
            expected="permission denied",
        )
        self.sql(
            name,
            RUNTIME,
            query,
            host="wrong.fixture",
            expected="does not match host name",
        )
        self.sql(
            name, RUNTIME, query, ca="wrong.crt", expected="certificate verify failed"
        )

        self.worker_projection(name)
        self.worker_objects(name)
        print(
            json.dumps(
                {
                    "workerFixture": name,
                    "postgres": "passed",
                    "galleryProjection": "passed",
                    "versionedObjects": "passed",
                }
            )
        )

    def worker_projection(self, name):
        record = f"{name}-gallery"
        write = f"""
            WITH next_generation AS (
                UPDATE gemini.catalog_clock
                SET generation = generation + 1 WHERE singleton RETURNING generation
            ), image AS (
                INSERT INTO gemini.catalog_revisions (kind, record_id, revision, generation, deleted, data)
                SELECT 'image', '{record}', 1, generation, false, '{{}}'::jsonb
                FROM next_generation RETURNING generation
            )
            INSERT INTO gemini.gallery_projection (
                generation, generated_at, day, prompt, folded_prompt, prompt_words,
                searchable_words, modified_at, starred
            )
            SELECT generation, '2026-12-01T00:00:00Z', '2026-12-01',
                   'Synthetic fixture', 'synthetic fixture', ARRAY['synthetic'],
                   ARRAY['synthetic'], '2026-12-01T00:00:00Z', false FROM image;
        """
        query = f"""
            SELECT prompt FROM gemini.gallery_projection p
            JOIN gemini.catalog_revisions r USING (generation)
            WHERE r.kind = 'image' AND r.record_id = '{record}' AND NOT r.deleted;
        """
        self.sql(name, RUNTIME, "BEGIN;" + write + "ROLLBACK;")
        if self.sql(name, RUNTIME, query):
            raise FixtureError("Rolled-back gallery projection was visible")
        self.sql(name, RUNTIME, write)
        for role in (RUNTIME, RECOVERY):
            if self.sql(name, role, query) != "Synthetic fixture":
                raise FixtureError(
                    "Gallery projection did not match its catalog revision"
                )
        for role in (CHAT, BACKLOG):
            self.sql(name, role, query, expected="permission denied")
        for role in ("anon", "authenticated", "service_role"):
            self.admin(query, role=role, expected="permission denied")
        self.sql(
            name,
            RECOVERY,
            "INSERT INTO gemini.gallery_projection DEFAULT VALUES;",
            expected="permission denied",
        )
        self.sql(
            name,
            RUNTIME,
            "UPDATE gemini.gallery_projection SET starred=true;",
            expected="permission denied",
        )

    def worker_objects(self, name):
        content = f"synthetic active bytes for {name}\n".encode()
        source = self.objects / (name + ".source")
        source.write_bytes(content)
        digest = hashlib.sha256(content)
        key = "v1/active/" + digest.hexdigest()
        path = str("/fixture/" + source.name)
        options = (
            "--bucket",
            "studio-fixture",
            "--key",
            key,
            "--body",
            path,
            "--server-side-encryption",
            "AES256",
            "--if-none-match",
            "*",
            "--checksum-sha256",
            base64.b64encode(digest.digest()).decode(),
        )
        receipt = json.loads(self.aws("put-object", *options, worker=name))
        version = receipt.get("VersionId")
        if not version or version == "null":
            raise FixtureError("Object version was not returned")
        output = name + ".readback"
        self.aws(
            "get-object",
            "--bucket",
            "studio-fixture",
            "--key",
            key,
            "--version-id",
            version,
            "/fixture/" + output,
            worker=name,
        )
        if (self.objects / output).read_bytes() != content:
            raise FixtureError("Exact-version read differed")
        self.aws("put-object", *options, worker=name, expected="PreconditionFailed")

    def connection_limit(self):
        query = f"SELECT count(*) FROM pg_stat_activity WHERE usename = '{RUNTIME}';"

        def saturated():
            if self.admin(query) != "4":
                raise FixtureError("Runtime connections have not reached their cap")

        with ThreadPoolExecutor(max_workers=4) as workers:
            sessions = [
                workers.submit(
                    self.sql,
                    WORKERS[index % len(WORKERS)],
                    RUNTIME,
                    "SELECT pg_sleep(5);",
                )
                for index in range(4)
            ]
            wait_for("runtime connections", saturated)
            self.sql(
                WORKERS[1],
                RUNTIME,
                "SELECT 1;",
                expected="too many connections for role",
            )
            for session in sessions:
                session.result()
        if self.sql(WORKERS[0], RUNTIME, "SELECT 1;") != "1":
            raise FixtureError("Runtime connection did not recover after release")
        print(json.dumps({"connectionCap": 4, "reconnect": "passed"}))

    def rotate(self):
        previous = self.passwords[RUNTIME]
        fresh = secrets.token_hex(20)
        self.admin(f"ALTER ROLE {RUNTIME} PASSWORD '{fresh}';")
        self.passwords[RUNTIME] = fresh
        for worker in WORKERS:
            if self.sql(worker, RUNTIME, "SELECT current_user;") != RUNTIME:
                raise FixtureError("Refreshed login did not authenticate")
            self.sql(
                worker,
                RUNTIME,
                "SELECT 1;",
                password=previous,
                expected="password authentication failed",
            )
        self.admin(f"ALTER ROLE {RUNTIME} VALID UNTIL '2000-01-01';")
        for worker in WORKERS:
            self.sql(
                worker, RUNTIME, "SELECT 1;", expected="password authentication failed"
            )
        print(
            json.dumps(
                {
                    "rotation": "both workers accepted replacement and rejected retired and expired credentials"
                }
            )
        )

    def close(self):
        for child in reversed(self.children):
            subprocess.run(
                ["docker", "rm", "-f", "-v", child],
                capture_output=True,
                check=False,
                timeout=15,
            )
        if self.network:
            command("docker", "network", "rm", self.run_id)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--studio-repo", required=True, type=Path)
    parser.add_argument("--studio-ref", default="origin/homelab/kubernetes")
    args = parser.parse_args()
    try:
        revision, sql = migrations(args.studio_repo, args.studio_ref)
        with tempfile.TemporaryDirectory(prefix="gs445-") as directory:
            fixture = Fixture(Path(directory))
            try:
                fixture.start()
                fixture.bootstrap(sql)
                for worker in WORKERS:
                    fixture.worker(worker)
                fixture.connection_limit()
                fixture.rotate()
                print(
                    json.dumps(
                        {"studioRevision": revision, "syntheticFixtures": "passed"}
                    )
                )
            finally:
                fixture.close()
    except (FixtureError, OSError, subprocess.SubprocessError, ValueError) as error:
        detail = (
            str(error)
            if isinstance(error, FixtureError)
            else "Disposable fixture error"
        )
        print(json.dumps({"syntheticFixtures": "failed", "error": detail}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
