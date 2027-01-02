import argparse
import json
import time

from homelab_capacity.aging_native import GRANT
from homelab_capacity.aging_quota import (
    COHORT,
    reclaim_native_grant,
    reconcile_shared_quotas,
)
from homelab_capacity.errors import RetryObservation
from homelab_capacity.kube import Kube
from homelab_capacity.kueue import admission_patch


def main():
    parser = argparse.ArgumentParser(
        description="Verify shared Cohort quotas in disposable Kind"
    )
    parser.add_argument("--kubeconfig", required=True)
    cfg = parser.parse_args().kubeconfig
    kube = Kube({"kubectl": "kubectl", "kubeconfig": cfg})
    kube.command += ["--context", "kind-aging-464"]
    ns = "homelab-services"
    api = "kueue.x-k8s.io/v1beta2"
    resources = ("cpu", "memory", "ephemeral-storage", "pods")
    flavors = {"primary": "homelab-worker", "secondary": "homelab-secondary"}
    budgets = {
        "primary": dict(zip(resources, ("16", "80Gi", "100Gi", "100"))),
        "secondary": dict(zip(resources, ("32", "68Gi", "84Gi", "74"))),
    }
    headroom = {w: dict(zip(resources, ("2", "4Gi", "4Gi", "4"))) for w in flavors}
    requests = dict(zip(resources, ("24", "40Gi", "20Gi", "1")))

    def obj(kind, name, spec=None, api=api, namespace=None):
        return {
            "apiVersion": api,
            "kind": kind,
            "metadata": {
                "name": name,
                **({"namespace": namespace} if namespace else {}),
            },
            **({"spec": spec} if spec is not None else {}),
        }

    def apply(*objects):
        kube.run(
            "apply",
            "-f",
            "-",
            data=json.dumps({"apiVersion": "v1", "kind": "List", "items": objects}),
        )

    def groups(names, cohort=False):
        return [
            {
                "coveredResources": list(resources),
                "flavors": [
                    {
                        "name": name,
                        "resources": [
                            {
                                "name": r,
                                "nominalQuota": "0",
                                **(
                                    {}
                                    if cohort
                                    else {"borrowingLimit": "0", "lendingLimit": "0"}
                                ),
                            }
                            for r in resources
                        ],
                    }
                    for name in names
                ],
            }
        ]

    def queue(name, names, state):
        return obj(
            "ClusterQueue",
            name,
            {
                "cohortName": COHORT,
                "stopPolicy": state,
                "queueingStrategy": "BestEffortFIFO",
                "namespaceSelector": {
                    "matchLabels": {"kubernetes.io/metadata.name": ns}
                },
                "admissionChecksStrategy": {
                    "admissionChecks": [{"name": "homelab-host-ready"}]
                },
                "resourceGroups": groups(names),
            },
        )

    aliases = [n + "-protected" for n in flavors.values()]
    apply(
        obj("Namespace", ns, api="v1"),
        obj("Cohort", COHORT, {"resourceGroups": groups(flavors.values(), True)}),
        obj(
            "AdmissionCheck",
            "homelab-host-ready",
            {"controllerName": "aging.fixture/writer"},
        ),
        *(
            obj("ResourceFlavor", n, {"nodeLabels": {"aging.fixture/worker": w}})
            for w, n in flavors.items()
        ),
        *(
            obj(
                "ResourceFlavor",
                n + "-protected",
                {
                    "nodeLabels": {"aging.fixture/worker": w},
                    "nodeTaints": [
                        {
                            "key": "homelab.tfdraw.dev/interactive-headroom",
                            "value": "true",
                            "effect": "NoSchedule",
                        }
                    ],
                },
            )
            for w, n in flavors.items()
        ),
        queue("homelab-compute", [*aliases, *flavors.values()], "None"),
        *(queue("homelab-aging-" + w, [n], "Hold") for w, n in flavors.items()),
        *(
            obj("LocalQueue", n, {"clusterQueue": n}, namespace=ns)
            for n in (
                "homelab-compute",
                "homelab-aging-primary",
                "homelab-aging-secondary",
            )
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
                            "lastTransitionTime": "2026-12-23T00:00:00Z",
                            "message": "Isolated test",
                        }
                    ]
                }
            }
        ),
    )

    def wait(fn):
        end = time.monotonic() + 20
        while time.monotonic() < end:
            try:
                if result := fn():
                    return result
            except RetryObservation:
                pass
            time.sleep(0.2)
        raise RuntimeError("timed out")

    def wl(
        name,
        w,
        cpu,
        queue="homelab-compute",
        interactive=False,
        mem="1Gi",
        scratch="1Gi",
    ):
        spec = {
            "nodeSelector": {"aging.fixture/worker": w},
            "containers": [
                {
                    "name": "job",
                    "image": "registry.k8s.io/pause:3.10",
                    "resources": {
                        "requests": {
                            "cpu": cpu,
                            "memory": mem,
                            "ephemeral-storage": scratch,
                        }
                    },
                }
            ],
        }
        if interactive:
            spec["tolerations"] = [
                {
                    "key": "homelab.tfdraw.dev/interactive-headroom",
                    "operator": "Equal",
                    "value": "true",
                    "effect": "NoSchedule",
                }
            ]
        apply(
            obj(
                "Workload",
                name,
                {
                    "queueName": queue,
                    "podSets": [
                        {"name": "main", "count": 1, "template": {"spec": spec}}
                    ],
                },
                namespace=ns,
            )
        )

    def state(name):
        return kube.get("workloads.kueue.x-k8s.io", name, ns)

    def reserved(name, queue, flavor):
        a = state(name).get("status", {}).get("admission", {})
        return a.get("clusterQueue") == queue and set(
            a["podSetAssignments"][0]["flavors"].values()
        ) == {flavor}

    def finish(name):
        current = state(name)
        conditions = current.get("status", {}).get("conditions", [])
        conditions.append(
            {
                "type": "Finished",
                "status": "True",
                "reason": "Fixture",
                "message": "Isolated elapsed job",
                "lastTransitionTime": "2026-12-23T00:00:00Z",
            }
        )
        kube.guarded(
            "workloads.kueue.x-k8s.io",
            current,
            [{"op": "add", "path": "/status/conditions", "value": conditions}],
            status=True,
        )

    def restore():
        def cpu(obj, flavor_name, field):
            return next(
                quota[field]
                for group in obj["spec"]["resourceGroups"]
                for flavor in group["flavors"]
                if flavor["name"] == flavor_name
                for quota in flavor["resources"]
                if quota["name"] == "cpu"
            )

        def restored():
            reconcile_shared_quotas(kube, budgets, headroom)
            main_queue = kube.get("clusterqueues.kueue.x-k8s.io", "homelab-compute")
            lane = kube.get("clusterqueues.kueue.x-k8s.io", "homelab-aging-secondary")
            pool = kube.get("cohorts.kueue.x-k8s.io", COHORT)
            selected_flavor = "homelab-secondary"
            return (
                lane["spec"]["stopPolicy"] == "Hold"
                and cpu(lane, selected_flavor, "borrowingLimit") == "0"
                and cpu(main_queue, selected_flavor, "borrowingLimit") == "30"
                and cpu(pool, selected_flavor, "nominalQuota") == "30"
            )

        wait(restored)

    restore()
    for name, cpu in (
        ("resident-a", "10"),
        ("resident-b", "8"),
        ("early-a", "4"),
        ("early-b", "2"),
        ("early-c", "1"),
        ("early-d", "2"),
    ):
        wl(name, "secondary", cpu)
        wait(lambda name=name: reserved(name, "homelab-compute", "homelab-secondary"))
    wait(
        lambda: reconcile_shared_quotas(
            kube, budgets, headroom, selected="secondary", requests=requests
        )
    )
    wl("aged", "secondary", "24", "homelab-aging-secondary", mem="40Gi", scratch="20Gi")
    wl("interactive", "secondary", "2", interactive=True)
    wait(
        lambda: reserved(
            "interactive", "homelab-compute", "homelab-secondary-protected"
        )
    )
    small = []
    for i, drain in enumerate(("resident-a", "resident-b", "early-a")):
        for j in range(4):
            name = f"small-{i}-{j}"
            other = f"other-{i}-{j}"
            small.append(name)
            wl(name, "secondary", "1")
            wl(other, "primary", "2")
            wait(
                lambda other=other: reserved(other, "homelab-compute", "homelab-worker")
            )
            assert not state(name).get("status", {}).get("admission")
            assert not state("aged").get("status", {}).get("admission")
            finish(other)
        finish(drain)
    wait(lambda: reserved("aged", "homelab-aging-secondary", "homelab-secondary"))
    wait(
        lambda: (
            sum(reserved(n, "homelab-compute", "homelab-secondary") for n in small) == 1
        )
    )
    w = state("aged")
    patch = admission_patch(w, {"secondary"})
    assert patch
    kube.patch("workloads.kueue.x-k8s.io", w, patch, status=True)
    wait(
        lambda: any(
            c["type"] == "Admitted" and c["status"] == "True"
            for c in state("aged")["status"]["conditions"]
        )
    )
    restore()
    assert reserved("aged", "homelab-aging-secondary", "homelab-secondary")
    assert sum(reserved(n, "homelab-compute", "homelab-secondary") for n in small) == 1
    grant = obj("ConfigMap", GRANT, api="v1", namespace=ns)
    grant["data"] = {
        "jobUID": "fixture-origin",
        "workloadUID": state("aged")["metadata"]["uid"],
        "queue": "homelab-aging-secondary",
    }
    apply(grant)

    def reclaim():
        return reclaim_native_grant(
            kube,
            kube.get("clusterqueues.kueue.x-k8s.io", "homelab-aging-secondary"),
            kube.get("configmaps", GRANT, ns),
            {
                "jobs": [],
                "workloads": kube.get("workloads.kueue.x-k8s.io", namespace=ns)[
                    "items"
                ],
            },
        )

    assert not reclaim()
    finish("aged")
    wait(reclaim)
    assert not any(kube.get("configmaps", GRANT, ns)["data"].values())
    wait(
        lambda: all(reserved(n, "homelab-compute", "homelab-secondary") for n in small)
    )
    assert reserved("interactive", "homelab-compute", "homelab-secondary-protected")
    print(
        "production quota writer: verified 24 smaller arrivals, 24 CPU protected reservation, interactive headroom, Hold rollback and UID grant cleanup"
    )


if __name__ == "__main__":
    main()
