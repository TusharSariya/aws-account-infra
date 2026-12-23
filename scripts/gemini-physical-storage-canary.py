#!/usr/bin/env python3
"""Render protected-runner canary fixtures or verify their offline evidence."""

import argparse
import ipaddress
import json
from pathlib import Path
import re
import sys

# Resolve the checked-in worker identity contract without initializing a client.
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "controllers/homelab-capacity/src"))
from homelab_capacity.config import INVENTORY

PROBE = Path(__file__).with_name("gemini-physical-storage-probe.cjs")
WORKERS = {entry["node"]: entry for entry in INVENTORY.values()}
PINNED_IMAGE = (
    "ghcr.io/tusharsariya/gemini-studio@"
    "sha256:3f56148eb8d3e8856322d177c1e537d00a407aa59403498e14bb0e19e8578d90"
)
RUN = re.compile(r"[a-f0-9]{32}")
APP = "gemini-storage-canary"
NAMESPACE = "homelab-services"
PULL_SECRET = "gemini-ghcr"
RUN_LABEL = "homelab.tfdraw.dev/canary-run"
ENDPOINTS = (
    "rolesanywhere.us-east-1.amazonaws.com",
    "s3.us-east-1.amazonaws.com",
    "homelab-gemini-active-992382747916-us-east-1-an.s3.us-east-1.amazonaws.com",
)
RESULT_FLAGS = (
    "exactVersion",
    "integrity",
    "freshSession",
    "listDenied",
    "outsidePrefixRefused",
)


def inputs(run, image):
    if not RUN.fullmatch(run) or image != PINNED_IMAGE:
        raise ValueError(
            "Supply a fresh 32-character run identifier and pinned private web image"
        )
    return NAMESPACE


def fixture_name(run):
    return f"{APP}-{run[:16]}"


def credential_name(run):
    return fixture_name(run) + "-web"


def endpoint_aliases(endpoints):
    if set(endpoints) != set(ENDPOINTS):
        raise ValueError("All and only the exact canary endpoint names are required")
    aliases = {}
    for host in ENDPOINTS:
        addresses = {ipaddress.IPv4Address(ip) for ip in endpoints[host]}
        if not 1 <= len(addresses) <= 16 or any(
            not ip.is_global or ip.is_multicast for ip in addresses
        ):
            raise ValueError("Canary endpoint requires individual public IPv4 records")
        for ip in addresses:
            aliases.setdefault(str(ip), []).append(host)
    return [{"ip": ip, "hostnames": aliases[ip]} for ip in sorted(aliases)]


def obj(api, kind, name, namespace=None, **fields):
    meta = {"name": name}
    if namespace is not None:
        meta["namespace"] = namespace
    return {"apiVersion": api, "kind": kind, "metadata": meta, **fields}


def job_name(run, worker):
    return fixture_name(run) + "-" + worker.rsplit("-", 1)[-1]


RUNTIME_SMOKE = r"""try {
  require("node:module").createRequire("/app/package.json")("@aws-sdk/client-s3");
  const version = require("node:child_process").execFileSync(
    "/usr/local/bin/aws_signing_helper", ["version"],
    { encoding: "utf8", timeout: 3000, maxBuffer: 1024, env: { PATH: "/usr/bin:/bin", HOME: "/tmp" } }
  );
  if (!/\b1\.8\.5\b/.test(version)) process.exitCode = 1;
} catch {
  process.exitCode = 1;
}"""


def smoke_pod(namespace, run, image, worker):
    pod = obj(
        "v1",
        "Pod",
        job_name(run, worker) + "-pull",
        namespace,
        spec={
            "serviceAccountName": fixture_name(run),
            "automountServiceAccountToken": False,
            "enableServiceLinks": False,
            "restartPolicy": "Never",
            "activeDeadlineSeconds": 100,
            "terminationGracePeriodSeconds": 5,
            "nodeSelector": {
                "kubernetes.io/hostname": worker,
                "kubernetes.io/os": "linux",
                "kubernetes.io/arch": "amd64",
            },
            "imagePullSecrets": [{"name": PULL_SECRET}],
            "securityContext": {
                "runAsNonRoot": True, "runAsUser": 1000, "runAsGroup": 1000,
                "seccompProfile": {"type": "RuntimeDefault"},
            },
            "containers": [{
                "name": "runtime-smoke",
                "image": image,
                "imagePullPolicy": "Always",
                "command": ["node", "-e", RUNTIME_SMOKE],
                "resources": {
                    "requests": {"cpu": "50m", "memory": "96Mi", "ephemeral-storage": "8Mi"},
                    "limits": {"cpu": "250m", "memory": "192Mi", "ephemeral-storage": "32Mi"},
                },
                "securityContext": {
                    "allowPrivilegeEscalation": False,
                    "readOnlyRootFilesystem": True,
                    "capabilities": {"drop": ["ALL"]},
                },
            }],
        },
    )
    pod["metadata"]["labels"] = {RUN_LABEL: run}
    return pod


