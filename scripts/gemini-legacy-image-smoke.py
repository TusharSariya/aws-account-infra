#!/usr/bin/env python3
"""Plan or execute isolated kubelet and runtime smoke tests for legacy Studio."""

import argparse
import copy
import hashlib
import json
import re
import runpy
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STORAGE = runpy.run_path(str(ROOT / "gemini-physical-storage-execution.py"))
CANARY = STORAGE["CANARY"]
NAMESPACE = CANARY["NAMESPACE"]
RUN_LABEL = CANARY["RUN_LABEL"]
PROBE = ROOT / "gemini-legacy-image-smoke.cjs"
CONTROL_PLANE = "talos-cp-01"
CONTROL_ROLE = "node-role.kubernetes.io/control-plane"
SOURCE = "bf3c3c630bcd3c6beba4419d542c288884fd9ffc"
PUBLICATION = "51256636514"
PACKAGE = "ghcr.io/tusharsariya/gemini-studio@sha256:"
IMAGES = {
    "sync": PACKAGE
    + "a2abb05f4b8dca62ddda23e2a612477337f4d0379db5517a517898fa230dbbcf",
    "compression": PACKAGE
    + "62d3a2a94f469801f299fd7c586a42b6f7a6ca1d9adf8990751bbf88106d24dd",
    "monitor": CANARY["PINNED_IMAGE"],
}
NODE_ROLES = {
    **{worker: ("sync", "compression") for worker in CANARY["WORKERS"]},
    CONTROL_PLANE: ("monitor",),
}
DEFAULT_TOLERATIONS = [
    {
        "key": "node.kubernetes.io/" + key,
        "operator": "Exists",
        "effect": "NoExecute",
        "tolerationSeconds": 300,
    }
    for key in ("not-ready", "unreachable")
]
RESOURCE_ENDPOINTS = {
    "ServiceAccount": "serviceaccounts",
    "NetworkPolicy": "networkpolicies",
    "Pod": "pods",
}


def fixture_name(run):
    return "gemini-role-smoke-" + run[:16]


def resources(run):
    name = fixture_name(run)
    obj = CANARY["obj"]
    setup = [
        obj(
            "v1", "ServiceAccount", name, NAMESPACE, automountServiceAccountToken=False
        ),
        obj(
            "networking.k8s.io/v1",
            "NetworkPolicy",
            name + "-deny",
            NAMESPACE,
            spec={
                "podSelector": {"matchLabels": {RUN_LABEL: run}},
                "policyTypes": ["Ingress", "Egress"],
            },
        ),
    ]
    program = PROBE.read_text()
    pods = []
    for node, roles in NODE_ROLES.items():
        for role in roles:
            pod = CANARY["smoke_pod"](NAMESPACE, run, IMAGES[role], node)
            pod["metadata"]["name"] = f"{name}-{node.removeprefix('talos-')}-{role}"
            pod["spec"]["serviceAccountName"] = name
            pod["spec"]["containers"][0]["command"] = ["node", "-e", program, role]
            pod["spec"]["containers"][0]["workingDir"] = "/app"
            if node == CONTROL_PLANE:
                pod["spec"]["nodeSelector"][CONTROL_ROLE] = ""
                pod["spec"]["tolerations"] = [
                    {"key": CONTROL_ROLE, "operator": "Exists", "effect": "NoSchedule"}
                ]
            pods.append(pod)
    for item in setup:
        item["metadata"]["labels"] = {RUN_LABEL: run}
    return setup, pods


