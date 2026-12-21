"""Read-only preflight for the worker-to-laptop monitoring cutover."""

import json
import math
import subprocess
import sys
from pathlib import Path

from argocd_capacity import quantity, requests

LAPTOP = ("prometheus", "alertmanager", "grafana")
WORKER = ("loki", "alloy")
NODE = "talos-cp-01"


def budget(node, pods, deployments, repo_server):
    """Budget one replica even while the coordinator has scaled a service to zero."""
    if (
        node["metadata"]["name"] != NODE
        or node["spec"].get("unschedulable")
        or not any(
            c["type"] == "Ready" and c["status"] == "True"
            for c in node["status"]["conditions"]
        )
    ):
        raise ValueError("Main control plane is not schedulable and Ready")
    active = [
        pod
        for pod in pods
        if pod["spec"].get("nodeName") == NODE
        and pod["status"]["phase"] not in ("Succeeded", "Failed")
    ]
    if any(
        p["metadata"]["namespace"] == "monitoring"
        and p["metadata"].get("labels", {}).get("app") in LAPTOP + WORKER
        for p in active
    ):
        raise ValueError(
            "Monitoring already on the laptop. Check for a partial transfer."
        )
    wanted = {d["metadata"]["name"]: d["spec"]["template"] for d in deployments}
    if set(LAPTOP + WORKER) - wanted.keys():
        raise ValueError("Incomplete monitoring deployment inventory")
    result = {}
    for key, floor in [("cpu", 200), ("memory", 256)]:
        capacity = quantity(node["status"]["allocatable"][key], key == "cpu")
        used = sum(requests(p, key) for p in active)
        extra = sum(requests(wanted[name], key) for name in LAPTOP)
        reserve = max(floor, requests(repo_server["spec"]["template"], key))
        result[key] = {
            "free": math.floor(capacity - used),
            "move": math.ceil(extra),
            "surge": math.ceil(reserve),
            "remaining": math.floor(capacity - used - extra - reserve),
        }
    return result


def main():
    def get(*args):
        return json.loads(
            subprocess.check_output(
                ["kubectl", "--request-timeout=20s", "get", *args, "-o", "json"]
            )
        )

    rendered = json.loads(
        (Path(__file__).parent / "monitoring/resources.json").read_text()
    )
    result = budget(
        get("node", NODE),
        get("pods", "-A", "--field-selector=spec.nodeName=" + NODE)["items"],
        [o for o in rendered["items"] if o["kind"] == "Deployment"],
        get("deployment", "argocd-repo-server", "-n", "argocd"),
    )
    for resource, unit in [("cpu", "m"), ("memory", "MiB")]:
        print(
            f"{resource} ({unit}): "
            + ", ".join(f"{k}={v}" for k, v in result[resource].items())
        )
    if any(row["remaining"] < 0 for row in result.values()):
        sys.exit(
            "Blocked: insufficient laptop capacity for monitoring and a repo-server surge"
        )
    print(
        "Requests fit. Storage, measured load and recovery checks are still required."
    )


if __name__ == "__main__":
    main()
