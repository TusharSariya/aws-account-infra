#!/usr/bin/env python3
"""Plan or execute isolated kubelet and runtime smoke tests for legacy Studio."""

import argparse
import copy
import hashlib
import json
import re
import runpy
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STORAGE = runpy.run_path(str(ROOT / "gemini-physical-storage-execution.py"))
CANARY = STORAGE["CANARY"]
NAMESPACE = CANARY["NAMESPACE"]
RUN_LABEL = CANARY["RUN_LABEL"]
POD_DEADLINE_SECONDS = 300
COHORT_WAIT_SECONDS = POD_DEADLINE_SECONDS + 15
PROBE_PHASES = (
    "setup",
    "signing helper",
    "MEGAcmd executable",
    "codec executables",
    "loopback listener",
    "readiness",
    "local protocol",
    "shutdown",
    "child killed",
    "monitor missing identity",
)
PROBE = ROOT / "gemini-legacy-image-smoke.cjs"
CONTROL_PLANE = "talos-cp-01"
CONTROL_ROLE = "node-role.kubernetes.io/control-plane"
SOURCE = "632b4952cd07e91a02b83c2dab418fcf92bce1f2"
PUBLICATION = "51442878164"
PACKAGE = "ghcr.io/tusharsariya/gemini-studio@sha256:"
IMAGES = {
    "sync": PACKAGE
    + "9910a68b67481c05d848528312bc50fb9f43a144711823578f587702c9099cda",
    "compression": PACKAGE
    + "4364895737d2e32ea3479e90ea90d7d9bbf3f40fc1fc36ae99ac5156c19576a2",
    "monitor": PACKAGE
    + "b5cd720f15ceb62a07e687332316e26c9e392187025c67daa3fe79342a4222dd",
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
            pod["spec"]["activeDeadlineSeconds"] = POD_DEADLINE_SECONDS
            container = pod["spec"]["containers"][0]
            container["command"] = ["node", "-e", program, role]
            container["workingDir"] = "/app"
            container["terminationMessagePolicy"] = "FallbackToLogsOnError"
            if role in {"sync", "monitor"}:
                container["resources"]["limits"]["cpu"] = "500m"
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


class SmokeFailed(RuntimeError):
    """An allowlisted diagnostic from the isolated Pod cohort."""


def failure_phase(pod):
    status = pod.get("status", {})
    if status.get("reason") == "DeadlineExceeded":
        return "Pod deadline exceeded"
    containers = status.get("containerStatuses", [])
    if len(containers) == 1:
        state = containers[0].get("state", {})
        termination = state.get("terminated", {})
        if termination.get("reason") == "OOMKilled":
            return "container memory limit exceeded"
        for phase in PROBE_PHASES:
            if (
                termination.get("message", "").strip()
                == f"Studio image smoke failed at {phase}"
            ):
                return phase
        if state.get("waiting", {}).get("reason") in {
            "ImagePullBackOff",
            "ErrImagePull",
        }:
            return "image pull did not complete"
    if status.get("phase") == "Failed":
        return "container failed without an approved diagnostic"
    return "did not reach a terminal state"


def wait_for_cohort(kube, run, workloads):
    names = {pod["metadata"]["name"]: uid for pod, uid in workloads}
    deadline = time.monotonic() + COHORT_WAIT_SECONDS
    while True:
        pods = kube.list("pods", NAMESPACE, selector=f"{RUN_LABEL}={run}")
        observed = {pod["metadata"]["name"]: pod["metadata"]["uid"] for pod in pods}
        if len(pods) != len(names) or observed != names:
            raise ValueError("Smoke Pod membership or identity changed")
        results = {pod["metadata"]["name"]: pod for pod in pods}
        phases = {pod.get("status", {}).get("phase") for pod in pods}
        if phases == {"Succeeded"}:
            return results
        if phases <= {"Succeeded", "Failed"} or time.monotonic() >= deadline:
            failures = [
                f"{name}: {failure_phase(results[name])}"
                for name in sorted(names)
                if results[name].get("status", {}).get("phase") != "Succeeded"
            ]
            raise SmokeFailed(
                "Protected Studio image smoke failed. " + "; ".join(failures)
            )
        time.sleep(2)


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
        completed = wait_for_cohort(kube, run, workloads)
        for pod, uid in workloads:
            name = pod["metadata"]["name"]
            node = pod["spec"]["nodeSelector"]["kubernetes.io/hostname"]
            done = inspected_pod(completed[name], pod)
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
            }
        print(json.dumps(result))
    except SmokeFailed as error:
        print(error)
        return 1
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