def node_identity(node, actual):
    if node != CONTROL_PLANE:
        CANARY["verify_node"](node, actual)
    else:
        metadata, status = actual["metadata"], actual["status"]
        info = status["nodeInfo"]
        conditions = {c["type"]: c["status"] for c in status["conditions"]}
        if (
            metadata["name"] != CONTROL_PLANE
            or metadata["labels"].get(CONTROL_ROLE) != ""
            or actual["spec"].get("unschedulable")
            or info["architecture"] != "amd64"
            or info["operatingSystem"] != "linux"
            or conditions.get("Ready") != "True"
            or any(
                conditions.get(key) != "False"
                for key in ("MemoryPressure", "DiskPressure", "PIDPressure")
            )
        ):
            raise ValueError("The control-plane monitor placement did not verify")
    uid = actual["metadata"]["uid"]
    system = actual["status"]["nodeInfo"]["systemUUID"].lower()
    if not uid or not system:
        raise ValueError("Node identity missing")
    return {"uid": uid, "systemUUID": system}


def review(kube, run, revision):
    if not CANARY["RUN"].fullmatch(run) or not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("Require an immutable revision and fresh run identifier")
    setup, pods = resources(run)
    nodes = {node: node_identity(node, kube.get("node", node)) for node in NODE_ROLES}
    for item in [*setup, *pods]:
        if kube.get(item["kind"], item["metadata"]["name"], NAMESPACE, ignore=True):
            raise ValueError("Refusing to reuse an existing smoke resource")
    if kube.list("pods", NAMESPACE, selector=f"{RUN_LABEL}={run}"):
        raise ValueError("Refusing an existing Pod with the smoke run label")
    STORAGE["check_isolation"](kube, NAMESPACE, (), smoke=pods)
    plan = {
        "revision": revision,
        "run": run,
        "source": SOURCE,
        "publication": PUBLICATION,
        "nodes": nodes,
        "setup": setup,
        "pods": pods,
    }
    return plan, hashlib.sha256(STORAGE["canonical"](plan)).hexdigest()


def inspected_pod(actual, expected):
    pod = copy.deepcopy(actual)
    metadata, spec = pod["metadata"], pod["spec"]
    if metadata.get("ownerReferences") or metadata.get("finalizers"):
        raise ValueError("Smoke Pod has unexpected ownership")
    # API defaults permit only these finite unreachable/not-ready tolerations.
    tolerations = spec.pop("tolerations", [])
    for default in DEFAULT_TOLERATIONS:
        if default in tolerations:
            tolerations.remove(default)
    if tolerations != expected["spec"].get("tolerations", []):
        raise ValueError("Smoke Pod has unexpected tolerations")
    if "tolerations" in expected["spec"]:
        spec["tolerations"] = tolerations
    if any(
        spec.get(key) for key in ("hostAliases", "runtimeClassName", "resourceClaims")
    ):
        raise ValueError("Smoke Pod has unexpected runtime settings")
    if spec["containers"][0].get("ports") or spec["containers"][0].get("lifecycle"):
        raise ValueError("Smoke Pod has unexpected runtime hooks")
    CANARY["verify_smoke_spec"](pod, expected)
    return pod


def verified_setup(actual, expected):
    meta = actual["metadata"]
    if any(meta.get(key) != value for key, value in expected["metadata"].items()):
        raise ValueError("Smoke boundary metadata changed")
    if meta.get("ownerReferences") or meta.get("finalizers"):
        raise ValueError("Smoke boundary received unexpected ownership")
    if expected["kind"] == "ServiceAccount":
        if actual.get("automountServiceAccountToken") is not False or any(
            actual.get(key) for key in ("imagePullSecrets", "secrets")
        ):
            raise ValueError("Smoke ServiceAccount admission changed")
    elif actual["spec"] != expected["spec"]:
        raise ValueError("Smoke deny policy admission changed")


