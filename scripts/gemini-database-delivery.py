"""Create or rotate the Secrets of the portable Studio release from protected inputs.

Input values travel from the environment to kubectl's stdin. They are never
printed, written to disk or passed as arguments. Output holds Kubernetes names,
key names and a keyed review digest.
"""

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable, NamedTuple

ROOT = Path(__file__).resolve().parents[1]
STUDIO = "homelab-services"
PLATFORM = "homelab-platform"
MANAGER = "studio-secret-delivery"
ENVIRONMENT = "prod"
REVIEW_KEY = "STUDIO_REVIEW_KEY"
URL_SAFE = r"[A-Za-z0-9_-]{32,256}"


class Refused(RuntimeError):
    """A precondition failed. Messages never include input values."""


class Target(NamedTuple):
    # (namespace, name) pairs that receive the same entries.
    objects: tuple[tuple[str, str], ...]
    # Entry name to the protected environment input it needs.
    inputs: dict[str, str]
    build: Callable
    keys: tuple[str, ...]
    role: str | None = None
    create_only: bool = False
    kind: str = "Opaque"


def exact(value, pattern, label):
    value = value.strip()
    if not re.fullmatch(pattern, value):
        raise Refused(f"The protected input for {label} is missing or malformed")
    return value


def database_project():
    sys.path.insert(0, str(ROOT / "platform/databases"))
    import bootstrap

    return bootstrap


def database_entries(role_suffix):
    def build(values):
        bootstrap = database_project()
        project = bootstrap.PROJECTS["production"]
        phrase = exact(values["login"], URL_SAFE, "the database role")
        return {
            "url": f"postgresql://gemini_{ENVIRONMENT}_{role_suffix}.{project.ref}:{phrase}@{bootstrap.POOL}:5432/postgres",
            "ca.crt": (bootstrap.ROOT / "prod-ca-2021.crt").read_text(),
        }

    return build


def single(entry, pattern):
    def build(values):
        return {entry: exact(values[entry], pattern, entry)}

    return build


def background_entries(values):
    pair = {role: exact(values[role], URL_SAFE, role) for role in ("compression", "sync")}
    if pair["compression"] == pair["sync"]:
        raise Refused("The two background roles need independent values")
    return pair


def pull_entries(values):
    user = exact(values["user"], r"[A-Za-z0-9-]{1,39}", "the registry user")
    reader = exact(values["reader"], r"[A-Za-z0-9_]{20,255}", "the registry reader")
    auth = base64.b64encode(f"{user}:{reader}".encode()).decode()
    return {".dockerconfigjson": json.dumps({"auths": {"ghcr.io": {"username": user, "password": reader, "auth": auth}}})}


def custody_entries(values):
    identities = re.findall(r"^AGE-SECRET-KEY-1[0-9A-Z]{58}$", values["verify"], re.MULTILINE)
    if len(identities) != 1:
        raise Refused("Expected exactly one age verification identity")
    return {
        "ledger.key": exact(values["ledger"], r"[a-f0-9]{64}", "the ledger key"),
        "verify.agekey": identities[0] + "\n",
    }


def database(role, *names, namespace=STUDIO):
    return Target(
        tuple((namespace, name) for name in names),
        {"login": f"SUPABASE_GEMINI_{ENVIRONMENT.upper()}_{role.upper()}_PASSWORD"},
        database_entries(role), ("ca.crt", "url"), role=role,
    )


TARGETS = {
    "runtime-database": database(
        "runtime", "gemini-studio-database", "gemini-generation-database", "gemini-sync-owner-database"),
    "backlog-observer": database("backlog", "gemini-backlog-observer", namespace=PLATFORM),
    "backup-database": database("recovery", "gemini-portable-backup-database"),
    "backup-custody": Target(
        ((STUDIO, "gemini-portable-backup-custody"),),
        {"ledger": "GEMINI_PORTABLE_LEDGER_KEY", "verify": "GEMINI_PORTABLE_VERIFY_IDENTITY"},
        custody_entries, ("ledger.key", "verify.agekey"), create_only=True,
    ),
    "generation-api": Target(
        ((STUDIO, "gemini-generation-api"),), {"token": "GEMINI_GENERATION_API_TOKEN"},
        single("token", URL_SAFE), ("token",),
    ),
    "background": Target(
        ((STUDIO, "gemini-background"),),
        {"compression": "GEMINI_BACKGROUND_COMPRESSION_TOKEN", "sync": "GEMINI_BACKGROUND_SYNC_TOKEN"},
        background_entries, ("compression", "sync"),
    ),
    "portable-transfer": Target(
        ((STUDIO, "gemini-portable-transfer"),), {"token": "GEMINI_PORTABLE_TRANSFER_TOKEN"},
        single("token", URL_SAFE), ("token",),
    ),
    "portable-mega": Target(
        ((STUDIO, "gemini-portable-mega"),), {"session": "GEMINI_PORTABLE_MEGA_SESSION"},
        single("session", r"[A-Za-z0-9_+/=-]{16,4096}"), ("session",),
    ),
    "image-pull": Target(
        ((STUDIO, "gemini-ghcr"),), {"user": "GHCR_READ_USER", "reader": "GHCR_READ_TOKEN"},
        pull_entries, (".dockerconfigjson",), kind="kubernetes.io/dockerconfigjson",
    ),
    "owner-access": Target(
        ((STUDIO, "gemini-access"),), {"login": "GEMINI_ACCESS_LOGIN"},
        single("login", r"[^\s@]{1,128}@[^\s@]{1,128}"), ("login",),
    ),
}


