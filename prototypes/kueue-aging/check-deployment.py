import argparse
import json
import subprocess
import time
from pathlib import Path

import yaml
from homelab_capacity.aging_deployment import (
    deployment_handoff,
    deployment_source,
    reserve_deployment_grant,
)
from homelab_capacity.aging_quota import reclaim_native_grant, reconcile_shared_quotas
from homelab_capacity.errors import RetryObservation
from homelab_capacity.kube import Kube
from homelab_capacity.kueue import admission_patch


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--kubeconfig", required=True)
    parser.add_argument("--render", required=True)
    args = parser.parse_args()
    ctx = "kind-deployment-aging-464"
    kube = Kube({"kubectl": "kubectl", "kubeconfig": args.kubeconfig})
    kube.command += ["--context", ctx]
    coord = "system:serviceaccount:homelab-platform:retained-host-coordinator"
    actor = Kube({"kubectl": "kubectl", "kubeconfig": args.kubeconfig})
    actor.command += ["--context", ctx, "--as", coord]
    manager = kube.get("deployments", "kueue-controller-manager", "kueue-system")
    assert any(
        c["image"]
        == "registry.k8s.io/kueue/kueue:v0.19.6@sha256:b0f5a48116f3576d8f23189a183123a63ea4d6ea2bc41250aa43750508b064c8"
        for c in manager["spec"]["template"]["spec"]["containers"]
    )
    peer = "system:serviceaccount:homelab-models:aging-peer"
    ns = "homelab-models"
    gene = "kueue.x-k8s.io/admission-gated-by"
    ql = "kueue.x-k8s.io/queue-name"
    controller = "homelab.tfdraw.dev/batch-aging"
    reviewed = [{"name": "ai-runtime", "serviceAccount": "default"}]
    resources = ("cpu", "memory", "ephemeral-storage", "pods")
    budgets = {
        "primary": dict(zip(resources, ("16", "65Gi", "100Gi", "100"))),
        "secondary": dict(zip(resources, ("34", "93Gi", "100Gi", "100"))),
    }
    headroom = {h: dict(zip(resources, ("2", "11Gi", "9Gi", "3"))) for h in budgets}
    demand = dict(zip(resources, ("31.25", "77Gi", "1Gi", "1")))

    def obj(kind, name, api="v1", ns=None, spec=None, **extra):
        return {
            "apiVersion": api,
            "kind": kind,
            "metadata": {"name": name, **({"namespace": ns} if ns else {})},
            **({"spec": spec} if spec is not None else {}),
            **extra,
        }

    def apply(*entries):
        result = subprocess.run(
            kube.command + ["apply", "-f", "-"],
            input=json.dumps({"apiVersion": "v1", "kind": "List", "items": entries}),
            text=True,
            capture_output=True,
            check=False,
            timeout=30,
        )
        if result.returncode:
            raise RuntimeError(result.stderr)

    def wait(fn, note):
        end = time.monotonic() + 40
        while time.monotonic() < end:
            try:
                if r := fn():
                    return r
            except RetryObservation:
                pass
            time.sleep(0.2)
        raise RuntimeError(note)

    def guard_status(w, host):
        meta = w["metadata"]

        def update():
            current = kube.get(
                "workloads.kueue.x-k8s.io", meta["name"], meta["namespace"]
            )
            patch = admission_patch(current, {host, "primary", "secondary"})
            if patch:
                kube.guarded("workloads.kueue.x-k8s.io", current, patch, status=True)
            return True

        wait(update, "host readiness write")

    def status(w):
        return w.get("status", {})

    def finished_pods(namespace, name):
        kube.run(
            "patch",
            "pod",
            name,
            "-n",
            namespace,
            "--subresource=status",
            "--type=merge",
            "-p",
            '{"status":{"phase":"Succeeded"}}',
        )

    def queue(w):
        return status(w).get("admission", {}).get("clusterQueue")

    def result(w):
        return any(
            c["type"] == "Admitted" and c["status"] == "True"
            for c in status(w).get("conditions", [])
        )

    apply(
        *(
            obj("Namespace", n)
            for n in (
                ns,
                "homelab-services",
                "arc-runners",
                "homelab-platform",
                "homelab-jobs",
            )
        )
    )
    render = yaml.safe_load_all(Path(args.render).read_text())
    names = {
        "homelab-compute-admission",
        "homelab-deployment-aging",
        "homelab-deployment-aging-jobs",
        "retained-host-deployment-aging",
        "homelab-native-aging-grant",
        "retained-host-native-aging",
        "retained-host-aging-quota",
        "homelab-compute-workloads",
        "homelab-compute-bindings",
    }
    kinds = {
        "Namespace",
        "Cohort",
        "ResourceFlavor",
        "ClusterQueue",
        "AdmissionCheck",
        "LocalQueue",
        "PriorityClass",
        "WorkloadPriorityClass",
    }
    apply(
        *(
            o
            for o in render
            if o
            and (
                o["kind"] in kinds
                or o["metadata"]["name"] in names
                or "headroom" in o["metadata"]["name"]
            )
        )
    )
    rbac = "rbac.authorization.k8s.io"
    apply(
        obj(
            "Role",
            "aging-peer",
            rbac + "/v1",
            ns,
            rules=[
                {"apiGroups": [""], "resources": ["pods"], "verbs": ["get", "patch"]}
            ],
        ),
        obj(
            "RoleBinding",
            "aging-peer",
            rbac + "/v1",
            ns,
            subjects=[{"kind": "User", "name": peer, "apiGroup": rbac}],
            roleRef={"apiGroup": rbac, "kind": "Role", "name": "aging-peer"},
        ),
        obj(
            "ClusterRole",
            "model-aging-test-ordinary",
            rbac + "/v1",
            rules=[
                {
                    "apiGroups": ["kueue.x-k8s.io"],
                    "resourceNames": ["homelab-compute"],
                    "resources": ["clusterqueues"],
                    "verbs": ["get", "patch"],
                }
            ],
        ),
        obj(
            "ClusterRoleBinding",
            "model-aging-test-ordinary",
            rbac + "/v1",
            subjects=[{"kind": "User", "name": coord, "apiGroup": rbac}],
            roleRef={
                "apiGroup": rbac,
                "kind": "ClusterRole",
                "name": "model-aging-test-ordinary",
            },
        ),
    )
    kube.run(
        "patch",
        "admissioncheck",
        "homelab-host-ready",
        "--subresource=status",
        "--type=merge",
        "-p",
        json.dumps(
            {
                "status": {
                    "conditions": [
                        {
                            "type": "Active",
                            "status": "True",
                            "reason": "Fixture",
                            "message": "Isolated Kind",
                            "lastTransitionTime": "2026-12-23T00:00:00Z",
                        }
                    ]
                }
            }
        ),
    )

    def lane_job_refused():
        job = obj(
            "Job",
            "lane-intruder",
            "batch/v1",
            ns,
            {
                "suspend": True,
                "template": {
                    "spec": {
                        "restartPolicy": "Never",
                        "containers": [
                            {"name": "fixture", "image": "registry.k8s.io/pause:3.10"}
                        ],
                    }
                },
            },
        )
        job["metadata"]["labels"] = {ql: "homelab-aging-secondary"}
        got = subprocess.run(
            kube.command + ["create", "--dry-run=server", "-f", "-"],
            input=json.dumps(job),
            check=False,
            capture_output=True,
            text=True,
            timeout=12,
        )
        return got.returncode and "homelab-deployment-aging-jobs" in got.stderr

    wait(lane_job_refused, "a Job was allowed to claim an aging lane")

    def base_borrowing():
        reconcile_shared_quotas(actor, budgets, headroom)
        cq = kube.get("clusterqueues.kueue.x-k8s.io", "homelab-compute")
        co = kube.get("cohorts.kueue.x-k8s.io", "homelab-batch-capacity")
        cpu = lambda o, key: next(
            r[key]
            for g in o["spec"]["resourceGroups"]
            for f in g["flavors"]
            if f["name"] == "homelab-secondary"
            for r in f["resources"]
            if r["name"] == "cpu"
        )
        return cpu(cq, "borrowingLimit") == "32" and cpu(co, "nominalQuota") == "32"

    wait(base_borrowing, "base quotas")

    def fields(cpu, memory="1Gi", scratch="1Gi", worker="02"):
        return {
            "nodeSelector": {"kubernetes.io/hostname": "talos-worker-" + worker},
            "priorityClassName": "homelab-nonpreempting",
            "containers": [
                {
                    "name": "fixture",
                    "image": "registry.k8s.io/pause:3.10",
                    "resources": {
                        "requests": {
                            "cpu": cpu,
                            "memory": memory,
                            "ephemeral-storage": scratch,
                        }
                    },
                }
            ],
        }

    def ci(name, cpu, worker="02"):
        pod = obj("Pod", name, ns="arc-runners", spec=fields(cpu, worker=worker))
        pod["metadata"]["labels"] = {
            ql: "ci",
            "kueue.x-k8s.io/priority-class": "homelab-compute",
        }
        apply(pod)

    def work(namespace, pod_name):
        return next(
            (
                w
                for w in kube.get("workloads.kueue.x-k8s.io", namespace=namespace)[
                    "items"
                ]
                if any(
                    ref["name"] == pod_name and ref["kind"] == "Pod"
                    for ref in w["metadata"].get("ownerReferences", [])
                )
            ),
            None,
        )

    def reserve_ci(name, worker="secondary"):
        w = wait(
            lambda: (
                (item := work("arc-runners", name))
                and queue(item) == "homelab-compute"
                and item
            ),
            name + " not reserved",
        )
        guard_status(w, worker)
        return wait(
            lambda: (item := work("arc-runners", name)) and result(item) and item,
            name + " not admitted",
        )

    ci("resident-ci-a", "2")
    ci("resident-ci-b", "2")
    reserve_ci("resident-ci-a")
    reserve_ci("resident-ci-b")

    def model_container(name, cpu, memory, scratch):
        return fields(cpu, memory, scratch)["containers"][0] | {"name": name}

    shape = fields("31.25", "77Gi", "1Gi") | {
        "containers": [
            model_container("ollama", "29500m", "64Gi", "256Mi"),
            model_container("odysseus", "1", "8Gi", "256Mi"),
            model_container("chroma", "500m", "4Gi", "256Mi"),
            model_container("searx", "250m", "1Gi", "256Mi"),
        ],
        "initContainers": [model_container("configure-search", "100m", "64Mi", "16Mi")],
    }
    deployment = obj(
        "Deployment",
        "ai-runtime",
        "apps/v1",
        ns,
        {
            "replicas": 1,
            "selector": {"matchLabels": {"app": "ai-runtime"}},
            "template": {
                "metadata": {
                    "labels": {"app": "ai-runtime"},
                    "annotations": {gene: controller},
                },
                "spec": shape,
            },
        },
    )
    deployment["metadata"]["labels"] = {
        ql: "ai",
        "kueue.x-k8s.io/priority-class": "homelab-compute",
    }
    apply(deployment)
    pod = wait(
        lambda: next(iter(kube.get("pods", namespace=ns)["items"]), None),
        "deployment pod",
    )
    name = pod["metadata"]["name"]
    w = wait(lambda: work(ns, name), "Kueue Deployment workload")
    assert w["metadata"].get("annotations", {}).get(gene) == controller, w["metadata"]
    assert queue(w) is None
    objects = {
        k: kube.get(k, namespace=ns)["items"]
        for k in ("pods", "replicasets", "deployments")
    }
    assert (
        deployment_source(w, objects, reviewed)["metadata"]["uid"]
        == pod["metadata"]["uid"]
    )
    assert deployment_source(w, objects, []) is None
    dep_before = kube.get("deployments", "ai-runtime", ns)
    # Fitting ARC work still starts before protection.
    for index in range(3):
        ci("before-" + str(index), "2")
        reserve_ci("before-" + str(index))
    wait(
        lambda: reconcile_shared_quotas(
            actor, budgets, headroom, selected="secondary", requests=demand
        ),
        "protected quotas",
    )
    grant = reserve_deployment_grant(actor, w, pod, "secondary")
    assert grant

    def unauthorized(patch):
        cmd = kube.command + [
            "--as",
            peer,
            "-n",
            ns,
            "patch",
            "pod",
            name,
            "--type=merge",
            "-p",
            json.dumps(patch),
        ]
        got = subprocess.run(
            cmd, check=False, capture_output=True, text=True, timeout=12
        )
        return got.returncode and "homelab-deployment-aging" in got.stderr

    assert unauthorized({"metadata": {"labels": {ql: "homelab-aging-secondary"}}})
    assert deployment_handoff(actor, w, pod, grant, "secondary") == "routed"
    assert deployment_handoff(actor, w, pod, grant, "secondary") is None
    w = wait(
        lambda: (
            (item := work(ns, name))
            and item["spec"]["queueName"] == "homelab-aging-secondary"
            and item
        ),
        "Workload follows Pod",
    )
    assert w["metadata"]["annotations"][gene] == controller
    assert unauthorized({"metadata": {"annotations": {gene: None}}})
    assert deployment_handoff(actor, w, pod, grant, "secondary") == "released"
    for i, resident in enumerate(
        ("resident-ci-a", "resident-ci-b", "before-0", "before-1", "before-2")
    ):
        for j in range(2):
            model = f"small-{i}-{j}"
            overflow = f"other-{i}-{j}"
            ci(model, "1")
            ci(overflow, "2", "01")
            reserve_ci(overflow, "primary")
            assert not queue(work("arc-runners", model))
            assert not queue(work(ns, name))
            assert result(work("arc-runners", resident))
            finished_pods("arc-runners", overflow)
        finished_pods("arc-runners", resident)
    aged = wait(
        lambda: (
            (item := work(ns, name))
            and queue(item) == "homelab-aging-secondary"
            and item
        ),
        "model reservation",
    )
    guard_status(aged, "secondary")
    wait(lambda: result(work(ns, name)), "model admission")
    assert kube.get("deployments", "ai-runtime", ns)["spec"] == dep_before["spec"]
    wait(base_borrowing, "rollback quotas")
    assert result(work(ns, name))
    assert kube.get("pods", name, ns)["metadata"]["uid"] == pod["metadata"]["uid"]

    def reclaim():
        lane = kube.get("clusterqueues.kueue.x-k8s.io", "homelab-aging-secondary")
        assert lane["spec"]["stopPolicy"] == "Hold"
        return reclaim_native_grant(
            actor,
            lane,
            actor.get("configmaps", "homelab-native-aging-grant", "homelab-services"),
            {
                "pods": kube.get("pods", namespace=ns)["items"],
                "jobs": [],
                "workloads": kube.get("workloads.kueue.x-k8s.io", namespace=ns)[
                    "items"
                ],
            },
        )

    assert not reclaim()
    finished_pods(ns, name)
    wait(reclaim, "terminal owned Pod and Workload release the protected grant")
    print(
        "Deployment Kueue Pod handoff, exact UID authorization, sustainable ARC backfill, and Hold with no eviction verified"
    )


if __name__ == "__main__":
    main()
