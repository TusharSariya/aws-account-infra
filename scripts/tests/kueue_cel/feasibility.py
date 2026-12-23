"""Render production sizing admission and exercise its request boundaries."""

import copy
import json
from pathlib import Path
import subprocess
import sys

import yaml


ROOT = Path(__file__).resolve().parents[3]
PROFILES = "config/environments/kubernetes/homelab-ci/pool-values.yaml"


def pod(cpu="1", *, node=None, **requests):
    amounts = {"cpu": cpu, "memory": "1Gi", "ephemeral-storage": "16Mi"} | requests
    return {
        "metadata": {"labels": {"kueue.x-k8s.io/queue-name": "argo"}},
        "spec": {
            "containers": [{"name": "main", "resources": {"requests": amounts}}],
            **({"nodeSelector": {"kubernetes.io/hostname": node}} if node else {}),
        },
    }


def generate():
    docs = yaml.safe_load_all(subprocess.check_output(
        ["helm", "template", "queue", "charts/homelab-queue", "-f", PROFILES], cwd=ROOT
    ))
    policies = {
        doc["metadata"]["name"].removeprefix("homelab-compute-feasibility-"): doc["spec"]
        for doc in docs
        if doc and doc["kind"] == "ValidatingAdmissionPolicy"
        and doc["metadata"]["name"].startswith("homelab-compute-feasibility-")
    }
    assert set(policies) == {"pod", "job", "deployment", "runner", "workload"}
    req = {"namespace": "homelab-jobs", "operation": "CREATE"}
    cases = {kind: [] for kind in policies}

    def case(kind, name, obj, allowed, **kwargs):
        cases[kind].append(dict(
            name=name, object=obj, allowed=allowed, request=kwargs.pop("request", req), **kwargs
        ))

    case("pod", "ordinary Pod", pod(), True)
    case("pod", "48 CPU", pod("48"), False)
    app_request = req | {"namespace": "homelab-services"}
    for queue in ("homelab-interactive", "homelab-background"):
        app = pod()
        app["metadata"]["labels"]["kueue.x-k8s.io/queue-name"] = queue
        case("pod", f"registered {queue} request fits", app, True, request=app_request)
        oversized = copy.deepcopy(app)
        oversized["spec"]["containers"][0]["resources"]["requests"]["cpu"] = "48"
        case("pod", f"registered {queue} rejects oversized work", oversized, False, request=app_request)
    case("pod", "full worker", pod("31250m", memory="77Gi"), True)
    case("pod", "exact 37.95 CPU cap", pod("37950m"), True)
    missing = pod()
    del missing["spec"]["containers"][0]["resources"]["requests"]["ephemeral-storage"]
    case("pod", "require explicit scratch", missing, False)
    case("pod", "unsupported GPU", pod(**{"nvidia.com/gpu": "1"}), False)
    case("pod", "conflicting hostname", pod(node="control-plane"), False)
    case("pod", "scratch fits only large worker", pod(**{"ephemeral-storage": "400Gi"}), True)
    case("pod", "scratch exceeds selected worker", pod(
        node="talos-worker-01", **{"ephemeral-storage": "400Gi"}
    ), False)
    case("pod", "scratch exceeds all workers", pod(**{"ephemeral-storage": "2Ti"}), False)
    case("pod", "CPU and memory and scratch must fit the same worker", pod(
        memory="100Gi", **{"ephemeral-storage": "400Gi"}
    ), False)
    no_label = pod("48")
    del no_label["metadata"]["labels"]
    case("pod", "operational Pod stays outside sizing policy", no_label, True, skipped=True)

    affinity = pod(node="talos-worker-01")
    affinity["spec"]["affinity"] = {
        "nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {
            "nodeSelectorTerms": [{"matchFields": [
                {"key": "metadata.name", "operator": "In", "values": ["talos-worker-02"]}
            ]}]
        }}
    }
    case("pod", "conflicting required node affinity", affinity, False)
    sidecar = pod("34")
    sidecar["spec"]["initContainers"] = [
        {"name": "sidecar", "restartPolicy": "Always", "resources": {"requests": {"cpu": "1", "memory": "1Gi", "ephemeral-storage": "16Mi"}}},
        {"name": "init", "resources": {"requests": {"cpu": "36.5", "memory": "1Gi", "ephemeral-storage": "16Mi"}}},
    ]
    sidecar["spec"]["overhead"] = {"cpu": "1"}
    case("pod", "restartable init charged against subsequent init plus overhead", sidecar, False)
    earlier = copy.deepcopy(sidecar)
    earlier["spec"]["initContainers"].reverse()
    case("pod", "later sidecar does not contribute to prior init", earlier, True)
    for kind in ("deployment", "job", "runner"):
        case(kind, "ordinary template", {"metadata": {}, "spec": {"template": pod()}}, True)
        case(kind, "reject before creating a Pod", {"metadata": {}, "spec": {"template": pod("48")}}, False)

    old_deployment = {"metadata": {}, "spec": {"template": no_label}}
    queued_deployment = copy.deepcopy(old_deployment)
    queued_deployment["metadata"] = pod()["metadata"]
    update = req | {"operation": "UPDATE"}
    case("deployment", "adding a top-level queue label triggers feasibility review",
         queued_deployment, False, request=update, oldObject=old_deployment)

    def workload(*sets):
        return {"spec": {"queueName": "argo", "podSets": list(sets)}}

    case("workload", "one flavor per PodSet", workload(
        {"name": "main", "template": pod("21"), "count": 2}
    ), False)
    case("workload", "a partially admitted PodSet need only fit its minimum", workload(
        {"name": "main", "template": pod("21"), "count": 2, "minCount": 1}
    ), True)
    case("workload", "separate PodSets may use distinct flavors", workload(
        {"name": "left", "template": pod("21"), "count": 1},
        {"name": "right", "template": pod("21"), "count": 1},
    ), True)
    case("workload", "sets pinned to the same worker need combined room", workload(
        {"name": "left", "template": pod("21", node="talos-worker-01"), "count": 1},
        {"name": "right", "template": pod("21", node="talos-worker-01"), "count": 1},
    ), False)
    case("workload", "whole-group demand exceeds both workers combined", workload(
        *({"name": f"podset-{index}", "template": pod("26"), "count": 1} for index in range(3))
    ), False)
    old_workload = workload({"name": "main", "template": pod("48"), "count": 1})
    inactive = copy.deepcopy(old_workload)
    inactive["spec"]["active"] = False
    case("workload", "an old infeasible workload can still be stopped", inactive, True,
         request=update, oldObject=old_workload, skipped=True)
    return [dict(policies[kind], cases=cases[kind]) for kind in cases]


if __name__ == "__main__":
    Path(sys.argv[1]).write_text(json.dumps(generate()))