def manifests(name, environment):
    """Build the desired objects, consuming only this target's protected inputs."""
    target = TARGETS[name]
    values = {}
    for entry, variable in target.inputs.items():
        value = environment.pop(variable, "")
        if not value:
            raise Refused(f"Missing protected input {variable}")
        values[entry] = value
    entries = target.build(values)
    encoded = {key: base64.b64encode(value.encode()).decode() for key, value in entries.items()}
    built = [{
        "apiVersion": "v1", "kind": "Secret", "type": target.kind,
        "metadata": {"name": resource, "namespace": namespace},
        "data": encoded,
    } for namespace, resource in target.objects]
    return values, built


def check_login(name, values, connect=None):
    """A value the database rejects never replaces a working Secret."""
    role = TARGETS[name].role
    if role is None:
        return
    bootstrap = database_project()
    project = bootstrap.PROJECTS["production"]
    login = f"gemini_{ENVIRONMENT}_{role}"
    try:
        with (connect or bootstrap.connect)(project, login, values["login"].strip()) as connection:
            observed = connection.execute("SELECT current_user").fetchone()[0]
    except Exception:
        raise Refused("The database rejected the protected login or is unavailable") from None
    if observed != login:
        raise Refused("The database login resolved to a different role")


class Cluster:
    def __init__(self, kubeconfig, kubectl):
        if not os.path.isabs(kubeconfig):
            raise Refused("Expected an explicit protected kubeconfig")
        self.base = [kubectl, "--kubeconfig", kubeconfig, "--request-timeout=20s"]

    def run(self, args, payload=None, capture=False):
        result = subprocess.run(
            self.base + args, input=payload, check=True, timeout=25,
            stdout=subprocess.PIPE if capture else subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        return result.stdout.decode() if capture else ""

    def observe(self, namespace, name):
        """Identity and key names only. Data values never leave kubectl."""
        template = "{{.metadata.uid}} {{.metadata.resourceVersion}}{{range $key, $value := .data}} {{$key}}{{end}}"
        fields = self.run([
            "--namespace", namespace, "get", "secret", name, "--ignore-not-found", "-o", "go-template=" + template,
        ], capture=True).split()
        if not fields:
            return None
        if len(fields) < 2:
            raise Refused("Unexpected live object description")
        return {"uid": fields[0], "resourceVersion": fields[1], "keys": sorted(fields[2:])}

    def apply(self, manifest, dry_run):
        args = ["--namespace", manifest["metadata"]["namespace"], "apply", "--server-side",
                "--field-manager=" + MANAGER, "-f", "-"]
        self.run(args + (["--dry-run=server"] if dry_run else []), json.dumps(manifest).encode())


def review_digest(key, revision, name, live, desired):
    if len(key) < 32 or not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise Refused("The review key or revision is unavailable")
    # Keyed, so the digest cannot be used to guess or compare input values.
    body = json.dumps([revision, name, live, desired], sort_keys=True, separators=(",", ":"))
    return hmac.new(hashlib.sha256(key.encode()).digest(), body.encode(), hashlib.sha256).hexdigest()


def deliver(operation, name, environment, cluster, reviewed=None, connect=None):
    if operation not in ("plan", "apply"):
        raise Refused("Choose plan or apply")
    target = TARGETS[name]
    review = environment.pop(REVIEW_KEY, "")
    values, desired = manifests(name, environment)
    check_login(name, values, connect)
    live = [cluster.observe(namespace, resource) for namespace, resource in target.objects]
    digest = review_digest(review, environment.get("GITHUB_SHA", ""), name, live, desired)
    existing = [state is not None for state in live]
    report = {
        "target": name, "operation": operation, "plan_digest": digest,
        "objects": [{
            "namespace": namespace, "name": resource, "keys": sorted(target.keys),
            "action": "create" if not present else "keep" if target.create_only else "update",
        } for (namespace, resource), present in zip(target.objects, existing)],
    }
    if target.create_only and any(existing):
        # Replacing custody would orphan the ledger and its retained points.
        if operation == "apply":
            raise Refused("This object is create-only and already exists")
        return report
    for manifest in desired:
        cluster.apply(manifest, dry_run=True)
    if operation == "plan":
        return report
    if not reviewed or not hmac.compare_digest(reviewed, digest):
        raise Refused("The reviewed digest does not match this plan; run plan again")
    # Each update is atomic and nothing is deleted, so a consumer never sees a gap.
    for manifest in desired:
        cluster.apply(manifest, dry_run=False)
    for namespace, resource in target.objects:
        state = cluster.observe(namespace, resource)
        if state is None or state["keys"] != sorted(target.keys):
            raise Refused("Delivered object does not hold exactly the expected key names")
    report["verified"] = True
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=("plan", "apply"))
    parser.add_argument("target", choices=tuple(TARGETS))
    parser.add_argument("--kubeconfig", required=True)
    parser.add_argument("--kubectl", required=True)
    args = parser.parse_args()
    reviewed = os.environ.pop("REVIEWED_DIGEST", "")
    try:
        report = deliver(args.operation, args.target, os.environ,
                         Cluster(args.kubeconfig, args.kubectl), reviewed)
    except Refused as refusal:
        print(f"Refused: {refusal}", file=sys.stderr)
        return 1
    except (ValueError, OSError, ImportError, subprocess.SubprocessError):
        print("Studio release delivery failed. No input data was logged.", file=sys.stderr)
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
