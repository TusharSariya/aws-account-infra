#!/usr/bin/env python3
"""Protected execution for reviewed, disposable physical Studio canary Jobs."""

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import re
import runpy
import socket
import ssl
import subprocess
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parent
CANARY = runpy.run_path(str(ROOT / "gemini-physical-storage-canary.py"))
DELIVERY = runpy.run_path(str(ROOT / "gemini-credential-delivery.py"))
RUN_LABEL = CANARY["RUN_LABEL"]
UNKNOWN = object()
REGISTRY = "ghcr.io"
REGISTRY_USER_AGENT = "gemini-physical-storage-canary/1"
REPOSITORY = "tusharsariya/gemini-studio"
MANIFEST_TYPES = (
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)
TOKEN_PATH = "/token?" + urlencode(
    {"service": REGISTRY, "scope": f"repository:{REPOSITORY}:pull"}
)


class RegistryStatus(StrEnum):
    IDENTITY_MISSING = "identity-missing"
    IDENTITY_INVALID = "identity-invalid"
    HTTP_ERROR = "http-error"
    RESPONSE_TOO_LARGE = "response-too-large"
    DNS_ERROR = "dns-error"
    TLS_ERROR = "tls-error"
    TIMEOUT = "timeout"
    TRANSPORT_ERROR = "transport-error"
    MALFORMED_TOKEN_RESPONSE = "malformed-token-response"
    MANIFEST_DIGEST_MISMATCH = "manifest-digest-mismatch"
    MANIFEST_FORMAT_INVALID = "manifest-format-invalid"
    MANIFEST_VERIFIED = "manifest-verified"


class RegistryPreflightError(ValueError):
    def __init__(self, message, status, *, http_status=None):
        super().__init__(message)
        self.status = status
        self.http_status = http_status


def registry_get(path, headers):
    connection = http.client.HTTPSConnection(REGISTRY, timeout=8)
    try:
        connection.request("GET", path, headers={**headers, "User-Agent": REGISTRY_USER_AGENT})
        with connection.getresponse() as response:
            if response.status != 200:
                raise RegistryPreflightError(
                    "Registry HTTP request failed", RegistryStatus.HTTP_ERROR,
                    http_status=response.status,
                )
            body = response.read(1024 * 1024 + 1)
            if len(body) > 1024 * 1024:
                raise RegistryPreflightError(
                    "Registry preflight response too large", RegistryStatus.RESPONSE_TOO_LARGE,
                    http_status=response.status,
                )
            return body
    except (OSError, http.client.HTTPException) as exc:
        if isinstance(exc, socket.gaierror):
            status = RegistryStatus.DNS_ERROR
        elif isinstance(exc, ssl.SSLError):
            status = RegistryStatus.TLS_ERROR
        elif isinstance(exc, TimeoutError):
            status = RegistryStatus.TIMEOUT
        else:
            status = RegistryStatus.TRANSPORT_ERROR
        raise RegistryPreflightError("Registry transport failed", status) from None
    finally:
        connection.close()


def basic_auth(username, token):
    if (
        not re.fullmatch(r"[A-Za-z0-9_\-\[\]]{1,64}", username)
        or not re.fullmatch(r"[!-~]{1,8192}", token)
    ):
        raise RegistryPreflightError(
            "Invalid protected registry credential", RegistryStatus.IDENTITY_INVALID
        )
    return base64.b64encode(f"{username}:{token}".encode()).decode()


def registry_json(body, status):
    try:
        document = json.loads(body)
    except ValueError:
        document = None
    if not isinstance(document, dict):
        raise RegistryPreflightError("Invalid registry response format", status)
    return document


def registry_token(get, auth):
    response = registry_json(
        get(TOKEN_PATH, {"Authorization": "Basic " + auth, "Accept": "application/json"}),
        RegistryStatus.MALFORMED_TOKEN_RESPONSE,
    )
    candidate = response.get("token") or response.get("access_token")
    if not isinstance(candidate, str) or not re.fullmatch(r"[!-~]{1,8192}", candidate):
        raise RegistryPreflightError(
            "Registry did not issue a usable pull token", RegistryStatus.MALFORMED_TOKEN_RESPONSE
        )
    return candidate