def clean_resource(kube, run, kind, name, uid):
    # Prefer the post-status-update resourceVersion of the same created UID.
    for attempt in range(3):
        obj = kube.get(kind, name, NAMESPACE, ignore=True)
        if not obj:
            return
        meta = obj["metadata"]
        if (
            kind not in RESOURCE_ENDPOINTS
            or not name.startswith(fixture_name(run))
            or meta["name"] != name
            or meta["namespace"] != NAMESPACE
            or meta.get("labels", {}).get(RUN_LABEL) != run
            or not uid
            or meta.get("uid") != uid
            or not meta.get("resourceVersion")
        ):
            raise ValueError("Smoke cleanup ownership changed")
        group = "/apis/networking.k8s.io/v1" if kind == "NetworkPolicy" else "/api/v1"
        path = f"{group}/namespaces/{NAMESPACE}/{RESOURCE_ENDPOINTS[kind]}/{name}"
        try:
            kube.call(
                "delete",
                "--raw",
                path,
                "-f",
                "-",
                document={
                    "apiVersion": "v1",
                    "kind": "DeleteOptions",
                    "preconditions": {
                        "uid": uid,
                        "resourceVersion": meta["resourceVersion"],
                    },
                },
            )
            if kind == "Pod":
                kube.call(
                    "wait",
                    "--for=delete",
                    "pod/" + name,
                    "--namespace",
                    NAMESPACE,
                    "--timeout=25s",
                    "--request-timeout=30s",
                    timeout=35,
                )
            return
        except RuntimeError:
            if attempt == 2:
                raise


def execute(kube, plan, digest, expected):
    STORAGE["require_reviewed_digest"](digest, expected)
    run = plan["run"]
    created = []
    policies = {}

    def check_isolation():
        STORAGE["check_isolation"](kube, NAMESPACE, (), policies, smoke=plan["pods"])

    def create(item, verify):
        verify(kube.create(item, dry_run=True), item)
        actual = kube.create(item)
        name = item["metadata"]["name"]
        created.append((item["kind"], name, actual["metadata"]["uid"]))
        verify(actual, item)
        return actual

    check_isolation()
    try:
        for item in plan["setup"]:
            actual = create(item, verified_setup)
            if item["kind"] == "NetworkPolicy":
                policies[item["metadata"]["name"]] = actual
        results = []
        workloads = []
        for pod in plan["pods"]:
            check_isolation()
            actual = create(pod, inspected_pod)
            workloads.append((pod, actual["metadata"]["uid"]))
        for pod, uid in workloads:
            name = pod["metadata"]["name"]
            node = pod["spec"]["nodeSelector"]["kubernetes.io/hostname"]
            done = inspected_pod(kube.completed_smoke(NAMESPACE, name), pod)
            if node_identity(node, kube.get("node", node)) != plan["nodes"][node]:
                raise ValueError("Physical node identity changed during smoke")
            CANARY["verify_completed_smoke"](done, pod, uid, node)
            results.append(
                {
                    "node": node,
                    "role": pod["spec"]["containers"][0]["command"][-1],
                    "image": pod["spec"]["containers"][0]["image"],
                }
            )
        check_isolation()
        return {
            "digest": digest,
            "revision": plan["revision"],
            "publication": PUBLICATION,
            "source": SOURCE,
            "verified": results,
        }
    finally:
        # Keep the deny policy until every Pod from this run is gone.
        for kind, name, uid in reversed(created):
            clean_resource(kube, run, kind, name, uid)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("plan", "apply"))
    parser.add_argument("--run", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--kubeconfig", required=True)
    parser.add_argument("--kubectl", required=True)
    parser.add_argument("--reviewed-digest", default="")
    args = parser.parse_args()
    try:
        kube = STORAGE["Kube"](args.kubectl, args.kubeconfig)
        plan, digest = review(kube, args.run, args.revision)
        if args.operation == "apply":
            result = execute(kube, plan, digest, args.reviewed_digest)
        else:
            result = {
                "digest": digest,
                "revision": plan["revision"],
                "publication": PUBLICATION,
                "source": SOURCE,
                "images": IMAGES,
                "placements": NODE_ROLES,
                "pullSecretReference": CANARY["PULL_SECRET"],
            }
        print(json.dumps(result))
    except (
        KeyError,
        OSError,
        RuntimeError,
        TypeError,
        ValueError,
        subprocess.SubprocessError,
    ):
        print(
            "Protected Studio image smoke failed. Review the isolated run before retrying."
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
