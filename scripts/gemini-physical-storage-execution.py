#!/usr/bin/env python3
"""Protected execution for reviewed, disposable physical Studio canary Jobs."""

import argparse
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
from datetime import UTC, datetime, timedelta

ROOT = Path(__file__).resolve().parent
CANARY = runpy.run_path(str(ROOT / "gemini-physical-storage-canary.py"))
DELIVERY = runpy.run_path(str(ROOT / "gemini-credential-delivery.py"))
RUN_LABEL = "homelab.tfdraw.dev/canary-run"
CREDENTIAL_NAMES = {"gemini-active-objects", "gemini-ghcr"}


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


def canary_secret(run, namespace, bundle, now):
    # Reuse production input validation and role/path rendering. This does not
    # read or copy a production Secret. The separate leaf must name this run.
    web = DELIVERY["secret_manifest"]("web", bundle)
    cert = bundle["certificate"].encode()
    openssl = DELIVERY["openssl"]
    subject = openssl(["x509", "-noout", "-subject", "-nameopt", "RFC2253"], cert)
    if subject.strip() != ("subject=CN=gemini-active-web-canary-" + run[:12]).encode():
        raise ValueError("Canary leaf must identify this run")
    dates = openssl(["x509", "-noout", "-dates"], cert).decode().splitlines()
    not_before, not_after = (
        datetime.strptime(line.split("=", 1)[1], "%b %d %H:%M:%S %Y %Z").replace(
            tzinfo=UTC
        )
        for line in dates
    )
    if not (
        now - timedelta(hours=24) <= not_before <= now
        and now + timedelta(hours=24) <= not_after <= now + timedelta(hours=72)
    ):
        raise ValueError("Canary leaf must be fresh and short-lived")
    web["metadata"] = {"name": web["metadata"]["name"], "namespace": namespace}
    web["immutable"] = True
    return web, hashlib.sha256(openssl(["x509", "-outform", "DER"], cert)).hexdigest()


def pull_secret(namespace, username, token):
    if (
        not re.fullmatch(r"[A-Za-z0-9_\-\[\]]{1,64}", username)
        or not token
        or len(token) > 8192
    ):
        raise ValueError("Missing protected job-scoped GHCR identity")
    auth = base64.b64encode(f"{username}:{token}".encode()).decode()
    data = base64.b64encode(canonical({"auths": {"ghcr.io": {"auth": auth}}})).decode()
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "type": "kubernetes.io/dockerconfigjson",
        "metadata": {"name": "gemini-ghcr", "namespace": namespace},
        "immutable": True,
        "data": {".dockerconfigjson": data},
    }


def labeled(document, run):
    document["metadata"].setdefault("labels", {})[RUN_LABEL] = run
    return document


def review(kube, run, ips, web, fingerprint, revision):
    image = CANARY["PINNED_IMAGE"]
    namespace = CANARY["inputs"](run, image)
    if not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("A reviewed immutable infrastructure revision is required")
    if kube.get("namespace", namespace, ignore=True):
        raise ValueError("Refusing to reuse an existing canary namespace")
    nodes = {worker: kube.get("node", worker) for worker in CANARY["WORKERS"]}
    setup = CANARY["render"](run, image, ips, "setup")["items"]
    jobs = CANARY["render"](run, image, [], "jobs", nodes)["items"]
    # Never place a private key, pull credential or Secret data in evidence.
    plan = {
        "revision": revision,
        "run": run,
        "namespace": namespace,
        "image": image,
        "leafFingerprint": fingerprint,
        "rolesAnywhereConfigSha256": hashlib.sha256(
            base64.b64decode(web["data"]["config"])
        ).hexdigest(),
        "credentials": sorted(CREDENTIAL_NAMES),
        "setup": [labeled(entry, run) for entry in setup],
        "jobs": [labeled(entry, run) for entry in jobs],
    }
    return plan, hashlib.sha256(canonical(plan)).hexdigest()