def verify_manifest(get, token):
    digest = CANARY["PINNED_IMAGE"].rsplit("@", 1)[1]
    body = get(
        f"/v2/{REPOSITORY}/manifests/{digest}",
        {"Authorization": "Bearer " + token, "Accept": ", ".join(MANIFEST_TYPES)},
    )
    if "sha256:" + hashlib.sha256(body).hexdigest() != digest:
        raise RegistryPreflightError(
            "Registry response did not match pinned image manifest",
            RegistryStatus.MANIFEST_DIGEST_MISMATCH,
        )
    document = registry_json(body, RegistryStatus.MANIFEST_FORMAT_INVALID)
    if (
        document.get("schemaVersion") != 2
        or document.get("mediaType") not in MANIFEST_TYPES
        or not isinstance(document.get("config"), dict)
        or not isinstance(document.get("layers"), list)
    ):
        raise RegistryPreflightError(
            "Registry did not return a platform image manifest",
            RegistryStatus.MANIFEST_FORMAT_INVALID,
        )


def registry_preflight(credential, *, get=registry_get, diagnostic=None):
    result = {} if diagnostic is None else diagnostic
    username, token = credential
    result["phase"] = "credential"
    try:
        if not username or not token:
            raise RegistryPreflightError(
                "Missing protected registry credential", RegistryStatus.IDENTITY_MISSING
            )
        # Validate inputs before making an exchange and associate failures
        # only with fixed operation names, never a URL or response body.
        auth = basic_auth(username, token)
        result["phase"] = "token"
        scoped = registry_token(get, auth)
        result["phase"] = "manifest"
        verify_manifest(get, scoped)
    except RegistryPreflightError as exc:
        result.update(status=exc.status, httpStatus=exc.http_status)
        raise
    result.update(status=RegistryStatus.MANIFEST_VERIFIED, httpStatus=200)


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


def tls_health(endpoints, *, connect=socket.create_connection, make_context=ssl.create_default_context):
    CANARY["endpoint_aliases"](endpoints)
    context = make_context()

    def check(target):
        hostname, address = target
        with connect((address, 443), timeout=4) as sock:
            with context.wrap_socket(sock, server_hostname=hostname):
                pass

    with ThreadPoolExecutor(max_workers=8) as workers:
        list(workers.map(check, ((host, ip) for host, ips in endpoints.items() for ip in ips)))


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
    web["metadata"] = {"name": CANARY["credential_name"](run), "namespace": namespace}
    web["immutable"] = True
    return web, hashlib.sha256(openssl(["x509", "-outform", "DER"], cert)).hexdigest()


def labeled(document, run):
    document["metadata"].setdefault("labels", {})[RUN_LABEL] = run
    return document


def selector_can_match(selector, labels):
    for key, value in selector.get("matchLabels", {}).items():
        if key not in labels or labels[key] not in (value, UNKNOWN):
            return False
    for entry in selector.get("matchExpressions", []):
        key, op = entry["key"], entry["operator"]
        values = entry.get("values", [])
        if op == "Exists" and key not in labels:
            return False
        if op == "DoesNotExist" and key in labels:
            return False
        if op == "In" and (key not in labels or (labels[key] not in values and labels[key] is not UNKNOWN)):
            return False
        if op == "NotIn" and labels.get(key) in values:
            return False
        if op not in ("Exists", "DoesNotExist", "In", "NotIn"):
            raise ValueError("Unrecognized selector operator")
    return True


def check_isolation(kube, namespace, jobs, run_policies=None, smoke=()):
    # The Job controller adds both current and legacy Job labels.
    pod_labels = [pod["metadata"]["labels"] for pod in smoke]
    for job in jobs:
        name = job["metadata"]["name"]
        pod_labels.append({
            **job["spec"]["template"]["metadata"]["labels"],
            "job-name": name,
            "batch.kubernetes.io/job-name": name,
            "controller-uid": UNKNOWN,
            "batch.kubernetes.io/controller-uid": UNKNOWN,
        })
    for service in kube.list("services", namespace):
        match = service["spec"].get("selector")
        if match and any(selector_can_match({"matchLabels": match}, labels) for labels in pod_labels):
            raise ValueError("Canary Pod labels may collide with a Service selector")
    remaining_policies = dict(run_policies or {})
    for policy in kube.list("networkpolicies", namespace):
        name = policy["metadata"]["name"]
        if name in remaining_policies:
            created = remaining_policies.pop(name)
            if policy["spec"] != created["spec"] or any(
                policy["metadata"][field] != created["metadata"][field]
                for field in ("uid", "resourceVersion")
            ):
                raise ValueError("Canary isolation policy changed after creation")
        elif any(selector_can_match(policy["spec"]["podSelector"], labels) for labels in pod_labels):
            raise ValueError("Canary Pod labels may collide with a NetworkPolicy selector")
    if remaining_policies:
        raise ValueError("Canary isolation policy missing after creation")
    # Cilium applies its own policies in addition to Kubernetes NetworkPolicy.
    # A cluster-wide rule or an unrecognized namespaced selector requires an
    # explicit isolation review before this fixture can be admitted.
    if kube.list("ciliumclusterwidenetworkpolicies.cilium.io", None):
        raise ValueError("Canary isolation cannot verify cluster-wide Cilium policies")
    for policy in kube.list("ciliumnetworkpolicies.cilium.io", namespace):
        rules = ([policy["spec"]] if policy.get("spec") else []) + policy.get("specs", [])
        for rule in rules:
            match = rule.get("endpointSelector", {}).get("matchLabels")
            if (
                not match
                or set(match) != {"app"}
                or set(rule["endpointSelector"]) != {"matchLabels"}
                or any(selector_can_match({"matchLabels": match}, labels) for labels in pod_labels)
            ):
                raise ValueError("Canary isolation cannot exclude a Cilium policy selector")


