import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "gemini-active-storage.py"
SENTINEL = "never-echo-this-diagnostic"


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL is required")
class ActiveStorageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.scratch.cleanup)
        cls.root = Path(cls.scratch.name)
        for role in ("web", "recovery"):
            for component in ("issuer", "leaf"):
                pin = cls.root / f"{role}-{component}.pin"
                pin.write_text(f"disposable-{role}-{component}\n")
                pin.chmod(0o600)
            result = cls.invoke(
                "issue", "--role", role, "--suffix", "fixture", "--directory", cls.root / role,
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
        for role in data:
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

    def protected_run(self, raw, actions, fail=False):
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            root = Path(directory)
            fake = root / "tofu"
            calls = root / "calls"
            fake.write_text(
                f"#!{sys.executable}\n"
                "import json, os, pathlib, sys\n"
                "command = sys.argv[2]\n"
                "assert 'GEMINI_ACTIVE_STORAGE' not in os.environ\n"
                "assert 'TF_LOG_CORE' not in os.environ\n"
                "config = os.environ.get('TF_VAR_gemini_active_storage', '')\n"
                "with pathlib.Path(os.environ['CALLS']).open('a') as calls:\n"
                "    print(command, bool(config), file=calls)\n"
                "if command == 'show':\n"
                "    print(json.dumps({'resource_changes': [{'change': {'actions': json.loads(os.environ['ACTIONS'])}}]}))\n"
                "else:\n"
                f"    print({SENTINEL!r}, file=sys.stderr)\n"
                "    if os.environ['FAIL'] == '1':\n"
                "        sys.exit(1)\n"
            )
            fake.chmod(0o700)
            env = {
                **os.environ,
                "PATH": f"{root}:{os.environ['PATH']}",
                "RUNNER_TEMP": directory,
                "CALLS": str(calls),
                "ACTIONS": json.dumps(actions),
                "FAIL": str(int(fail)),
                "TF_LOG_CORE": "TRACE",
                "GEMINI_ACTIVE_STORAGE": raw,
            }
            result = self.invoke("protected-apply", "--directory", root, "--var-file", "test.tfvars", env=env)
            self.assertNotIn(SENTINEL, result.stdout + result.stderr)
            self.assertNotIn("BEGIN CERTIFICATE", result.stdout + result.stderr)
            self.assertEqual(list(root.glob("tmp*")), [])
            return result, calls.read_text().splitlines() if calls.exists() else []

    def test_protected_plan_passes_input_only_to_tofu(self):
        result, calls = self.protected_run(self.input, ["create"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, ["plan True", "show True", "apply True"])

    def test_missing_secret_and_replacement_never_apply(self):
        for actions in (["delete"], ["create", "delete"], ["delete", "create"]):
            result, calls = self.protected_run("", actions)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(calls, ["plan False", "show False"])

    def test_invalid_input_never_invokes_tofu(self):
        result, calls = self.protected_run(SENTINEL, ["no-op"])
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, [])

    def test_protected_plan_failure_does_not_expose_diagnostics(self):
        result, calls = self.protected_run(self.input, ["no-op"], fail=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, ["plan True"])