class Kube:
    def __init__(self, kubectl, kubeconfig):
        if not Path(kubectl).is_absolute() or not Path(kubeconfig).is_absolute():
            raise ValueError("Protected kubectl and kubeconfig paths must be absolute")
        self.command = [kubectl, "--kubeconfig", kubeconfig, "--request-timeout=15s"]

    def call(self, *args, document=None, timeout=20):
        result = subprocess.run(
            [*self.command, *args],
            input=None if document is None else canonical(document),
            capture_output=True,
            check=False,
            timeout=timeout,
        )
        if result.returncode:
            raise RuntimeError("Protected Kubernetes operation failed")
        return result.stdout

    def get(self, kind, name, namespace=None, ignore=False):
        options = ["--namespace", namespace] if namespace else []
        if ignore:
            options.append("--ignore-not-found")
        output = self.call("get", kind, name, *options, "-o", "json")
        return json.loads(output) if output.strip() else None

    def create(self, document, dry_run=False):
        flags = ["--dry-run=server"] if dry_run else []
        return json.loads(
            self.call("create", "-f", "-", *flags, "-o", "json", document=document)
        )

    def delete_credential(self, namespace, name, uid, version):
        if (
            name not in CREDENTIAL_NAMES
            or not uid
            or not version
            or not re.fullmatch(r"gemini-storage-canary-[a-f0-9]{16}", namespace)
        ):
            raise ValueError("Unsafe credential cleanup target")
        path = f"/api/v1/namespaces/{namespace}/secrets/{name}"
        self.call(
            "delete",
            "--raw",
            path,
            "-f",
            "-",
            document={
                "apiVersion": "v1",
                "kind": "DeleteOptions",
                "preconditions": {"uid": uid, "resourceVersion": version},
            },
        )

    def evidence(self, plan, worker):
        namespace, name = plan["namespace"], CANARY["job_name"](worker)
        self.call(
            "wait",
            "--for=condition=complete",
            f"job/{name}",
            "--namespace",
            namespace,
            "--timeout=120s",
            "--request-timeout=125s",
            timeout=130,
        )
        job = self.get("job", name, namespace)
        uid = job["metadata"]["uid"]
        pods = json.loads(
            self.call(
                "get",
                "pods",
                "--namespace",
                namespace,
                "--selector",
                "batch.kubernetes.io/controller-uid=" + uid,
                "-o",
                "json",
            )
        )["items"]
        if len(pods) != 1:
            raise ValueError("Expected exactly one canary Pod")
        pod = pods[0]
        log = self.call(
            "logs",
            pod["metadata"]["name"],
            "--namespace",
            namespace,
            "--container",
            "canary",
            "--limit-bytes=4096",
        )
        return {
            "node": self.get("node", worker),
            "job": job,
            "pod": pod,
            "probe": self.get("configmap", CANARY["APP"], namespace),
            "result": json.loads(log),
        }


def execute(kube, plan, digest, expected, web, pull):
    if not re.fullmatch(r"[0-9a-f]{64}", expected) or not hmac.compare_digest(
        digest, expected
    ):
        raise ValueError("Exact reviewed canary plan digest required")
    namespace, run = plan["namespace"], plan["run"]
    # No adoption of existing state. Race with another actor fails on create.
    staged = []
    try:
        for resource in plan["setup"]:
            kube.create(resource, dry_run=True)
            kube.create(resource)
        for secret in (web, pull):
            metadata = kube.create(labeled(secret, run))["metadata"]
            if (
                metadata.get("namespace") != namespace
                or metadata["name"] not in CREDENTIAL_NAMES
                or metadata.get("labels", {}).get(RUN_LABEL) != run
                or not metadata.get("uid")
                or not metadata.get("resourceVersion")
            ):
                raise ValueError("Secret create receipt did not identify this run")
            staged.append(
                (metadata["name"], metadata["uid"], metadata["resourceVersion"])
            )
        for fixture in plan["jobs"]:
            kube.create(fixture, dry_run=True)
            kube.create(fixture)
        result = {worker: kube.evidence(plan, worker) for worker in CANARY["WORKERS"]}
        return CANARY["verify"](run, plan["image"], result)
    finally:
        cleanup_failed = False
        for name, uid, version in reversed(staged):
            try:
                kube.delete_credential(namespace, name, uid, version)
            except (RuntimeError, OSError, subprocess.SubprocessError, ValueError):
                cleanup_failed = True
        if cleanup_failed:
            raise RuntimeError(
                "Canary credential cleanup needs protected reconciliation"
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("plan", "apply"))
    parser.add_argument("--run", required=True)
    parser.add_argument(
        "--endpoint-ips",
        required=True,
        help="Comma-separated reviewed public addresses",
    )
    parser.add_argument("--revision", required=True)
    parser.add_argument("--expected-digest", default="")
    parser.add_argument("--kubeconfig", required=True)
    parser.add_argument("--kubectl", required=True)
    args = parser.parse_args()
    try:
        image = CANARY["PINNED_IMAGE"]
        namespace = CANARY["inputs"](args.run, image)
        bundle = json.loads(os.environ.pop("STUDIO_CANARY_CREDENTIAL_BUNDLE", ""))
        pull_token = os.environ.pop("CANARY_PULL_TOKEN", "")
        web, fingerprint = canary_secret(args.run, namespace, bundle, datetime.now(UTC))
        kube = Kube(args.kubectl, args.kubeconfig)
        plan, digest = review(
            kube,
            args.run,
            args.endpoint_ips.split(","),
            web,
            fingerprint,
            args.revision,
        )
        if args.operation == "plan":
            print(json.dumps({"digest": digest, "plan": plan}, indent=2))
        else:
            pull = pull_secret(
                namespace, os.environ.get("CANARY_PULL_USER", ""), pull_token
            )
            print(
                json.dumps(execute(kube, plan, digest, args.expected_digest, web, pull))
            )
    except (
        ValueError,
        RuntimeError,
        KeyError,
        TypeError,
        OSError,
        subprocess.SubprocessError,
    ):
        print(
            "Protected canary validation or execution failed. Review run-scoped resources and cleanup before retrying."
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