def review(kube, run, endpoints, web, fingerprint, revision):
    image = CANARY["PINNED_IMAGE"]
    namespace = CANARY["inputs"](run, image)
    if not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("A reviewed immutable infrastructure revision is required")
    endpoints = {host: sorted(set(addresses)) for host, addresses in endpoints.items()}
    nodes = {worker: kube.get("node", worker) for worker in CANARY["WORKERS"]}
    setup = CANARY["render"](run, image, endpoints, "setup")["items"]
    jobs = CANARY["render"](run, image, endpoints, "jobs", nodes)["items"]
    smoke = CANARY["render"](run, image, endpoints, "smoke", nodes)["items"]
    for resource in [*setup, *smoke, *jobs]:
        if kube.get(resource["kind"], resource["metadata"]["name"], namespace, ignore=True):
            raise ValueError("Refusing to reuse an existing canary resource")
    if kube.list("pods", namespace, selector=f"{RUN_LABEL}={run}"):
        raise ValueError("Refusing to select an existing Pod")
    check_isolation(kube, namespace, jobs, smoke=smoke)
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
        "canaryCredential": CANARY["credential_name"](run),
        "imagePullSecretReference": CANARY["PULL_SECRET"],
        "setup": [labeled(entry, run) for entry in setup],
        "smoke": smoke,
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
        "approvedAwsEndpoints": plan["endpoints"],
        "reviewedTlsEndpointsPinned": True,
        "plannedImagePullSmokeCount": len(plan["smoke"]),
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

    def list(self, kind, namespace, selector=None):
        options = ["--namespace", namespace] if namespace else []
        if selector:
            options.extend(("--selector", selector))
        return json.loads(self.call("get", kind, *options, "-o", "json"))["items"]

    def create(self, document, dry_run=False):
        flags = ["--dry-run=server"] if dry_run else []
        return json.loads(
            self.call("create", "-f", "-", *flags, "-o", "json", document=document)
        )

    def delete_credential(self, namespace, name, uid, version):
        if (
            namespace != CANARY["NAMESPACE"]
            or not re.fullmatch(r"gemini-storage-canary-[a-f0-9]{16}-web", name)
            or not uid
            or not version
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

    def completed_smoke(self, namespace, name):
        self.call(
            "wait", "--for=jsonpath={.status.phase}=Succeeded", f"pod/{name}",
            "--namespace", namespace, "--timeout=120s", "--request-timeout=125s",
            timeout=130,
        )
        return self.get("pod", name, namespace)

    def evidence(self, plan, worker):
        namespace, name = plan["namespace"], CANARY["job_name"](plan["run"], worker)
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
            "probe": self.get("configmap", CANARY["fixture_name"](plan["run"]), namespace),
            "result": json.loads(log),
        }


def require_reviewed_digest(digest, expected):
    if not re.fullmatch(r"[0-9a-f]{64}", expected) or not hmac.compare_digest(
        digest, expected
    ):
        raise ValueError("Exact reviewed canary plan digest required")


