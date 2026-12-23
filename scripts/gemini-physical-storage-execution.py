#!/usr/bin/env python3
"""Protected execution for reviewed, disposable physical Studio canary Jobs."""

import argparse
import base64
import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import re
import runpy
import socket
import subprocess
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parent
CANARY = runpy.run_path(str(ROOT / "gemini-physical-storage-canary.py"))
DELIVERY = runpy.run_path(str(ROOT / "gemini-credential-delivery.py"))
RUN_LABEL = "homelab.tfdraw.dev/canary-run"
CREDENTIAL_NAMES = {"gemini-active-objects", "gemini-ghcr"}
REGISTRY = "ghcr.io"
REPOSITORY = "tusharsariya/gemini-studio"
MANIFEST_TYPES = (
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)
TOKEN_PATH = "/token?" + urlencode(
    {"service": REGISTRY, "scope": f"repository:{REPOSITORY}:pull"}
)


class RegistryPreflightError(ValueError):
    pass


class RegistryDenied(RegistryPreflightError):
    pass


def registry_get(path, headers):
    connection = http.client.HTTPSConnection(REGISTRY, timeout=8)
    try:
        connection.request("GET", path, headers=headers)
        with connection.getresponse() as response:
            if response.status in (401, 403):
                raise RegistryDenied("Registry authentication denied")
            if response.status != 200:
                raise RegistryPreflightError("Registry preflight request failed")
            body = response.read(1024 * 1024 + 1)
            if len(body) > 1024 * 1024:
                raise RegistryPreflightError("Registry preflight response too large")
            return body
    finally:
        connection.close()


def basic_auth(username, token):
    if (
        not re.fullmatch(r"[A-Za-z0-9_\-\[\]]{1,64}", username)
        or not re.fullmatch(r"[!-~]{1,8192}", token)
    ):
        raise RegistryPreflightError("Invalid protected registry credential")
    return base64.b64encode(f"{username}:{token}".encode()).decode()


def registry_token(get, username, token):
    auth = basic_auth(username, token)
    response = json.loads(get(TOKEN_PATH, {"Authorization": "Basic " + auth}))
    candidate = response.get("token") or response.get("access_token")
    if not isinstance(candidate, str) or not re.fullmatch(r"[!-~]{1,8192}", candidate):
        raise RegistryPreflightError("Registry did not issue a usable pull token")
    return candidate, response.get("expires_in")


def verify_manifest(get, token):
    digest = CANARY["PINNED_IMAGE"].rsplit("@", 1)[1]
    body = get(
        f"/v2/{REPOSITORY}/manifests/{digest}",
        {"Authorization": "Bearer " + token, "Accept": ", ".join(MANIFEST_TYPES)},
    )
    if "sha256:" + hashlib.sha256(body).hexdigest() != digest:
        raise RegistryPreflightError("Registry response did not match pinned image manifest")
    document = json.loads(body)
    if (
        document.get("schemaVersion") != 2
        or document.get("mediaType") not in MANIFEST_TYPES
        or not isinstance(document.get("config"), dict)
        or not isinstance(document.get("layers"), list)
    ):
        raise RegistryPreflightError("Registry did not return a platform image manifest")


def registry_preflight(namespace, primary, fallback, get=registry_get):
    # Only an access denial on the job credential permits the protected fallback.
    for identity in (primary, fallback):
        if not all(identity):
            continue
        username, credential = identity
        try:
            scoped, lifetime = registry_token(get, username, credential)
            verify_manifest(get, scoped)
        except RegistryDenied:
            continue
        if (
            scoped in {primary[1], fallback[1]}
            or type(lifetime) is not int
            or not 240 <= lifetime <= 3600
        ):
            raise RegistryPreflightError("Registry did not issue a bounded temporary pull credential")
        # Kubernetes parses dockerconfig auth as Basic. Prove the issued token
        # works as the password on that same challenge path before using it.
        pull_access, _ = registry_token(get, username, scoped)
        verify_manifest(get, pull_access)
        return pull_secret(namespace, username, scoped)
    raise RegistryDenied("Neither approved identity could access the pinned manifest")


