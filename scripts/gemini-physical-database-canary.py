#!/usr/bin/env python3
"""Review or run the two-worker read-only Gemini database canary."""

import argparse
import base64
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import runpy
import signal
import socket
import subprocess

ROOT = Path(__file__).resolve().parent
STORAGE = runpy.run_path(str(ROOT / "gemini-physical-storage-canary.py"))
EXEC = runpy.run_path(str(ROOT / "gemini-physical-storage-execution.py"))
PROBE = ROOT / "gemini-physical-database-probe.cjs"
CA = ROOT.parent / "platform/databases/prod-ca-2021.crt"
HOST = "aws-2-us-east-1.pooler.supabase.com"
IMAGE = STORAGE["PINNED_IMAGE"]
WORKERS = STORAGE["WORKERS"]
APP = "gemini-db-canary"
NAMESPACE = "homelab-services"
PULL_SECRET = "gemini-ghcr"
LABEL = EXEC["RUN_LABEL"]
PASSWORD = "SUPABASE_GEMINI_SANDBOX_RUNTIME_PASSWORD"


def fixture_name(run):
    if not re.fullmatch(r"[a-f0-9]{32}", run):
        raise ValueError("Expected a fresh run identifier")
    return f"{APP}-{run[:16]}"


def credential_name(run):
    return fixture_name(run) + "-runtime"


def namespace_for(run):
    fixture_name(run)
    return NAMESPACE


class Kube(EXEC["Kube"]):
    def list(self, kind, namespace=None, selector=None):
        options = ["--namespace", namespace] if namespace else []
        if selector:
            options.extend(("--selector", selector))
        return json.loads(self.call("get", kind, *options, "-o", "json"))["items"]


def selector_matches(selector, labels):
    if set(selector) - {"matchLabels", "matchExpressions"}:
        raise ValueError("Unknown isolation selector")
    return all(
        labels.get(key) == value
        for key, value in selector.get("matchLabels", {}).items()
    ) and all(
        expression_matches(entry, labels)
        for entry in selector.get("matchExpressions", [])
    )


def expression_matches(entry, labels):
    key, op, values = entry["key"], entry["operator"], entry.get("values", [])
    if op == "Exists":
        return key in labels
    if op == "DoesNotExist":
        return key not in labels
    if op == "In":
        return key in labels and labels[key] in values
    if op == "NotIn":
        return key not in labels or labels[key] not in values
    raise ValueError("Unknown isolation selector operator")


def check_isolation(kube, plan, created=None):
    namespace, run = plan["namespace"], plan["run"]
    labels = {LABEL: run}
    remaining = dict(created or {})
    for service in kube.list("services", namespace):
        match = service["spec"].get("selector")
        if match and selector_matches({"matchLabels": match}, labels):
            raise ValueError("Proof labels overlap an existing Service")
    for policy in kube.list("networkpolicies", namespace):
        name = policy["metadata"]["name"]
        if name in remaining:
            expected = remaining.pop(name)
            if policy["spec"] != expected["spec"] or any(
                policy["metadata"][key] != expected["metadata"][key]
                for key in ("uid", "resourceVersion")
            ):
                raise ValueError("Run isolation changed")
        elif selector_matches(policy["spec"]["podSelector"], labels):
            raise ValueError("Proof labels overlap an external NetworkPolicy")
    if remaining or kube.list("ciliumclusterwidenetworkpolicies.cilium.io"):
        raise ValueError("Cannot prove a bounded egress policy")
    for policy in kube.list("ciliumnetworkpolicies.cilium.io", namespace):
        rules = ([policy["spec"]] if policy.get("spec") else []) + policy.get(
            "specs", []
        )
        if not rules:
            raise ValueError("Cannot exclude a Cilium policy")
        for rule in rules:
            selector = rule.get("endpointSelector", {})
            match = selector.get("matchLabels", {})
            if (
                set(selector) != {"matchLabels"}
                or set(match) != {"app"}
                or selector_matches(selector, labels)
            ):
                raise ValueError("Cannot exclude a Cilium policy")