def execute(kube, plan, digest, expected, web):
    require_reviewed_digest(digest, expected)
    namespace, run = plan["namespace"], plan["run"]
    name = CANARY["credential_name"](run)
    if web["metadata"] != {"name": name, "namespace": namespace} or web.get("immutable") is not True:
        raise ValueError("Canary web credential did not match the immutable run scope")
    if kube.list("pods", namespace, selector=f"{RUN_LABEL}={run}"):
        raise ValueError("Refusing to select an existing Pod")
    check_isolation(kube, namespace, plan["jobs"], smoke=plan["smoke"])
    current_policies = {}
    receipt = None

    def stage(resource):
        kube.create(resource, dry_run=True)
        created = kube.create(resource)
        if resource["kind"] == "NetworkPolicy":
            if created["spec"] != resource["spec"]:
                raise ValueError("Canary isolation policy differs from reviewed spec")
            current_policies[resource["metadata"]["name"]] = created

    def recheck_isolation():
        check_isolation(kube, namespace, plan["jobs"], current_policies, smoke=plan["smoke"])

    try:
        # Kubelet pulls on the host network. The smoke Pod itself has no egress
        # and no mounted credentials while the completed runtimes are verified.
        for resource in plan["setup"]:
            if resource["kind"] == "ServiceAccount" or resource["metadata"]["name"].endswith("-deny"):
                stage(resource)
        created_smoke = []
        for pod in plan["smoke"]:
            recheck_isolation()
            CANARY["verify_smoke_spec"](kube.create(pod, dry_run=True), pod)
            created = kube.create(pod)
            created_smoke.append((pod, created["metadata"]["uid"]))
        for pod, uid in created_smoke:
            worker = pod["spec"]["nodeSelector"]["kubernetes.io/hostname"]
            done = kube.completed_smoke(namespace, pod["metadata"]["name"])
            CANARY["verify_smoke"](done, pod, uid, worker, kube.get("node", worker))
        recheck_isolation()
        for resource in plan["setup"]:
            if resource["kind"] == "ConfigMap" or resource["metadata"]["name"].endswith("-egress"):
                stage(resource)
        kube.create(labeled(web, run), dry_run=True)
        metadata = kube.create(web)["metadata"]
        if (
            metadata.get("namespace") != namespace
            or metadata["name"] != name
            or metadata.get("labels", {}).get(RUN_LABEL) != run
            or not metadata.get("uid")
            or not metadata.get("resourceVersion")
        ):
            raise ValueError("Secret create receipt did not identify this run")
        receipt = (metadata["uid"], metadata["resourceVersion"])
        for fixture in plan["jobs"]:
            recheck_isolation()
            preview = kube.create(fixture, dry_run=True)
            template = preview["spec"]["template"]
            permitted_labels = {
                RUN_LABEL,
                "job-name", "batch.kubernetes.io/job-name",
                "controller-uid", "batch.kubernetes.io/controller-uid",
            }
            labels = template["metadata"]["labels"]
            if labels.get(RUN_LABEL) != run or not set(labels) <= permitted_labels:
                raise ValueError("Job admission introduced unintended canary selectors")
            CANARY["verify_pod_configuration"](
                template["spec"], fixture["spec"]["template"]["spec"]
            )
            kube.create(fixture)
        result = {worker: kube.evidence(plan, worker) for worker in CANARY["WORKERS"]}
        recheck_isolation()
        return {
            **CANARY["verify"](run, plan["image"], result, plan["endpoints"]),
            "verifiedKubeletImagePullWorkerCount": len(created_smoke),
        }
    finally:
        if receipt:
            try:
                kube.delete_credential(namespace, name, *receipt)
            except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as exc:
                raise RuntimeError(
                    "Canary credential cleanup needs protected reconciliation"
                ) from exc


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("registry", "plan", "apply"))
    parser.add_argument("--run")
    parser.add_argument("--revision")
    parser.add_argument("--expected-digest", default="")
    parser.add_argument("--reviewed-endpoints", default="")
    parser.add_argument("--kubeconfig")
    parser.add_argument("--kubectl")
    args = parser.parse_args()
    diagnostic = {}
    try:
        image = CANARY["PINNED_IMAGE"]
        if args.operation == "registry":
            read_credential = (
                os.environ.pop("GHCR_READ_USER", ""),
                os.environ.pop("GHCR_READ_TOKEN", ""),
            )
            registry_preflight(read_credential, diagnostic=diagnostic)
            print(json.dumps({
                "image": image,
                "registryManifestVerified": True,
                "registryStatus": diagnostic,
            }))
            return 0
        if not all((args.run, args.revision, args.kubectl, args.kubeconfig)):
            raise ValueError("Canary plan and apply require protected fixture inputs")
        namespace = CANARY["inputs"](args.run, image)
        bundle = json.loads(os.environ.pop("STUDIO_CANARY_CREDENTIAL_BUNDLE", ""))
        web, fingerprint = canary_secret(args.run, namespace, bundle, datetime.now(UTC))
        kube = Kube(args.kubectl, args.kubeconfig)
        endpoints = (
            json.loads(args.reviewed_endpoints)
            if args.operation == "apply"
            else resolve_endpoints()
        )
        plan, digest = review(kube, args.run, endpoints, web, fingerprint, args.revision)
        if args.operation == "apply":
            require_reviewed_digest(digest, args.expected_digest)
            tls_health(plan["endpoints"])
        if args.operation == "plan":
            print(json.dumps(plan_summary(plan, digest)))
        else:
            print(json.dumps(execute(kube, plan, digest, args.expected_digest, web)))
    except RegistryPreflightError:
        print(json.dumps({"registryManifestVerified": False, "registryStatus": diagnostic}))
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
