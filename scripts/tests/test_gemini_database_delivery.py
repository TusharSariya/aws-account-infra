import base64
import contextlib
import importlib.util
import io
import json
import re
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/gemini-database-delivery.py"
WORKFLOW = ROOT / ".github/workflows/gemini-release-secrets.yml"
SPEC = importlib.util.spec_from_file_location("database_delivery", SCRIPT)
delivery = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(delivery)

# bootstrap.py imports psycopg at module level. Nothing here opens a connection.
if importlib.util.find_spec("psycopg") is None:
    stub = types.ModuleType("psycopg")
    stub.sql = types.ModuleType("psycopg.sql")
    sys.modules.update({"psycopg": stub, "psycopg.sql": stub.sql})

SENTINEL = "Sentinel0123456789abcdefghijklmnopqrstuv"
OTHER = "Another0123456789abcdefghijklmnopqrstuvw"
INPUTS = {
    "runtime-database": {"SUPABASE_GEMINI_PROD_RUNTIME_PASSWORD": SENTINEL},
    "backlog-observer": {"SUPABASE_GEMINI_PROD_BACKLOG_PASSWORD": SENTINEL},
    "backup-database": {"SUPABASE_GEMINI_PROD_RECOVERY_PASSWORD": SENTINEL},
    "backup-custody": {"GEMINI_PORTABLE_LEDGER_KEY": "ab" * 32,
                       "GEMINI_PORTABLE_VERIFY_IDENTITY": "# created\nAGE-SECRET-KEY-1" + "Q" * 58 + "\n"},
    "generation-api": {"GEMINI_GENERATION_API_TOKEN": SENTINEL},
    "background": {"GEMINI_BACKGROUND_COMPRESSION_TOKEN": SENTINEL, "GEMINI_BACKGROUND_SYNC_TOKEN": OTHER},
    "portable-transfer": {"GEMINI_PORTABLE_TRANSFER_TOKEN": SENTINEL},
    "portable-mega": {"GEMINI_PORTABLE_MEGA_SESSION": SENTINEL},
    "image-pull": {"GHCR_READ_USER": "fixture-reader", "GHCR_READ_TOKEN": SENTINEL},
    "owner-access": {"GEMINI_ACCESS_LOGIN": "owner@example.invalid"},
}


class Login:
    def __init__(self, role=None, fail=False):
        self.role, self.fail, self.seen = role, fail, []

    def __call__(self, project, login, phrase):
        self.seen.append((project.ref, login))
        if self.fail:
            raise RuntimeError(phrase)
        observed = self.role or login

        class Connection:
            def execute(self, query):
                return types.SimpleNamespace(fetchone=lambda: (observed,))

        return contextlib.nullcontext(Connection())


class Cluster:
    def __init__(self):
        self.live, self.calls, self.revision = {}, [], 0

    def observe(self, namespace, name):
        state = self.live.get((namespace, name))
        return state and {key: state[key] for key in ("uid", "resourceVersion", "keys")}

    def apply(self, manifest, dry_run):
        meta = manifest["metadata"]
        self.calls.append((meta["namespace"], meta["name"], dry_run))
        if dry_run:
            return
        self.revision += 1
        self.live[meta["namespace"], meta["name"]] = {
            "uid": "uid-" + meta["name"], "resourceVersion": str(self.revision),
            "keys": sorted(manifest["data"]), "manifest": manifest,
        }


def environment(target, **extra):
    return {**INPUTS[target], "STUDIO_REVIEW_KEY": "k" * 64, "GITHUB_SHA": "a" * 40, **extra}


def run(operation, target, cluster, reviewed=None, login=None, **extra):
    return delivery.deliver(operation, target, environment(target, **extra), cluster, reviewed,
                            login or Login())