def verify_smoke_spec(actual, expected):
    spec = actual["spec"]
    wanted = expected["spec"]
    if any(
        actual["metadata"].get(key) != expected["metadata"][key]
        for key in ("name", "namespace", "labels")
    ) or any(
        spec.get(key) != value for key, value in wanted.items() if key != "containers"
    ):
        raise ValueError("Image smoke Pod placement or isolation changed")
    if (
        spec.get("hostNetwork") or spec.get("hostPID") or spec.get("hostIPC")
        or spec.get("volumes") or spec.get("initContainers") or spec.get("ephemeralContainers")
        or len(spec["containers"]) != 1
    ):
        raise ValueError("Unexpected image smoke Pod configuration")
    container = spec["containers"][0]
    if (
        any(container.get(key) != value for key, value in wanted["containers"][0].items())
        or any(container.get(key) for key in ("args", "env", "envFrom", "volumeMounts", "volumeDevices"))
    ):
        raise ValueError("Image smoke container differs from reviewed fixture")


def verify_smoke(actual, expected, created_uid, worker, node):
    verify_node(worker, node)
    verify_completed_smoke(actual, expected, created_uid, worker)


def verify_completed_smoke(actual, expected, created_uid, worker):
    verify_smoke_spec(actual, expected)
    digest = expected["spec"]["containers"][0]["image"].rsplit("@", 1)[1]
    status = actual["status"]
    containers = status.get("containerStatuses", [])
    if (
        not created_uid or actual["metadata"].get("uid") != created_uid
        or actual["spec"].get("nodeName") != worker
        or status.get("phase") != "Succeeded" or len(containers) != 1
        or containers[0].get("name") != "runtime-smoke"
        or containers[0].get("imageID", "").rsplit("@", 1)[-1] != digest
        or containers[0].get("restartCount") != 0
        or containers[0].get("state", {}).get("terminated", {}).get("exitCode") != 0
    ):
        raise ValueError("Kubelet image pull and runtime smoke did not verify")