def check_fresh(kube, plan):
    if kube.list("pods", NAMESPACE, selector=f"{LABEL}={plan['run']}"):
        raise ValueError("Run label is already in use")
    for entry in [*plan["setup"], *plan["pods"]]:
        if kube.get(
            entry["kind"].lower(), entry["metadata"]["name"], NAMESPACE, ignore=True
        ):
            raise ValueError("Refusing to reuse an existing proof resource")
    check_isolation(kube, plan)


def approved_addresses(addresses):
    if not isinstance(addresses, list):
        raise ValueError("Expected an exact pooler IPv4 list")
    values = {ipaddress.IPv4Address(value) for value in addresses}
    if not 1 <= len(values) <= 8 or any(
        not ip.is_global or ip.is_multicast for ip in values
    ):
        raise ValueError("Pooler addresses must be individual public IPv4 endpoints")
    return sorted(map(str, values))


def resolve_pooler(resolve=socket.getaddrinfo):
    return approved_addresses(
        [row[4][0] for row in resolve(HOST, 5432, socket.AF_INET, socket.SOCK_STREAM)]
    )


def build_plan(run, revision, addresses, nodes):
    namespace = namespace_for(run)
    if not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("Expected an immutable checkout revision")
    if set(nodes) != set(WORKERS):
        raise ValueError("Both physical worker snapshots are required")
    for worker, node in nodes.items():
        STORAGE["verify_node"](worker, node)
    addresses = approved_addresses(addresses)
    name = fixture_name(run)
    selector = {LABEL: run}
    obj = STORAGE["obj"]
    plan = {
        "run": run,
        "revision": revision,
        "namespace": namespace,
        "addresses": addresses,
        "setup": [
            obj(
                "networking.k8s.io/v1",
                "NetworkPolicy",
                name + "-deny",
                namespace,
                spec={
                    "podSelector": {"matchLabels": selector},
                    "policyTypes": ["Ingress", "Egress"],
                },
            ),
            obj(
                "networking.k8s.io/v1",
                "NetworkPolicy",
                name + "-egress",
                namespace,
                spec={
                    "podSelector": {"matchLabels": selector},
                    "policyTypes": ["Egress"],
                    "egress": [
                        {
                            "to": [
                                {"ipBlock": {"cidr": ip + "/32"}} for ip in addresses
                            ],
                            "ports": [{"protocol": "TCP", "port": 5432}],
                        }
                    ],
                },
            ),
            obj(
                "v1",
                "ServiceAccount",
                name,
                namespace,
                automountServiceAccountToken=False,
            ),
            obj(
                "v1",
                "ConfigMap",
                name,
                namespace,
                immutable=True,
                data={
                    PROBE.name: PROBE.read_text(),
                    "ca.crt": CA.read_text(),
                },
            ),
        ],
        "pods": [],
    }
    for worker in sorted(WORKERS):
        pod = obj(
            "v1",
            "Pod",
            f"{fixture_name(run)}-{worker[-2:]}",
            namespace,
            spec={
                "serviceAccountName": name,
                "automountServiceAccountToken": False,
                "enableServiceLinks": False,
                "restartPolicy": "Never",
                "activeDeadlineSeconds": 65,
                "terminationGracePeriodSeconds": 2,
                "imagePullSecrets": [{"name": PULL_SECRET}],
                "nodeSelector": {
                    "kubernetes.io/hostname": worker,
                    "kubernetes.io/os": "linux",
                    "kubernetes.io/arch": "amd64",
                },
                "hostAliases": [{"ip": ip, "hostnames": [HOST]} for ip in addresses],
                "securityContext": {
                    "runAsNonRoot": True,
                    "runAsUser": 1000,
                    "runAsGroup": 1000,
                    "fsGroup": 1000,
                    "seccompProfile": {"type": "RuntimeDefault"},
                },
                "containers": [
                    {
                        "name": "probe",
                        "image": IMAGE,
                        "imagePullPolicy": "Always",
                        "command": ["node", "/proof/" + PROBE.name],
                        "securityContext": {
                            "readOnlyRootFilesystem": True,
                            "allowPrivilegeEscalation": False,
                            "capabilities": {"drop": ["ALL"]},
                        },
                        "resources": {
                            "requests": {
                                "cpu": "50m",
                                "memory": "96Mi",
                                "ephemeral-storage": "8Mi",
                            },
                            "limits": {
                                "cpu": "250m",
                                "memory": "192Mi",
                                "ephemeral-storage": "16Mi",
                            },
                        },
                        "env": [
                            {"name": "CANARY_RUN", "value": run},
                            {"name": "EXPECTED_NODE", "value": worker},
                            {
                                "name": "SCHEDULED_NODE",
                                "valueFrom": {
                                    "fieldRef": {
                                        "apiVersion": "v1",
                                        "fieldPath": "spec.nodeName",
                                    }
                                },
                            },
                        ],
                        "volumeMounts": [
                            {"name": "proof", "mountPath": "/proof", "readOnly": True},
                            {
                                "name": "identity",
                                "mountPath": "/identity",
                                "readOnly": True,
                            },
                        ],
                    }
                ],
                "volumes": [
                    {"name": "proof", "configMap": {"name": name}},
                    {
                        "name": "identity",
                        "secret": {
                            "secretName": credential_name(run),
                            "defaultMode": 0o440,
                        },
                    },
                ],
            },
        )
        pod["metadata"]["labels"] = selector
        plan["pods"].append(pod)
    return plan, hashlib.sha256(EXEC["canonical"](plan)).hexdigest()


