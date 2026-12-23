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

    def protected_run(
        self, raw, actions, catalog="", override=False, *, digest=None,
        address=FIXTURE_ADDRESS, before=None, after=SENTINEL, revision=FIXTURE_REVISION,
        failure_phase="", failure_message="", saved_profile="", resource_drift=(),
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
                "assert 'TF_LOG_CORE' not in os.environ\n"
                "config = os.environ.get('TF_VAR_gemini_active_storage', '')\n"
                "catalog = os.environ.get('TF_VAR_gemini_catalog_backup', '')\n"
                "with pathlib.Path(os.environ['CALLS']).open('a') as calls:\n"
                "    print(command, bool(config), bool(catalog), file=calls)\n"
                "if command == os.environ['FAILURE_PHASE']:\n"
                f"    print({SENTINEL!r}, file=sys.stderr)\n"
                "    print(os.environ['FAILURE_MESSAGE'], file=sys.stderr)\n"
                "    sys.exit(1)\n"
                "if command == 'plan':\n"
                "    assert sys.argv.index('-var-file') < sys.argv.index('aws_profile=')\n"
                "if command == 'show':\n"
                "    variables = {\n"
                "        'aws_profile': {'value': os.environ['SAVED_PROFILE']},\n"
                "        'gemini_active_storage': {'value': json.loads(config or 'null')},\n"
                "        'gemini_catalog_backup': {'value': json.loads(catalog or 'null')},\n"
                "    }\n"
                "    if os.environ['OVERRIDE'] == '1':\n"
                "        variables['gemini_catalog_backup']['value'] = {}\n"
                "    change = json.loads(os.environ['CHANGE'])\n"
                "    drift = json.loads(os.environ['RESOURCE_DRIFT'])\n"
                "    print(json.dumps({'variables': variables, 'resource_changes': [change], 'resource_drift': drift}))\n"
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
                "FAILURE_PHASE": failure_phase,
                "FAILURE_MESSAGE": failure_message,
                "SAVED_PROFILE": saved_profile,
                "OVERRIDE": str(int(override)),
                "TF_LOG_CORE": "TRACE",
                "GEMINI_ACTIVE_STORAGE": raw,
                "GEMINI_CATALOG_BACKUP": catalog,
            }
            args = ["protected-rollout", "--directory", root, "--var-file", "test.tfvars", "--revision", revision]
            args.extend(["--mode", "plan"] if digest is None else ["--mode", "apply", "--reviewed-digest", digest])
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
