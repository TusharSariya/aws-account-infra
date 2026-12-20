"""Read-only scheduling check for the main control plane (also used at install)."""

import json
import math
import subprocess
from decimal import Decimal


def quantity(value, cpu):
    units = {"m": ".001", "Ki": 1024, "Mi": 1024**2, "Gi": 1024**3, "": 1}
    for suffix, factor in units.items():
        if value.endswith(suffix):
            scale = Decimal(1000) if cpu else Decimal(1) / 1024**2
            return Decimal(value.removesuffix(suffix)) * Decimal(factor) * scale


def requests(pod, resource):
    spec = pod["spec"]

    def request(container):
        values = container.get("resources", {}).get("requests", {})
        return quantity(values.get(resource, "0"), resource == "cpu")

    total = sum(map(request, spec["containers"]))
    # Count restartable init containers throughout the pod lifetime.
    initial = sidecars = 0
    for init in spec.get("initContainers", []):
        initial = max(initial, sidecars + request(init))
        if init.get("restartPolicy") == "Always":
            sidecars += request(init)
    overhead = spec.get("overhead", {}).get(resource, "0")
    return max(initial, total + sidecars) + quantity(overhead, resource == "cpu")


def headroom(k):
    def get(*args):
        return json.loads(subprocess.check_output(k + ["get", *args, "-o", "json"]))

    node = get("node", "talos-cp-01")
    if node["spec"].get("unschedulable") or not any(
        c["type"] == "Ready" and c["status"] == "True"
        for c in node["status"]["conditions"]
    ):
        raise SystemExit("Control plane unavailable")
    pods = get("pods", "-A", "--field-selector=spec.nodeName=talos-cp-01")["items"]
    other = []
    for pod in pods:
        meta = pod["metadata"]
        if pod["status"]["phase"] in {"Succeeded", "Failed"}:
            continue
        if meta["namespace"] == "argocd" and meta.get("labels", {}).get(
            "app.kubernetes.io/name"
        ) in {
            "argocd-server",
            "argocd-redis",
            "argocd-repo-server",
            "argocd-application-controller",
        }:
            continue
        if (
            meta["namespace"] == "tailscale"
            and meta.get("labels", {}).get("tailscale.com/parent-resource-ns")
            == "argocd"
        ):
            continue
        other.append(pod)
    remaining = {}
    for resource, core, proxy in [("cpu", 650, 10), ("memory", 1024, 32)]:
        available = quantity(node["status"]["allocatable"][resource], resource == "cpu")
        used = sum(requests(pod, resource) for pod in other)
        remaining[resource] = math.floor(available - used - core - proxy)
    print(
        f"After Argo CD and proxy: {remaining['cpu']}m CPU, {remaining['memory']} MiB free"
    )
    if remaining["cpu"] < 200 or remaining["memory"] < 256:
        raise SystemExit("Insufficient surge capacity for a repository server rollout")


if __name__ == "__main__":
    headroom(["kubectl", "--server=https://10.0.0.231:6443", "--request-timeout=30s"])