def runtime_secret(namespace, run, password):
    if namespace != namespace_for(run) or len(password) < 32 or "\0" in password:
        raise ValueError("Approved sandbox runtime credential required")
    secret = STORAGE["obj"](
        "v1",
        "Secret",
        credential_name(run),
        namespace,
        type="Opaque",
        immutable=True,
        data={"runtime": base64.b64encode(password.encode()).decode()},
    )
    return EXEC["labeled"](secret, run)


def owned_receipt(document, actual, run):
    meta, expected = actual["metadata"], document["metadata"]
    if (
        meta.get("name") != expected["name"]
        or meta.get("namespace") != expected.get("namespace")
        or meta.get("labels", {}).get(LABEL) != run
        or not meta.get("uid")
        or not meta.get("resourceVersion")
    ):
        raise ValueError("Resource does not belong to this proof")
    return meta


def cleanup(kube, namespace, run, document, receipt):
    if namespace != namespace_for(run):
        raise ValueError("Unsafe proof namespace")
    kind, name = document["kind"], receipt["name"]
    if (kind, name) not in {
        ("Pod", f"{fixture_name(run)}-{worker[-2:]}") for worker in WORKERS
    } | {
        ("Secret", credential_name(run)),
    }:
        raise ValueError("Unsafe proof cleanup target")
    meta = receipt
    if kind == "Pod":
        current = kube.get("pod", name, namespace, ignore=True)
        if current is None:
            return
        meta = owned_receipt(document, current, run)
        if meta["uid"] != receipt["uid"]:
            raise ValueError("Refusing to delete a replacement resource")
    plural = {"Pod": "pods", "Secret": "secrets"}[kind]
    kube.call(
        "delete",
        "--raw",
        f"/api/v1/namespaces/{namespace}/{plural}/{name}",
        "-f",
        "-",
        document={
            "apiVersion": "v1",
            "kind": "DeleteOptions",
            "preconditions": {
                "uid": receipt["uid"],
                "resourceVersion": meta["resourceVersion"],
            },
        },
    )


