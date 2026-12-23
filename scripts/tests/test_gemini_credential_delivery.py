import base64
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "gemini-credential-delivery.py"
SPEC = importlib.util.spec_from_file_location("credential_delivery", SCRIPT)
delivery = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(delivery)


class CredentialDeliveryTests(unittest.TestCase):
    def bundle(self, target, subject=None):
        selected = delivery.ROLES[target]
        if subject is None:
            subject = {"archive": "gemini-sync", "generation": "gemini-active-web-generation-a"}.get(
                target, selected.role.rsplit("/", 1)[-1].removeprefix("homelab-") + "-fixture")
        with tempfile.TemporaryDirectory() as directory:
            key, cert = Path(directory) / "key", Path(directory) / "cert"
            subprocess.run([
                "openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                "-nodes", "-days", "5", "-subj", f"/CN={subject}",
                "-keyout", str(key), "-out", str(cert),
            ], capture_output=True, check=True)
            endpoint = f"arn:aws:rolesanywhere:{delivery.REGION}:{delivery.ACCOUNT}:"
            return {
                "bucket": selected.bucket,
                "trust_anchor": endpoint + "trust-anchor/11111111-1111-1111-1111-111111111111",
                "profile": endpoint + "profile/22222222-2222-2222-2222-222222222222",
                "role": f"arn:aws:iam::{delivery.ACCOUNT}:role/{selected.role}",
                "certificate": cert.read_text(),
                "private_key": key.read_text(),
            }

    def test_each_target_has_exact_chart_secret_and_profile(self):
        expected = {
            "web": ("gemini-active-objects", "/objects", "default", "tls.crt", "tls.key"),
            "generation": ("gemini-generation-active-objects", "/objects", "default", "tls.crt", "tls.key"),
            "writer": ("gemini-backup-writer", "/backup-identity", "profile studio-backup", "tls.crt", "tls.key"),
            "monitor": ("gemini-recovery-monitor", "/recovery-identity", "profile studio-backup", "tls.crt", "tls.key"),
            "portable-writer": ("gemini-portable-backup-writer", "/writer", "profile studio-backup", "tls.crt", "tls.key"),
            "portable-verifier": ("gemini-portable-backup-verifier", "/verifier", "profile studio-backup",
                                  "tls.crt", "tls.key"),
            "archive": ("gemini-portable-archive", "/archive", "default", "cert.pem", "key.pem"),
        }
        self.assertEqual(set(delivery.ROLES), set(expected))
        for target, (name, mount, profile, certificate, key) in expected.items():
            with self.subTest(target=target):
                manifest = delivery.secret_manifest(target, self.bundle(target))
                self.assertEqual(manifest["metadata"], {"name": name, "namespace": "homelab-services"})
                self.assertEqual(set(manifest["data"]), {"bucket", "config", certificate, key})
                config = base64.b64decode(manifest["data"]["config"]).decode()
                self.assertIn(f"[{profile}]\n", config)
                self.assertIn(f"--certificate {mount}/{certificate} --private-key {mount}/{key}", config)
                self.assertIn("--session-duration 900", config)

    def test_rejects_wrong_common_name(self):
        for target, subject in (
            ("web", "gemini-active-web-generation-a"),
            ("generation", "gemini-active-web-current"),
            ("generation", "gemini-active-recovery-current"),
            ("web", "gemini-active-migration-current"),
            ("archive", "gemini-sync-next"),
        ):
            with self.subTest(target=target, subject=subject), self.assertRaisesRegex(ValueError, "subject"):
                delivery.secret_manifest(target, self.bundle(target, subject))

    def test_migration_and_restore_identities_are_not_delivered(self):
        self.assertFalse({"migration", "recovery", "restore"} & set(delivery.ROLES))

    def test_rejects_restore_cross_role_wrong_bucket_and_mismatched_key(self):
        writer = self.bundle("writer")
        monitor = self.bundle("monitor")
        for changes in (
            {"bucket": "historical-archive"},
            {"role": writer["role"].replace("-writer", "-restore")},
            {"certificate": monitor["certificate"], "private_key": monitor["private_key"]},
            {"private_key": self.bundle("writer")["private_key"]},
        ):
            with self.subTest(fields=list(changes)), self.assertRaises(ValueError):
                delivery.secret_manifest("writer", {**writer, **changes})

    def test_plan_and_apply_use_stdin_without_manifest_output_or_force(self):
        manifest = {"data": {"fixture": "do-not-log"}}
        with patch.object(delivery.subprocess, "run") as run:
            delivery.deliver(manifest, "plan", "/private/kubeconfig", "kubectl")
            run.assert_called_once()
            self.assertIn("--dry-run=server", run.call_args.args[0])
            self.assertEqual(json.loads(run.call_args.kwargs["input"]), manifest)
            self.assertEqual(run.call_args.kwargs["stderr"], subprocess.DEVNULL)
            self.assertEqual(run.call_args.kwargs["stdout"], subprocess.DEVNULL)
            run.reset_mock(side_effect=True)
            delivery.deliver(manifest, "apply", "/private/kubeconfig", "kubectl")
            self.assertEqual(run.call_count, 2)
            self.assertNotIn("--force-conflicts", run.call_args.args[0])
            self.assertNotIn("--dry-run=server", run.call_args.args[0])
            run.reset_mock()
            run.side_effect = subprocess.CalledProcessError(1, "kubectl")
            with self.assertRaises(subprocess.CalledProcessError):
                delivery.deliver(manifest, "apply", "/private/kubeconfig", "kubectl")
            run.assert_called_once()


if __name__ == "__main__":
    unittest.main()
