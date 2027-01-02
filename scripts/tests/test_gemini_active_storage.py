import copy
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "gemini-active-storage.py"
SENTINEL = "never-echo-this-diagnostic"
FIXTURE_ADDRESS = 'aws_iam_role.gemini_active["web"]'
FIXTURE_REVISION = "a" * 40


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL is required")
class ActiveStorageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.scratch.cleanup)
        cls.root = Path(cls.scratch.name)
        active_roles = ("web", "recovery")
        catalog_roles = ("writer", "monitor", "restore")
        for role in (*active_roles, *catalog_roles):
            for component in ("issuer", "leaf"):
                pin = cls.root / f"{role}-{component}.pin"
                pin.write_text(f"disposable-{role}-{component}\n")
                pin.chmod(0o600)
            result = cls.invoke(
                "issue", "--group", "active" if role in active_roles else "catalog", "--role", role, "--suffix", "fixture", "--directory", cls.root / role,
                "--issuer-pass-file", cls.root / f"{role}-issuer.pin",
                "--leaf-pass-file", cls.root / f"{role}-leaf.pin",
            )
            if result.returncode:
                raise RuntimeError(result.stderr)
        cls.payload = cls.root / "input.json"
        result = cls.invoke("public-input", *cls.public_args(), "--enable-web", "--output", cls.payload)
        if result.returncode:
            raise RuntimeError(result.stderr)
        cls.input = cls.payload.read_text()
        cls.catalog_payload = cls.root / "catalog-input.json"
        options = []
        for role in catalog_roles:
            options.extend([
                f"--{role}-issuer", cls.root / role / "issuer.pem",
                f"--{role}-leaf", cls.root / role / "leaf.pem",
            ])
        result = cls.invoke("catalog-public-input", *options, "--enable-writer", "--output", cls.catalog_payload)
        if result.returncode:
            raise RuntimeError(result.stderr)
        cls.catalog_input = cls.catalog_payload.read_text()

    @classmethod
    def invoke(cls, *args, env=None):
        return subprocess.run(
            [sys.executable, SCRIPT, *map(str, args)], text=True, capture_output=True, env=env, check=False,
        )

    @classmethod
    def public_args(cls, web_leaf=None):
        return (
            "--web-issuer", cls.root / "web/issuer.pem",
            "--web-leaf", web_leaf or cls.root / "web/leaf.pem",
            "--recovery-issuer", cls.root / "recovery/issuer.pem",
            "--recovery-leaf", cls.root / "recovery/leaf.pem",
        )

    def test_custody_and_exact_public_inputs(self):
        data = json.loads(self.input)
        self.assertNotEqual(data["web"]["ca_pem"], data["recovery"]["ca_pem"])
        self.assertEqual(data["web"]["allowed_names"], ["gemini-active-web-fixture"])
        self.assertEqual(data["recovery"]["allowed_names"], ["gemini-active-recovery-fixture"])
        self.assertTrue(data["web"]["enabled"])
        self.assertFalse(data["recovery"]["enabled"])
        self.assertNotIn("PRIVATE KEY", self.input)
        catalog = json.loads(self.catalog_input)
        self.assertEqual(set(catalog), {"writer", "monitor", "restore"})
        self.assertEqual(len({role["ca_pem"] for role in (*data.values(), *catalog.values())}), 5)
        for role, config in catalog.items():
            self.assertEqual(config["enabled"], role == "writer")
            self.assertEqual(config["allowed_names"], [f"gemini-catalog-{role}-fixture"])
        for role in (*data, *catalog):
            for component in ("issuer", "leaf"):
                key = self.root / role / f"{component}.encrypted.pem"
                self.assertTrue(key.read_text().startswith("-----BEGIN ENCRYPTED PRIVATE KEY-----\n"))
                self.assertEqual(key.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.payload.stat().st_mode & 0o777, 0o600)

    def test_reject_cross_issuer_and_existing_output(self):
        dest = self.root / "bad.json"
        result = self.invoke("public-input", *self.public_args(self.root / "recovery/leaf.pem"), "--output", dest)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(dest.exists())
        result = self.invoke("public-input", *self.public_args(), "--output", self.payload)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.payload.read_text(), self.input)

    def add_leaf(self, role, suffix, name, issuer=None):
        pin = self.root / f"{name}.pin"
        pin.write_text(f"disposable-{name}\n")
        pin.chmod(0o600)
        options = ["--issuer-directory", self.root / issuer] if issuer else []
        issuer_pin = self.root / f"{issuer or role}-issuer.pin"
        if not issuer:
            issuer_pin.write_text(f"disposable-{name}-issuer\n")
            issuer_pin.chmod(0o600)
        return self.invoke(
            "issue", "--role", role, "--suffix", suffix, "--directory", self.root / name, *options,
            "--issuer-pass-file", issuer_pin, "--leaf-pass-file", pin,
        )

    def test_generation_leaf_reuses_only_the_web_issuer(self):
        result = self.add_leaf("web", "generation-a", "web-generation", issuer="web")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / "web-generation/issuer.pem").exists())
        output = self.root / "generation.json"
        result = self.invoke(
            "public-input", *self.public_args(), "--web-leaf", self.root / "web-generation/leaf.pem",
            "--output", output,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(output.read_text())["web"]["allowed_names"],
                         ["gemini-active-web-fixture", "gemini-active-web-generation-a"])
        result = self.add_leaf("web", "generation-b", "wrong-issuer", issuer="recovery")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / "wrong-issuer").exists())

    def test_migration_is_optional_and_needs_an_approved_prefix(self):
        self.assertNotIn("migration", json.loads(self.input))
        result = self.add_leaf("migration", "fixture", "migration")
        self.assertEqual(result.returncode, 0, result.stderr)
        leaf = ["--migration-issuer", self.root / "migration/issuer.pem",
                "--migration-leaf", self.root / "migration/leaf.pem"]
        for options in (leaf, ["--migration-prefix", "v1/active"], ["--enable-migration"],
                        [*leaf, "--migration-prefix", "v1/pending"]):
            output = self.root / "rejected.json"
            result = self.invoke("public-input", *self.public_args(), *options, "--output", output)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(output.exists())

        output = self.root / "migration.json"
        result = self.invoke(
            "public-input", *self.public_args(), *leaf, "--migration-prefix", "v1/active/sandbox", "--output", output,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        configured = json.loads(output.read_text())
        self.assertEqual(configured["migration"]["prefix"], "v1/active/sandbox")
        self.assertFalse(configured["migration"]["enabled"])
        result, calls = self.protected_run(
            output.read_text(), ["create"], address='aws_iam_role.gemini_active["migration"]',
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, ["init False False", "plan True False", "show True False"])

        for change in (
            lambda c: c["migration"].update(prefix="v1/active/other"),
            lambda c: c["migration"].pop("prefix"),
            lambda c: c["web"].update(prefix="v1/active"),
            lambda c: c["migration"].update(ca_pem=c["web"]["ca_pem"]),
            lambda c: c["migration"].update(allowed_names=["gemini-active-web-fixture"]),
            lambda c: c["web"].update(allowed_names=[f"gemini-active-web-{n}" for n in "abc"]),
            lambda c: c["web"].update(allowed_names=[f"gemini-active-web-generation-{n}" for n in "abc"]),
            lambda c: c.pop("recovery"),
        ):
            invalid = copy.deepcopy(configured)
            change(invalid)
            result, calls = self.protected_run(json.dumps(invalid), ["no-op"])
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(calls, [])

    def protected_run(
        self, raw, actions, catalog="", override=False, *, digest=None,
        address=FIXTURE_ADDRESS, before=None, after=SENTINEL, revision=FIXTURE_REVISION,
        failure_phase="", failure_message="", saved_profile="", resource_drift=(),
        mode=None, refresh=None, comparison=None, portable="",
    ):
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            root = Path(directory)
            fake = root / "tofu"
            calls = root / "calls"
            fake.write_text(
                f"#!{sys.executable}\n"
                "import json, os, pathlib, sys\n"
                "command = sys.argv[2]\n"
                "assert 'GEMINI_ACTIVE_STORAGE' not in os.environ\n"
                "assert 'GEMINI_CATALOG_BACKUP' not in os.environ\n"
                "assert 'GEMINI_PORTABLE_BACKUP' not in os.environ\n"
                "assert 'TF_LOG_CORE' not in os.environ\n"
                "config = os.environ.get('TF_VAR_gemini_active_storage', '')\n"
                "catalog = os.environ.get('TF_VAR_gemini_catalog_backup', '')\n"
                "with pathlib.Path(os.environ['CALLS']).open('a') as calls:\n"
                "    label = 'plan-refresh' if command == 'plan' and '-refresh-only' in sys.argv else command\n"
                "    print(label, bool(config), bool(catalog), file=calls)\n"
                "if command == os.environ['FAILURE_PHASE']:\n"
                f"    print({SENTINEL!r}, file=sys.stderr)\n"
                "    print(os.environ['FAILURE_MESSAGE'], file=sys.stderr)\n"
                "    sys.exit(1)\n"
                "if command == 'plan':\n"
                "    assert sys.argv.index('-var-file') < sys.argv.index('aws_profile=')\n"
                "if command == 'apply':\n"
                "    assert pathlib.Path(sys.argv[-1]).name == 'plan'\n"
                "if command == 'show':\n"
                "    variables = {\n"
                "        'aws_profile': {'value': os.environ['SAVED_PROFILE']},\n"
                "        'gemini_active_storage': {'value': json.loads(config or 'null')},\n"
                "        'gemini_catalog_backup': {'value': json.loads(catalog or 'null')},\n"
                "    }\n"
                "    if os.environ['OVERRIDE'] == '1':\n"
                "        variables['gemini_catalog_backup']['value'] = {}\n"
                "    portable = os.environ.get('TF_VAR_gemini_portable_backup', '')\n"
                "    variables['gemini_portable_backup'] = {'value': json.loads(portable or 'null')}\n"
                "    change = json.loads(os.environ['CHANGE'])\n"
                "    drift = json.loads(os.environ['RESOURCE_DRIFT'])\n"
                "    fixture = 'ORDINARY_FIXTURE' if pathlib.Path(sys.argv[-1]).name == 'ordinary' else 'REFRESH_FIXTURE'\n"
                "    saved = json.loads(os.environ[fixture]) or {'resource_changes': [change], 'resource_drift': drift}\n"
                "    if 'prior_state' in saved and fixture == 'ORDINARY_FIXTURE':\n"
                "        saved['planned_values']['root_module'] = saved['prior_state']['values']['root_module']\n"
                "    saved['variables'] = variables\n"
                "    print(json.dumps(saved))\n"
            )
            fake.chmod(0o700)
            env = {
                **os.environ,
                "PATH": f"{root}:{os.environ['PATH']}",
                "RUNNER_TEMP": directory,
                "CALLS": str(calls),
                "CHANGE": json.dumps({
                    "address": address,
                    "change": {"actions": actions, "before": before, "after": after, "after_unknown": {}},
                }),
                "RESOURCE_DRIFT": json.dumps(resource_drift),
                "REFRESH_FIXTURE": json.dumps(refresh),
                "ORDINARY_FIXTURE": json.dumps(comparison if comparison is not None else refresh),
                "FAILURE_PHASE": failure_phase,
                "FAILURE_MESSAGE": failure_message,
                "SAVED_PROFILE": saved_profile,
                "OVERRIDE": str(int(override)),
                "TF_LOG_CORE": "TRACE",
                "GEMINI_ACTIVE_STORAGE": raw,
                "GEMINI_CATALOG_BACKUP": catalog,
                "GEMINI_PORTABLE_BACKUP": portable,
            }
            args = ["protected-rollout", "--directory", root, "--var-file", "test.tfvars", "--revision", revision]
            args.extend(["--mode", mode or ("plan" if digest is None else "apply")])
            if digest is not None:
                args.extend(["--reviewed-digest", digest])
            result = self.invoke(*args, env=env)
            self.assertNotIn(SENTINEL, result.stdout + result.stderr)
            self.assertNotIn("BEGIN CERTIFICATE", result.stdout + result.stderr)
            self.assertEqual(list(root.glob("tmp*")), [])
            return result, calls.read_text().splitlines() if calls.exists() else []

    def test_protected_plan_passes_input_only_to_tofu(self):
        result, calls = self.protected_run(self.input, ["create"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, ["init False False", "plan True False", "show True False"])

    def test_missing_secret_and_replacement_never_apply(self):
        for actions in (["delete"], ["create", "delete"], ["delete", "create"]):
            result, calls = self.protected_run("", actions)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(calls, ["init False False", "plan False False", "show False False"])

    def test_invalid_input_never_invokes_tofu(self):
        result, calls = self.protected_run(SENTINEL, ["no-op"])
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, [])

    def test_protected_plan_failure_does_not_expose_diagnostics(self):
        for phase, message, category, calls_expected in (
            ("init", "Failed to install provider", "provider initialization failed", ["init False False"]),
            ("plan", "AccessDenied: example private ARN", "AWS authorization denied",
             ["init False False", "plan True False"]),
            ("plan", "Error: failed to get shared config profile", "AWS credentials or profile unavailable",
             ["init False False", "plan True False"]),
            ("plan", "Error: Invalid value for input variable", "variable or resource validation failed",
             ["init False False", "plan True False"]),
            ("show", "private failure detail", "unclassified error",
             ["init False False", "plan True False", "show True False"]),
        ):
            with self.subTest(phase=phase, category=category):
                result, calls = self.protected_run(
                    self.input, ["no-op"], failure_phase=phase, failure_message=message,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stderr.strip(), f"OpenTofu {phase}: {category}")
                self.assertEqual(calls, calls_expected)
                self.assertNotIn(message, result.stdout + result.stderr)

    def test_explicit_profile_in_saved_plan_is_rejected(self):
        result, calls = self.protected_run(self.input, ["create"], saved_profile=SENTINEL)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("an explicit AWS profile would override the CI identity", result.stderr)
        self.assertEqual(calls, ["init False False", "plan True False", "show True False"])

    def test_joint_protected_plan(self):
        result, calls = self.protected_run(self.input, ["create"], catalog=self.catalog_input)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, ["init False False", "plan True True", "show True True"])

    def test_missing_catalog_secret_never_applies_deletions(self):
        result, calls = self.protected_run(self.input, ["delete"])
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, ["init False False", "plan True False", "show True False"])

    def test_reject_catalog_without_active_and_issuers_shared_between_roles(self):
        result, calls = self.protected_run("", ["no-op"], catalog=self.catalog_input)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, [])

        catalog = json.loads(self.catalog_input)
        catalog["writer"]["ca_pem"] = json.loads(self.input)["web"]["ca_pem"]
        result, calls = self.protected_run(self.input, ["no-op"], catalog=json.dumps(catalog))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, [])

    def test_portable_identities_are_staged_and_protected_like_the_catalog_ones(self):
        roles = ("writer", "verifier", "restore")
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            root = Path(directory)
            options = []
            for role in roles:
                for component in ("issuer", "leaf"):
                    pin = root / f"{role}-{component}.pin"
                    pin.write_text(f"disposable-portable-{role}-{component}\n")
                    pin.chmod(0o600)
                result = self.invoke(
                    "issue", "--group", "portable", "--role", role, "--suffix", "fixture", "--directory", root / role,
                    "--issuer-pass-file", root / f"{role}-issuer.pin", "--leaf-pass-file", root / f"{role}-leaf.pin",
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                options.extend([f"--{role}-issuer", root / role / "issuer.pem", f"--{role}-leaf", root / role / "leaf.pem"])
            output = root / "portable.json"
            result = self.invoke("portable-public-input", *options, "--output", output)
            self.assertEqual(result.returncode, 0, result.stderr)
            portable = output.read_text()
        self.assertEqual(
            {role: config["allowed_names"] for role, config in json.loads(portable).items()},
            {role: [f"gemini-portable-{role}-fixture"] for role in roles},
        )
        address = 'aws_iam_role.gemini_portable_backup["writer"]'
        result, calls = self.protected_run(self.input, ["create"], portable=portable, address=address)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(address, result.stdout)
        result, calls = self.protected_run(self.input, ["delete"], portable=portable, address=address)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("apply True False", calls)
        result, calls = self.protected_run("", ["no-op"], portable=portable)
        self.assertIn("portable requires active storage", result.stderr)
        self.assertEqual(calls, [])

    def test_checked_in_override_would_never_apply(self):
        result, calls = self.protected_run(self.input, ["create"], override=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("differs from protected configuration", result.stderr)
        self.assertEqual(calls, ["init False False", "plan True False", "show True False"])

    def test_exact_reviewed_digest_is_required_to_apply(self):
        report, _ = self.protected_run(self.input, ["create"], catalog=self.catalog_input)
        digest = re.search(r"Review digest: `([a-f0-9]{64})`", report.stdout).group(1)
        self.assertIn(f"`create` `{FIXTURE_ADDRESS}`", report.stdout)
        result, calls = self.protected_run(self.input, ["create"], catalog=self.catalog_input, digest=digest)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, ["init False False", "plan True True", "show True True", "apply True True"])

        for overrides in (
            {"after": "different"},
            {"before": "different"},
            {"address": 'aws_iam_role.gemini_catalog_backup["writer"]'},
            {"revision": "b" * 40},
            {"actions": ["update"]},
            {"catalog": self.catalog_input.replace('"enabled": true', '"enabled": false')},
        ):
            with self.subTest(overrides=list(overrides)):
                arguments = {"actions": ["create"], "catalog": self.catalog_input, **overrides}
                result, calls = self.protected_run(self.input, digest=digest, **arguments)
                self.assertIn("digest changed", result.stderr)
                self.assertNotIn("Review digest", result.stdout)
                self.assertEqual(calls, ["init False False", "plan True True", "show True True"])

        result, calls = self.protected_run(self.input, ["create"], digest="")
        self.assertIn("requires a reviewed", result.stderr)
        self.assertEqual(calls, [])

    def test_unrelated_changes_do_not_emit_plan_items_or_apply(self):
        result, calls = self.protected_run(self.input, ["update"], address="aws_iam_role.unrelated")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("outside the reviewed storage rollout", result.stderr)
        self.assertEqual(calls, ["init False False", "plan True False", "show True False"])
        self.assertNotIn("unrelated", result.stdout)

    def test_initial_versioned_bucket_is_reported(self):
        address = "aws_s3_bucket.gemini_active[0]"
        result, calls = self.protected_run(self.input, ["create"], address=address)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"`create` `{address}`", result.stdout)
        self.assertEqual(calls, ["init False False", "plan True False", "show True False"])

    def test_protected_drift_and_unrelated_action_are_reported_separately(self):
        profile = 'aws_rolesanywhere_profile.gemini_catalog_backup["writer"]'
        drift = [{
            "address": profile,
            "change": {
                "actions": ["update"],
                "before": {"enabled": False, "tags": {}, "id": "constant", "private_field_name": "old"},
                "after": {
                    "enabled": True,
                    "tags": {"private_tag_name": "private_value"},
                    "id": "constant",
                    "private_field_name": SENTINEL,
                },
            },
        }]
        result, calls = self.protected_run(
            self.input, ["create"], address="aws_iam_role.unrelated_private_name", resource_drift=drift,
            digest="a" * 64,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, ["init False False", "plan True False", "show True False"])
        self.assertIn(f"Protected resource drift · `update` `{profile}` · `enabled`, `tags`", result.stdout)
        self.assertIn("Unrelated resource action · `create`", result.stdout)
        for forbidden in ("private_", "constant", "Review digest"):
            self.assertNotIn(forbidden, result.stdout + result.stderr)

    def test_unrelated_drift_redacts_resource_and_actions_outside_enum(self):
        drift = [{
            "address": "aws_iam_role.unrelated_private_name",
            "change": {"actions": [SENTINEL], "before": {}, "after": {"private_field_name": SENTINEL}},
        }]
        result, calls = self.protected_run(self.input, ["no-op"], resource_drift=drift)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, ["init False False", "plan True False", "show True False"])
        self.assertIn("Unrelated resource drift · `unsupported`", result.stdout)
        self.assertNotIn("private_", result.stdout + result.stderr)
        self.assertNotIn("Review digest", result.stdout)

    @staticmethod
    def initial_refresh_plan():
        resources = {}
        drift = []

        def add(address, after, before=None):
            resources[address] = after
            if before is not None:
                drift.append({
                    "address": address,
                    "change": {"actions": ["update"], "before": after | before, "after": after},
                })

        groups = {"gemini_active": ("web", "recovery"), "gemini_catalog_backup": ("writer", "monitor", "restore")}
        for group, roles in groups.items():
            for role in roles:
                index = f'{group}["{role}"]'
                arn = f"arn:aws:iam::123456789012:policy/fixture-{role}"
                add(f"aws_iam_policy.{index}", {"arn": arn, "attachment_count": 1, "tags": {}},
                    {"attachment_count": 0, "tags": None})
                add(f"aws_iam_role.{index}", {
                    "name": f"fixture-{role}", "managed_policy_arns": [arn], "permissions_boundary": arn, "tags": {},
                }, {"managed_policy_arns": [], "tags": None})
                add(f"aws_iam_role_policy_attachment.{index}", {"policy_arn": arn, "role": f"fixture-{role}"})
                add(f"aws_rolesanywhere_profile.{index}", {"managed_policy_arns": [], "tags": {}},
                    {"managed_policy_arns": None, "tags": None})
                add(f"aws_rolesanywhere_trust_anchor.{index}", {"tags": {}}, {"tags": None})

        bucket = "fixture-bucket"
        index = "gemini_active[0]"
        policy = json.dumps({"Version": "2012-10-17", "Statement": [{"Sid": "fixture-policy", "Effect": "Deny"}]})
        add(f"aws_s3_bucket.{index}", {
            "id": bucket,
            "policy": policy,
            "versioning": [{"enabled": True, "mfa_delete": False}],
            "tags": {},
            "lifecycle_rule": [{
                "id": "abort-incomplete-uploads", "enabled": True, "abort_incomplete_multipart_upload_days": 7,
                "expiration": [], "noncurrent_version_expiration": [], "tags": {}, "prefix": "",
            }],
        }, {"policy": None, "versioning": [{"enabled": False, "mfa_delete": False}], "tags": None, "lifecycle_rule": []})
        add(f"aws_s3_bucket_policy.{index}", {"bucket": bucket, "policy": policy})
        add(f"aws_s3_bucket_versioning.{index}", {"bucket": bucket, "versioning_configuration": [{"status": "Enabled"}]})
        add(f"aws_s3_bucket_ownership_controls.{index}", {"bucket": bucket, "rule": [{"object_ownership": "BucketOwnerEnforced"}]})
        add(f"aws_s3_bucket_server_side_encryption_configuration.{index}", {
            "bucket": bucket, "rule": [{"apply_server_side_encryption_by_default": [{"sse_algorithm": "AES256"}]}],
        })
        add(f"aws_s3_bucket_public_access_block.{index}", {
            "bucket": bucket, "block_public_acls": True, "block_public_policy": True,
            "ignore_public_acls": True, "restrict_public_buckets": True,
        })
        add(f"aws_s3_bucket_lifecycle_configuration.{index}", {
            "bucket": bucket,
            "rule": [{
                "id": "abort-incomplete-uploads", "status": "Enabled",
                "filter": [{"prefix": "", "tag": [], "and": [], "object_size_greater_than": None}],
                "abort_incomplete_multipart_upload": [{"days_after_initiation": 7}],
            }],
        })
        return {
            "resource_drift": drift,
            "planned_values": {"root_module": {}},
            "prior_state": {"values": {"root_module": {
                "resources": [{"address": address, "values": value} for address, value in resources.items()],
            }}},
        }

    def test_refresh_requires_reviewed_digest_and_never_applies_ordinary_plan(self):
        saved = self.initial_refresh_plan()
        args = {"catalog": self.catalog_input, "refresh": saved}
        plan, calls = self.protected_run(self.input, [], mode="refresh-plan", **args)
        self.assertEqual(plan.returncode, 0, plan.stderr)
        plan_calls = ["init False False", "plan-refresh True True", "show True True", "plan True True", "show True True"]
        self.assertEqual(calls, plan_calls)
        self.assertEqual(plan.stdout.count("`update state`"), 21)
        self.assertNotIn("arn:", plan.stdout)
        self.assertNotIn("fixture-bucket", plan.stdout)
        digest = re.search(r"Refresh review digest: `([a-f0-9]{64})`", plan.stdout).group(1)
        apply, calls = self.protected_run(self.input, [], mode="refresh-apply", digest=digest, **args)
        self.assertEqual(apply.returncode, 0, apply.stderr)
        self.assertEqual(calls, [*plan_calls, "apply True True"])

        normal, calls = self.protected_run(self.input, [], mode="apply", digest=digest, **args)
        self.assertNotEqual(normal.returncode, 0)
        self.assertEqual(calls, ["init False False", "plan True True", "show True True"])
        saved["resource_drift"][0]["change"]["before"]["attachment_count"] = None
        changed, calls = self.protected_run(self.input, [], mode="refresh-apply", digest=digest, **args)
        self.assertNotEqual(changed.returncode, 0)
        self.assertIn("digest changed", changed.stderr)
        self.assertNotIn("digest:", changed.stdout)
        self.assertEqual(calls, plan_calls)

    def test_refresh_accepts_a_bucket_copy_older_than_the_managed_policy(self):
        # The managed policy itself is still compared with the live one.
        saved = self.initial_refresh_plan()
        bucket, = (item["change"] for item in saved["resource_drift"]
                   if item["address"] == "aws_s3_bucket.gemini_active[0]")
        bucket["before"]["policy"] = json.dumps({"Version": "2012-10-17", "Statement": []})
        plan, _ = self.protected_run(self.input, [], mode="refresh-plan", catalog=self.catalog_input, refresh=saved)
        self.assertEqual(plan.returncode, 0, plan.stderr)

    def test_refresh_rejects_other_drift_mismatched_controls_and_changes(self):
        for problem, expected in [
            ("unrelated", "unexpected resource drift"),
            ("delete", "unexpected resource drift"),
            ("tags", "tags changed"),
            ("attachments", "managed policy or role attachment"),
            ("profile", "has managed policies"),
            ("bucket policy", "bucket policy differs"),
            ("bucket versioning", "bucket versioning differs"),
            ("bucket access", "bucket controls do not match"),
            ("bucket lifecycle", "bucket lifecycle differs"),
            ("output", "output change is pending"),
            ("resource", "resource change, import or move is pending"),
            ("disagree", "refresh-only and ordinary plans disagree"),
        ]:
            with self.subTest(problem=problem):
                saved = self.initial_refresh_plan()
                comparison = None
                resources = {item["address"]: item["values"] for item in saved["prior_state"]["values"]["root_module"]["resources"]}
                if problem == "unrelated":
                    saved["resource_drift"][0]["address"] = "aws_iam_policy.unrelated"
                elif problem == "delete":
                    saved["resource_drift"][0]["change"]["actions"] = ["delete"]
                elif problem == "tags":
                    saved["resource_drift"][0]["change"]["after"]["tags"] = {"private_key": SENTINEL}
                elif problem == "attachments":
                    resources['aws_iam_role_policy_attachment.gemini_active["web"]']["policy_arn"] = SENTINEL
                elif problem == "profile":
                    resources['aws_rolesanywhere_profile.gemini_active["web"]']["managed_policy_arns"] = [SENTINEL]
                elif problem == "bucket policy":
                    resources["aws_s3_bucket_policy.gemini_active[0]"]["policy"] = "{}"
                elif problem == "bucket versioning":
                    resources["aws_s3_bucket_versioning.gemini_active[0]"]["versioning_configuration"][0]["status"] = "Suspended"
                elif problem == "bucket access":
                    resources["aws_s3_bucket_public_access_block.gemini_active[0]"]["restrict_public_buckets"] = False
                elif problem == "bucket lifecycle":
                    resources["aws_s3_bucket_lifecycle_configuration.gemini_active[0]"]["rule"][0]["filter"][0]["prefix"] = SENTINEL
                elif problem == "output":
                    comparison = copy.deepcopy(saved)
                    comparison["output_changes"] = {"private_output": {"actions": ["update"]}}
                elif problem == "resource":
                    comparison = copy.deepcopy(saved)
                    comparison["resource_changes"] = [{"change": {"actions": ["create"]}}]
                elif problem == "disagree":
                    comparison = copy.deepcopy(saved)
                    comparison["resource_drift"].pop()
                result, calls = self.protected_run(
                    self.input, [], mode="refresh-apply", digest="a" * 64, catalog=self.catalog_input,
                    refresh=saved, comparison=comparison,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, result.stderr)
                self.assertNotIn("digest:", result.stdout)
                self.assertNotIn("apply True True", calls)

    @staticmethod
    def stable_refresh_outputs(saved):
        prior_outputs = {
            "masked_fixture": {"sensitive": True, "value": {"nested_null": None}, "type": ["object", {"nested_null": "dynamic"}]},
        }
        saved["prior_state"]["values"]["outputs"] = copy.deepcopy(prior_outputs)
        saved["planned_values"]["outputs"] = copy.deepcopy(prior_outputs)
        saved["planned_values"]["outputs"].update({
            "absent_fixture": {"sensitive": False, "value": None, "type": "dynamic"},
            "masked_absent_fixture": {"sensitive": True, "value": None, "type": "dynamic"},
        })
        saved["output_changes"] = {
            name: {"actions": ["no-op"], "before": output["value"], "after": output["value"], "after_unknown": False}
            for name, output in saved["planned_values"]["outputs"].items()
        }

    def test_refresh_accepts_explicit_null_noops_absent_from_prior_state(self):
        saved = self.initial_refresh_plan()
        self.stable_refresh_outputs(saved)
        result, _ = self.protected_run(self.input, [], mode="refresh-plan", catalog=self.catalog_input, refresh=saved)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Refresh review digest", result.stdout)
        self.assertNotIn("masked_", result.stdout)

    def test_refresh_preserves_non_null_outputs_and_null_noop_evidence(self):
        for mutation in ("non-null", "missing planned", "missing no-op", "missing explicit null",
                         "unknown no-op", "changed sensitivity", "changed type", "changed prior"):
            with self.subTest(mutation=mutation):
                saved = self.initial_refresh_plan()
                self.stable_refresh_outputs(saved)
                comparison = copy.deepcopy(saved)
                for plan in (saved, comparison):
                    outputs = plan["planned_values"]["outputs"]
                    changes = plan["output_changes"]
                    if mutation == "non-null":
                        outputs["absent_fixture"]["value"] = SENTINEL
                    elif mutation == "missing planned":
                        outputs.pop("masked_fixture")
                    elif mutation == "missing no-op":
                        changes.pop("absent_fixture")
                    elif mutation == "missing explicit null":
                        changes["absent_fixture"].pop("after")
                    elif mutation == "unknown no-op":
                        changes["absent_fixture"]["after_unknown"] = True
                if mutation == "changed sensitivity":
                    comparison["planned_values"]["outputs"]["masked_absent_fixture"]["sensitive"] = False
                elif mutation == "changed type":
                    comparison["planned_values"]["outputs"]["masked_fixture"]["type"] = "string"
                elif mutation == "changed prior":
                    comparison["prior_state"]["values"]["outputs"]["masked_fixture"]["value"] = SENTINEL
                result, calls = self.protected_run(
                    self.input, [], mode="refresh-apply", digest="a" * 64, catalog=self.catalog_input,
                    refresh=saved, comparison=comparison,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("output", result.stderr)
                self.assertNotIn("masked_", result.stdout + result.stderr)
                self.assertNotIn("digest:", result.stdout)
                self.assertNotIn("apply True True", calls)