class DatabaseDeliveryTests(unittest.TestCase):
    def test_covers_every_portable_secret_the_credential_path_does_not(self):
        delivered = {(namespace, name): set(target.keys)
                     for target in delivery.TARGETS.values() for namespace, name in target.objects}
        services, platform = "homelab-services", "homelab-platform"
        expected = {
            (services, "gemini-ghcr"): {".dockerconfigjson"},
            (services, "gemini-access"): {"login"},
            (services, "gemini-studio-database"): {"url", "ca.crt"},
            (services, "gemini-generation-database"): {"url", "ca.crt"},
            (services, "gemini-sync-owner-database"): {"url", "ca.crt"},
            (services, "gemini-generation-api"): {"token"},
            (services, "gemini-background"): {"compression", "sync"},
            (services, "gemini-portable-transfer"): {"token"},
            (services, "gemini-portable-mega"): {"session"},
            (platform, "gemini-backlog-observer"): {"url", "ca.crt"},
            (services, "gemini-portable-backup-database"): {"url", "ca.crt"},
            (services, "gemini-portable-backup-custody"): {"ledger.key", "verify.agekey"},
        }
        self.assertEqual(delivered, expected)

    def test_chart_references_resolve_to_delivered_keys(self):
        chart = (ROOT / "charts/homelab-gemini-studio/templates/portable-backup.yaml").read_text()
        for name in re.findall(r"secretName: (gemini-portable-backup-[a-z]+)", chart):
            if name.endswith(("writer", "verifier")):
                continue
            self.assertIn(("homelab-services", name),
                          [item for target in delivery.TARGETS.values() for item in target.objects])

    def test_database_urls_use_the_scoped_login_and_pinned_pooler(self):
        cluster, login = Cluster(), Login()
        report = run("plan", "backlog-observer", cluster, login=login)
        self.assertEqual(login.seen, [("mbodjqdemlvzhbjzzjhv", "gemini_prod_backlog")])
        run("apply", "backlog-observer", cluster, report["plan_digest"])
        data = cluster.live["homelab-platform", "gemini-backlog-observer"]["manifest"]["data"]
        url = base64.b64decode(data["url"]).decode()
        self.assertEqual(url, "postgresql://gemini_prod_backlog.mbodjqdemlvzhbjzzjhv:" + SENTINEL
                         + "@aws-2-us-east-1.pooler.supabase.com:5432/postgres")
        self.assertEqual(base64.b64decode(data["ca.crt"]),
                         (ROOT / "platform/databases/prod-ca-2021.crt").read_bytes())

    def test_plan_then_reviewed_apply_then_rotation_for_every_target(self):
        for target in delivery.TARGETS:
            with self.subTest(target=target):
                cluster = Cluster()
                plan = run("plan", target, cluster)
                self.assertTrue(all(dry for *_, dry in cluster.calls))
                self.assertEqual({item["action"] for item in plan["objects"]}, {"create"})
                with self.assertRaisesRegex(delivery.Refused, "reviewed digest"):
                    run("apply", target, cluster, "0" * 64)
                self.assertFalse(cluster.live)
                applied = run("apply", target, cluster, plan["plan_digest"])
                self.assertTrue(applied["verified"])
                for output in (plan, applied):
                    text = json.dumps(output)
                    for value in INPUTS[target].values():
                        self.assertNotIn(value.strip(), text)
                        self.assertNotIn(base64.b64encode(value.encode()).decode(), text)
                # The same digest cannot be replayed once the live object changed.
                with self.assertRaises(delivery.Refused):
                    run("apply", target, cluster, plan["plan_digest"])
                again = run("plan", target, cluster)
                if delivery.TARGETS[target].create_only:
                    self.assertEqual(again["objects"][0]["action"], "keep")
                else:
                    self.assertEqual({item["action"] for item in again["objects"]}, {"update"})
                    run("apply", target, cluster, again["plan_digest"])

    def test_digest_binds_values_without_being_a_plain_hash(self):
        first = run("plan", "generation-api", Cluster())["plan_digest"]
        changed = delivery.deliver("plan", "generation-api", environment(
            "generation-api", GEMINI_GENERATION_API_TOKEN=OTHER), Cluster(), None, Login())["plan_digest"]
        rekeyed = run("plan", "generation-api", Cluster(), STUDIO_REVIEW_KEY="z" * 64)["plan_digest"]
        self.assertEqual(len({first, changed, rekeyed}), 3)
        with self.assertRaisesRegex(delivery.Refused, "review key"):
            run("plan", "generation-api", Cluster(), STUDIO_REVIEW_KEY="")

    def test_a_rejected_login_never_reaches_the_cluster(self):
        for login in (Login(fail=True), Login(role="postgres")):
            cluster = Cluster()
            with self.assertRaises(delivery.Refused) as refused:
                run("plan", "runtime-database", cluster, login=login)
            self.assertNotIn(SENTINEL, str(refused.exception))
            self.assertFalse(cluster.calls)

    def test_refuses_missing_or_malformed_inputs_without_quoting_them(self):
        cases = [
            ("background", {"GEMINI_BACKGROUND_SYNC_TOKEN": SENTINEL}),
            ("generation-api", {"GEMINI_GENERATION_API_TOKEN": "short"}),
            ("generation-api", {"GEMINI_GENERATION_API_TOKEN": ""}),
            ("backup-custody", {"GEMINI_PORTABLE_VERIFY_IDENTITY": "age1notasecretkey"}),
            ("owner-access", {"GEMINI_ACCESS_LOGIN": "two words@example.invalid"}),
        ]
        for target, change in cases:
            with self.subTest(target=target, change=list(change)), self.assertRaises(delivery.Refused) as refused:
                delivery.deliver("plan", target, environment(target, **change), Cluster(), None, Login())
            for value in change.values():
                if value:
                    self.assertNotIn(value, str(refused.exception))

    def test_kubectl_receives_values_on_stdin_and_prints_only_key_names(self):
        manifest = {"metadata": {"namespace": "homelab-services", "name": "fixture"}, "data": {"token": SENTINEL}}
        cluster = delivery.Cluster("/private/kubeconfig", "kubectl")
        with patch.object(delivery.subprocess, "run") as process:
            cluster.apply(manifest, dry_run=True)
            args = process.call_args.args[0]
            self.assertNotIn(SENTINEL, " ".join(args))
            self.assertIn("--server-side", args)
            self.assertNotIn("--force-conflicts", args)
            self.assertIn("--dry-run=server", args)
            self.assertEqual(process.call_args.kwargs["stdout"], delivery.subprocess.DEVNULL)
            self.assertEqual(process.call_args.kwargs["stderr"], delivery.subprocess.DEVNULL)
            process.return_value = types.SimpleNamespace(stdout=b"uid-1 7 ca.crt url")
            self.assertEqual(cluster.observe("homelab-services", "fixture"),
                             {"uid": "uid-1", "resourceVersion": "7", "keys": ["ca.crt", "url"]})
            template = process.call_args.args[0][-1]
            self.assertNotIn("$value}}", template.split("range $key, $value := .data}}")[1])
        with self.assertRaises(delivery.Refused):
            delivery.Cluster("relative", "kubectl")

    def test_command_line_output_is_free_of_input_values(self):
        output = io.StringIO()
        argv = ["delivery", "plan", "generation-api", "--kubeconfig", "/k", "--kubectl", "kubectl"]
        with patch.object(sys, "argv", argv), patch.dict(delivery.os.environ, environment("generation-api"), clear=True), \
                patch.object(delivery.subprocess, "run", side_effect=OSError(SENTINEL)), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            self.assertEqual(delivery.main(), 1)
        self.assertNotIn(SENTINEL, output.getvalue())

    def test_workflow_passes_only_the_selected_inputs(self):
        source = WORKFLOW.read_text()
        self.assertNotIn("toJSON(secrets)", source)
        self.assertIn("if: github.ref == 'refs/heads/main'", source)
        self.assertIn("environment: prod", source)
        choices = re.findall(r"^          - ([a-z-]+)$", source, re.MULTILINE)
        self.assertEqual(set(choices), set(delivery.TARGETS))
        mapped = re.findall(r"^          ([A-Z_]+): \$\{\{ inputs\.target == '([a-z-]+)' && secrets\.([A-Z_]+) \|\| '' \}\}$",
                            source, re.MULTILINE)
        self.assertEqual({(variable, target) for variable, target, _ in mapped},
                         {(variable, name) for name, target in delivery.TARGETS.items()
                          for variable in target.inputs.values()})
        self.assertTrue(all(variable == secret for variable, _, secret in mapped))
        unconditional = re.findall(r"\$\{\{ secrets\.([A-Z_0-9]+) \}\}", source)
        self.assertEqual(set(unconditional), {"TALOS_SECRETS_B64"})


if __name__ == "__main__":
    unittest.main()