def reviewed_pod(actual, expected):
    fields = (
        "imagePullSecrets",
        "hostAliases",
        "nodeSelector",
        "serviceAccountName",
        "automountServiceAccountToken",
        "enableServiceLinks",
        "restartPolicy",
        "activeDeadlineSeconds",
        "securityContext",
    )
    if (
        any(actual.get(field) != expected[field] for field in fields)
        or any(
            actual.get(field)
            for field in (
                "hostNetwork",
                "hostPID",
                "hostIPC",
                "initContainers",
                "ephemeralContainers",
            )
        )
        or len(actual.get("containers", [])) != 1
    ):
        raise ValueError("Pod admission changed the reviewed security boundary")
    container, planned = actual["containers"][0], expected["containers"][0]
    if container.get("envFrom") or any(
        container.get(field) != planned[field]
        for field in (
            "name",
            "image",
            "imagePullPolicy",
            "command",
            "env",
            "volumeMounts",
            "securityContext",
            "resources",
        )
    ):
        raise ValueError("Pod admission changed the reviewed command or credentials")
    volumes = {volume["name"]: volume for volume in actual.get("volumes", [])}
    targets = {volume["name"]: volume for volume in expected["volumes"]}
    if set(volumes) != set(targets):
        raise ValueError("Pod admission changed the reviewed mounts")
    for name, source in (("identity", "secret"), ("proof", "configMap")):
        if set(volumes[name]) != {"name", source} or any(
            volumes[name][source].get(field) != value
            for field, value in targets[name][source].items()
        ):
            raise ValueError("Pod admission changed a reviewed mount source")


def evidence(kube, document, receipt, plan):
    namespace, run = plan["namespace"], plan["run"]
    name = receipt["name"]
    kube.call(
        "wait",
        "--for=jsonpath={.status.phase}=Succeeded",
        f"pod/{name}",
        "--namespace",
        namespace,
        "--timeout=80s",
        "--request-timeout=85s",
        timeout=90,
    )
    pod = kube.get("pod", name, namespace)
    observed = owned_receipt(document, pod, run)
    expected = document["spec"]
    worker = expected["nodeSelector"]["kubernetes.io/hostname"]
    STORAGE["verify_node"](worker, kube.get("node", worker))
    if (
        observed["uid"] != receipt["uid"]
        or pod["spec"]["nodeName"] != worker
        or observed["labels"] != document["metadata"]["labels"]
    ):
        raise ValueError("Physical placement or proof Pod identity did not verify")
    reviewed_pod(pod["spec"], expected)
    mounted = kube.get("configmap", fixture_name(run), namespace)
    if (
        mounted.get("immutable") is not True
        or mounted["data"] != plan["setup"][-1]["data"]
    ):
        raise ValueError("Protected proof mount did not verify")
    (stat,) = pod["status"]["containerStatuses"]
    if (
        pod["status"]["phase"] != "Succeeded"
        or stat["state"]["terminated"]["exitCode"] != 0
        or stat["imageID"].rsplit("@", 1)[-1] != IMAGE.rsplit("@", 1)[-1]
    ):
        raise ValueError("Pinned proof container did not succeed")
    result = json.loads(
        kube.call(
            "logs",
            name,
            "--namespace",
            namespace,
            "--container",
            "probe",
            "--limit-bytes=1024",
        )
    )
    flags = ("tlsVerified", "wrongHostDenied", "wrongCaDenied", "runtimeOnly")
    if (
        set(result) != {"run", "worker", "connectMs", "maxRoleSessions", *flags}
        or result["run"] != run
        or result["worker"] != worker
        or result["maxRoleSessions"] != 4
        or type(result["connectMs"]) is not int
        or not 0 < result["connectMs"] <= 7500
        or any(result[key] is not True for key in flags)
    ):
        raise ValueError("Read-only proof did not produce accepted aggregate evidence")
    return {
        "worker": worker,
        "connectMs": result["connectMs"],
        "maxRoleSessions": 4,
        **{field: True for field in flags},
    }