def resolve_endpoints(resolve=socket.getaddrinfo):
    endpoints = {
        hostname: sorted({
            row[4][0]
            for row in resolve(hostname, 443, socket.AF_INET, socket.SOCK_STREAM)
        })
        for hostname in CANARY["ENDPOINTS"]
    }
    CANARY["endpoint_aliases"](endpoints)
    return endpoints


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
    auth = basic_auth(username, token)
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


def review(kube, run, endpoints, web, fingerprint, revision):
    image = CANARY["PINNED_IMAGE"]
    namespace = CANARY["inputs"](run, image)
    if not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("A reviewed immutable infrastructure revision is required")
    if kube.get("namespace", namespace, ignore=True):
        raise ValueError("Refusing to reuse an existing canary namespace")
    endpoints = {host: sorted(set(addresses)) for host, addresses in endpoints.items()}
    nodes = {worker: kube.get("node", worker) for worker in CANARY["WORKERS"]}
    setup = CANARY["render"](run, image, endpoints, "setup")["items"]
    jobs = CANARY["render"](run, image, endpoints, "jobs", nodes)["items"]
    # Never place a private key, pull credential or Secret data in evidence.
    plan = {
        "revision": revision,
        "run": run,
        "namespace": namespace,
        "image": image,
        "endpoints": endpoints,
        "leafFingerprint": fingerprint,
        "rolesAnywhereConfigSha256": hashlib.sha256(
            base64.b64decode(web["data"]["config"])
        ).hexdigest(),
        "credentials": sorted(CREDENTIAL_NAMES),
        "setup": [labeled(entry, run) for entry in setup],
        "jobs": [labeled(entry, run) for entry in jobs],
    }
    return plan, hashlib.sha256(canonical(plan)).hexdigest()


def plan_summary(plan, digest):
    return {
        "digest": digest,
        "image": CANARY["PINNED_IMAGE"],
        "approvedWorkers": sorted(CANARY["WORKERS"]),
        "jobCount": len(plan["jobs"]),
        "endpointAddressCount": len(CANARY["endpoint_aliases"](plan["endpoints"])),
        "reviewedTlsEndpointsPinned": True,
        "registryPullVerified": True,
    }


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
        return CANARY["verify"](run, plan["image"], result, plan["endpoints"])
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
    parser.add_argument("--revision", required=True)
    parser.add_argument("--expected-digest", default="")
    parser.add_argument("--kubeconfig", required=True)
    parser.add_argument("--kubectl", required=True)
    args = parser.parse_args()
    try:
        image = CANARY["PINNED_IMAGE"]
        namespace = CANARY["inputs"](args.run, image)
        bundle = json.loads(os.environ.pop("STUDIO_CANARY_CREDENTIAL_BUNDLE", ""))
        primary = (
            os.environ.pop("CANARY_PULL_USER", ""),
            os.environ.pop("CANARY_PULL_TOKEN", ""),
        )
        fallback = (
            os.environ.pop("GHCR_READ_USER", ""),
            os.environ.pop("GHCR_READ_TOKEN", ""),
        )
        web, fingerprint = canary_secret(args.run, namespace, bundle, datetime.now(UTC))
        kube = Kube(args.kubectl, args.kubeconfig)
        plan, digest = review(
            kube,
            args.run,
            resolve_endpoints(),
            web,
            fingerprint,
            args.revision,
        )
        pull = registry_preflight(namespace, primary, fallback)
        if args.operation == "plan":
            print(json.dumps(plan_summary(plan, digest), indent=2))
        else:
            print(
                json.dumps(execute(kube, plan, digest, args.expected_digest, web, pull))
            )
    except RegistryPreflightError:
        print("Protected registry preflight could not verify a temporary pull credential.")
        return 1
    except (
        ValueError,
        RuntimeError,
        AttributeError,
        http.client.HTTPException,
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