def job(namespace, run, image, worker, aliases):
    selector = {RUN_LABEL: run}
    pod = {
        "serviceAccountName": fixture_name(run),
        "hostAliases": aliases,
        "automountServiceAccountToken": False,
        "restartPolicy": "Never",
        "enableServiceLinks": False,
        "nodeSelector": {
            "kubernetes.io/hostname": worker,
            "kubernetes.io/os": "linux",
            "kubernetes.io/arch": "amd64",
        },
        "terminationGracePeriodSeconds": 5,
        "imagePullSecrets": [{"name": PULL_SECRET}],
        "securityContext": {
            "runAsNonRoot": True,
            "runAsUser": 1000,
            "runAsGroup": 1000,
            "fsGroup": 1000,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "containers": [
            {
                "name": "canary",
                "image": image,
                "imagePullPolicy": "Always",
                "command": ["node", "/canary/gemini-physical-storage-probe.cjs"],
                "resources": {
                    "requests": {
                        "cpu": "50m",
                        "memory": "96Mi",
                        "ephemeral-storage": "8Mi",
                    },
                    "limits": {
                        "cpu": "500m",
                        "memory": "192Mi",
                        "ephemeral-storage": "32Mi",
                    },
                },
                "securityContext": {
                    "allowPrivilegeEscalation": False,
                    "readOnlyRootFilesystem": True,
                    "capabilities": {"drop": ["ALL"]},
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
                    {
                        "name": "CANARY_BUCKET",
                        "valueFrom": {
                            "secretKeyRef": {"name": credential_name(run), "key": "bucket"}
                        },
                    },
                    {"name": "AWS_EC2_METADATA_DISABLED", "value": "true"},
                    {"name": "HOME", "value": "/tmp"},
                ],
                "volumeMounts": [
                    {"name": "probe", "mountPath": "/canary", "readOnly": True},
                    {"name": "objects", "mountPath": "/objects", "readOnly": True},
                    {"name": "tmp", "mountPath": "/tmp"},
                ],
            }
        ],
        "volumes": [
            {"name": "probe", "configMap": {"name": fixture_name(run)}},
            {
                "name": "objects",
                "secret": {
                    "secretName": credential_name(run),
                    "defaultMode": 0o440,
                    "items": [
                        {"key": name, "path": name}
                        for name in ("config", "tls.crt", "tls.key")
                    ],
                },
            },
            {"name": "tmp", "emptyDir": {"sizeLimit": "8Mi"}},
        ],
    }
    return obj(
        "batch/v1",
        "Job",
        job_name(run, worker),
        namespace,
        spec={
            "activeDeadlineSeconds": 100,
            "backoffLimit": 0,
            "parallelism": 1,
            "completions": 1,
            "template": {"metadata": {"labels": selector}, "spec": pod},
        },
    )


def render(run, image, endpoints, phase, nodes=None):
    namespace = inputs(run, image)
    aliases = endpoint_aliases(endpoints)
    if phase in ("jobs", "smoke"):
        if not nodes or set(nodes) != set(WORKERS):
            raise ValueError("Preflight requires both worker snapshots")
        for worker in WORKERS:
            verify_node(worker, nodes[worker])
        return {
            "apiVersion": "v1",
            "kind": "List",
            "items": [
                job(namespace, run, image, worker, aliases) if phase == "jobs"
                else smoke_pod(namespace, run, image, worker)
                for worker in WORKERS
            ],
        }
    selector = {"matchLabels": {RUN_LABEL: run}}
    deny = obj(
        "networking.k8s.io/v1",
        "NetworkPolicy",
        fixture_name(run) + "-deny",
        namespace,
        spec={
            "podSelector": selector,
            "policyTypes": ["Ingress", "Egress"],
        },
    )
    allow = obj(
        "networking.k8s.io/v1",
        "NetworkPolicy",
        fixture_name(run) + "-egress",
        namespace,
        spec={
            "podSelector": selector,
            "policyTypes": ["Egress"],
            "egress": [
                {
                    "to": [
                        {"ipBlock": {"cidr": alias["ip"] + "/32"}} for alias in aliases
                    ],
                    "ports": [{"protocol": "TCP", "port": 443}],
                },
            ],
        },
    )
    sa = obj("v1", "ServiceAccount", fixture_name(run), namespace, automountServiceAccountToken=False)
    code = obj(
        "v1",
        "ConfigMap",
        fixture_name(run),
        namespace,
        immutable=True,
        data={PROBE.name: PROBE.read_text()},
    )
    return {
        "apiVersion": "v1",
        "kind": "List",
        "items": [
            deny,
            allow,
            sa,
            code,
        ],
    }


def verify_node(worker, node):
    identity = WORKERS[worker]
    node_status = node["status"]
    conditions = {c["type"]: c["status"] for c in node_status["conditions"]}
    if (
        node["metadata"]["name"] != worker
        or node["metadata"]["uid"] != identity["node_uid"]
        or node_status["nodeInfo"]["systemUUID"].lower()
        != identity["system_uuid"].lower()
        or node_status["nodeInfo"].get("architecture") != "amd64"
        or node_status["nodeInfo"].get("operatingSystem") != "linux"
        or node["spec"].get("unschedulable")
        or conditions.get("Ready") != "True"
        or any(
            conditions.get(c) != "False"
            for c in ("MemoryPressure", "DiskPressure", "PIDPressure")
        )
    ):
        raise ValueError("Retained worker identity or readiness did not verify")


def verify_pod_configuration(actual, expected):
    fields = ("serviceAccountName", "automountServiceAccountToken", "enableServiceLinks",
              "hostAliases", "imagePullSecrets", "nodeSelector")
    if any(actual.get(field) != expected[field] for field in fields):
        raise ValueError("Protected fixture placement, egress, or workload identity did not verify")
    if len(actual["containers"]) != 1 or actual.get("initContainers") or actual.get("ephemeralContainers"):
        raise ValueError("Unexpected containers in protected fixture")
    container = actual["containers"][0]
    wanted = expected["containers"][0]
    fields = ("name", "image", "imagePullPolicy", "command", "env", "volumeMounts", "securityContext")
    if container.get("envFrom") or any(container.get(field) != wanted[field] for field in fields):
        raise ValueError("Protected fixture command or credentials did not verify")
    volumes = {entry["name"]: entry for entry in actual["volumes"]}
    if len(actual["volumes"]) != 3 or set(volumes) != {"probe", "objects", "tmp"}:
        raise ValueError("Unexpected volumes in protected fixture")
    for volume in expected["volumes"]:
        observed = volumes[volume["name"]]
        if set(observed) != set(volume):
            raise ValueError("Unexpected volume source in protected fixture")
        for source in set(volume) - {"name"}:
            if any(observed[source].get(key) != value for key, value in volume[source].items()):
                raise ValueError("Protected fixture volume source did not verify")


def verify(run, image, evidence, endpoints):
    namespace = inputs(run, image)
    if set(evidence) != set(WORKERS):
        raise ValueError("Evidence requires both retained workers")
    aliases = endpoint_aliases(endpoints)
    digest = image.split("@", 1)[1]
    for worker in WORKERS:
        packet = evidence[worker]
        node, fixture, pod, result = (
            packet[key] for key in ("node", "job", "pod", "result")
        )
        verify_node(worker, node)
        metadata, owner = pod["metadata"], fixture["metadata"]
        actual_job = fixture["spec"]["template"]
        expected_job = job(namespace, run, image, worker, aliases)["spec"]["template"]
        mounted_probe = packet["probe"]
        if (
            mounted_probe["metadata"]["name"] != fixture_name(run)
            or mounted_probe["metadata"]["namespace"] != namespace
            or mounted_probe.get("immutable") is not True
            or mounted_probe["data"] != {PROBE.name: PROBE.read_text()}
        ):
            raise ValueError("Protected fixture code did not verify")
        for spec in (actual_job["spec"], pod["spec"]):
            verify_pod_configuration(spec, expected_job["spec"])
        if (
            owner["name"] != job_name(run, worker)
            or owner["namespace"] != namespace
            or not owner.get("uid")
            or not any(
                c.get("type") == "Complete" and c.get("status") == "True"
                for c in fixture["status"].get("conditions", [])
            )
            or not set(expected_job["metadata"]["labels"].items())
            <= set(actual_job["metadata"]["labels"].items())
            or metadata["namespace"] != namespace
            or not any(
                ref.get("kind") == "Job"
                and ref.get("controller") is True
                and ref.get("uid") == owner["uid"]
                for ref in metadata.get("ownerReferences", [])
            )
            or pod["spec"]["nodeName"] != worker
            or not expected_job["metadata"]["labels"].items() <= metadata["labels"].items()
            or pod["status"]["phase"] != "Succeeded"
        ):
            raise ValueError("Protected fixture placement or completion did not verify")
        containers = pod["status"]["containerStatuses"]
        if (
            len(containers) != 1
            or containers[0]["name"] != "canary"
            or containers[0]["imageID"].rsplit("@", 1)[-1] != digest
            or pod["spec"]["containers"][0]["image"] != image
            or containers[0]["state"]["terminated"]["exitCode"] != 0
        ):
            raise ValueError("Pinned canary execution did not verify")
        if (
            set(result) != {"run", "worker", *RESULT_FLAGS}
            or result["run"] != run
            or result["worker"] != worker
            or any(result.get(flag) is not True for flag in RESULT_FLAGS)
        ):
            raise ValueError("Canary did not produce complete aggregate evidence")
    return {
        "verifiedWorkerCount": len(WORKERS),
        "versionIntegrityAndFreshSessions": True,
        "scopeProbesRefused": True,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("render", "verify"):
        p = sub.add_parser(name)
        p.add_argument("--run", required=True)
        p.add_argument("--image", required=True)
        p.add_argument("--endpoints", required=True, type=Path)
    sub.choices["render"].add_argument(
        "--phase", choices=("setup", "smoke", "jobs"), required=True
    )
    sub.choices["render"].add_argument("--workers", type=Path)
    sub.choices["verify"].add_argument("--evidence", type=Path, required=True)
    args = parser.parse_args()
    try:
        endpoints = json.loads(args.endpoints.read_text())
        if args.command == "render":
            result = render(
                args.run,
                args.image,
                endpoints,
                args.phase,
                json.loads(args.workers.read_text()) if args.workers else None,
            )
        else:
            result = verify(args.run, args.image, json.loads(args.evidence.read_text()), endpoints)
    except (ValueError, AttributeError, TypeError, OSError, KeyError, IndexError):
        print("Invalid or incomplete physical storage canary input.", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