def execute(kube, plan, digest, reviewed_digest, password):
    EXEC["require_reviewed_digest"](digest, reviewed_digest)
    namespace, run = plan["namespace"], plan["run"]
    check_fresh(kube, plan)
    staged = []
    results = []
    policies = {}
    try:
        for entry in plan["setup"]:
            kube.create(entry, dry_run=True)
            receipt = kube.create(EXEC["labeled"](entry, run))
            if entry["kind"] == "NetworkPolicy":
                owned_receipt(entry, receipt, run)
                if entry["spec"] != receipt["spec"]:
                    raise ValueError("Isolation policy differs from the reviewed spec")
                policies[entry["metadata"]["name"]] = receipt
        check_isolation(kube, plan, policies)
        secret = runtime_secret(namespace, run, password)
        preview = kube.create(secret, dry_run=True)
        if (
            preview.get("immutable") is not True
            or preview.get("data") != secret["data"]
        ):
            raise ValueError("Admission changed the reviewed runtime-only credential")
        created = kube.create(secret)
        staged.append((secret, owned_receipt(secret, created, run)))
        if (
            created.get("immutable") is not True
            or created.get("data") != secret["data"]
        ):
            raise ValueError(
                "Stored credential differs from the reviewed runtime-only Secret"
            )
        # Keep the sessions sequential and below the configured role cap.
        for pod in plan["pods"]:
            check_isolation(kube, plan, policies)
            preview = kube.create(pod, dry_run=True)
            if preview["metadata"]["labels"] != pod["metadata"]["labels"]:
                raise ValueError("Admission changed the reviewed Pod selectors")
            reviewed_pod(preview["spec"], pod["spec"])
            receipt = owned_receipt(pod, kube.create(pod), run)
            staged.append((pod, receipt))
            results.append(evidence(kube, pod, receipt, plan))
        check_isolation(kube, plan, policies)
        return {"readOnly": True, "workers": results}
    finally:
        failures = []
        for resource, receipt in reversed(staged):
            try:
                cleanup(kube, namespace, run, resource, receipt)
            except (
                ValueError,
                RuntimeError,
                OSError,
                KeyError,
                subprocess.SubprocessError,
            ):
                failures.append(receipt["name"])
        if failures:
            raise RuntimeError(
                "Protected canary cleanup requires operator reconciliation"
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("plan", "apply"))
    for field in ("run", "revision", "kubeconfig", "kubectl"):
        parser.add_argument("--" + field, required=True)
    parser.add_argument("--reviewed-digest", default="")
    parser.add_argument("--reviewed-addresses", default="")
    args = parser.parse_args()
    try:
        namespace = namespace_for(args.run)
        password = os.environ.pop(PASSWORD, "")
        if args.operation == "apply":
            runtime_secret(namespace, args.run, password)
        kube = Kube(args.kubectl, args.kubeconfig)
        live_addresses = resolve_pooler()
        if (
            args.operation == "apply"
            and approved_addresses(json.loads(args.reviewed_addresses))
            != live_addresses
        ):
            raise ValueError("Reviewed pooler IPv4 addresses have changed")
        nodes = {worker: kube.get("node", worker) for worker in WORKERS}
        plan, digest = build_plan(args.run, args.revision, live_addresses, nodes)
        if args.operation == "apply":
            EXEC["require_reviewed_digest"](digest, args.reviewed_digest)
        check_fresh(kube, plan)
        if args.operation == "plan":
            result = {
                "digest": digest,
                "poolerAddresses": plan["addresses"],
                "workerCount": len(WORKERS),
                "scope": "sandbox Gemini runtime only",
                "readOnly": True,
            }
        else:
            result = execute(kube, plan, digest, args.reviewed_digest, password)
        print(json.dumps(result))
        return 0
    except (
        ValueError,
        RuntimeError,
        OSError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ):
        print(
            "Protected database proof failed. Review run-scoped cleanup before retrying."
        )
        return 1


if __name__ == "__main__":

    def stop(_signum, _frame):
        raise SystemExit("Protected database proof interrupted")

    signal.signal(signal.SIGTERM, stop)
    raise SystemExit(main())
