from copy import deepcopy
from decimal import Decimal
from unittest.mock import Mock

from homelab_capacity import aging_native, aging_quota
from homelab_capacity.aging import JOURNAL, observe_batch_protection
from homelab_capacity.aging_deployment import (
    ADMISSION_GATE,
    GATE_ANNOTATION,
    LANES,
    MODEL_NAMESPACE,
    QUEUE_LABEL,
    SCHEDULING_GATE,
    deployment_handoff,
    deployment_source,
)
from homelab_capacity.config import INVENTORY
from homelab_capacity.feasibility import podset_requests
from homelab_capacity.journal import Journal
from homelab_capacity.kueue import unreserved_demand


def fixture():
    def make(kind, name, uid, owner=None):
        meta = {"namespace": MODEL_NAMESPACE, "name": name, "uid": uid}
        if owner:
            meta["ownerReferences"] = [
                {
                    "apiVersion": "v1" if owner["kind"] == "Pod" else "apps/v1",
                    "kind": owner["kind"],
                    "controller": True,
                    "name": owner["metadata"]["name"],
                    "uid": owner["metadata"]["uid"],
                }
            ]
        return {"kind": kind, "metadata": meta, "spec": {}}

    dep = make("Deployment", "ai-runtime", "dep")
    dep["metadata"]["labels"] = {QUEUE_LABEL: "ai"}
    dep["spec"]["template"] = {
        "metadata": {"annotations": {GATE_ANNOTATION: ADMISSION_GATE}}
    }
    rs = make("ReplicaSet", "ai-runtime-rs", "rs", dep)
    rs["spec"]["template"] = {"spec": {"serviceAccountName": "default"}}
    pod = make("Pod", "ai-runtime-rs-pod", "pod", rs)
    pod["metadata"]["labels"] = {QUEUE_LABEL: "ai"}
    pod["metadata"]["annotations"] = {GATE_ANNOTATION: ADMISSION_GATE}
    pod["spec"]["schedulingGates"] = [{"name": SCHEDULING_GATE}]
    wl = make("Workload", "wl", "wl", pod)
    wl["metadata"]["annotations"] = {GATE_ANNOTATION: ADMISSION_GATE}
    wl["spec"] = {"podSets": [{"count": 1}], "queueName": "ai"}
    return wl, {"pods": [pod], "replicasets": [rs], "deployments": [dep]}


def test_deployment_source_rejects_ungated_replaced_unreviewed_and_running_pods():
    wl, objects = fixture()
    pod = objects["pods"][0]
    reviewed = [{"name": "ai-runtime", "serviceAccount": "default"}]
    assert deployment_source(wl, objects, reviewed) == pod
    assert deployment_source(wl, objects, []) is None
    wrong_identity = deepcopy(objects)
    wrong_identity["deployments"][0]["metadata"]["uid"] = "replacement"
    assert deployment_source(wl, wrong_identity, reviewed) is None
    pod["spec"]["nodeName"] = "retained-worker"
    assert deployment_source(wl, objects, reviewed) is None
    del pod["spec"]["nodeName"]
    pod["metadata"]["annotations"].clear()
    assert deployment_source(wl, objects, reviewed) is None


def test_deployment_handoff_routes_only_the_selected_gated_pod_then_waits_for_kueue():
    wl, objects = fixture()
    pod = objects["pods"][0]
    kube = Mock()
    kube.get.return_value = pod
    grant = {
        "podUID": "pod",
        "workloadUID": "wl",
        "jobUID": "",
        "queue": LANES["secondary"],
    }
    assert (
        deployment_handoff(
            kube, wl, pod, grant | {"podUID": "replacement"}, "secondary"
        )
        is None
    )
    kube.guarded.assert_not_called()
    assert deployment_handoff(kube, wl, pod, grant, "secondary") == "routed"
    assert kube.guarded.call_args.args[2] == [
        {
            "op": "replace",
            "path": "/metadata/labels/kueue.x-k8s.io~1queue-name",
            "value": grant["queue"],
        }
    ]
    kube.guarded.reset_mock()
    pod["metadata"]["labels"][QUEUE_LABEL] = grant["queue"]
    assert deployment_handoff(kube, wl, pod, grant, "secondary") is None
    kube.guarded.assert_not_called()
    wl["spec"]["queueName"] = grant["queue"]
    wl["status"] = {"admission": {"clusterQueue": grant["queue"]}}
    assert deployment_handoff(kube, wl, pod, grant, "secondary") is None
    kube.guarded.assert_not_called()
    wl["status"] = {}
    assert deployment_handoff(kube, wl, pod, grant, "secondary") == "released"
    assert kube.guarded.call_args.args[2] == [
        {
            "op": "remove",
            "path": "/metadata/annotations/kueue.x-k8s.io~1admission-gated-by",
        }
    ]


def test_pinned_ai_runtime_requires_measured_capacity_after_reserve(
    tmp_path, monkeypatch
):
    wl, objects = fixture()
    resources = ("cpu", "memory", "ephemeral-storage", "pods")

    def budget(*amounts):
        return dict(zip(resources, amounts, strict=True))

    def container(name, cpu, memory, scratch):
        return {
            "name": name,
            "resources": {
                "requests": dict(
                    zip(resources[:3], (cpu, memory, scratch), strict=True)
                )
            },
        }

    podset = wl["spec"]["podSets"][0]
    podset["template"] = {
        "spec": {
            "nodeSelector": {"kubernetes.io/hostname": INVENTORY["secondary"]["node"]},
            "containers": [
                container("ollama", "29500m", "64Gi", "256Mi"),
                container("odysseus", "1", "8Gi", "256Mi"),
                container("chroma", "500m", "4Gi", "256Mi"),
                container("searx", "250m", "1Gi", "256Mi"),
            ],
            "initContainers": [container("configure-search", "100m", "64Mi", "16Mi")],
        }
    }
    assert podset_requests(podset) == budget(Decimal("31.25"), 77 * 2**30, 2**30, 1)
    objects["workloads"] = [wl]
    measured = {
        "primary": budget("37.830", "117212614656", "253081254609", "107"),
        "secondary": budget("28.730", "76813115392", "1112881587537", "92"),
    }
    raw = {
        "primary": budget("37950m", "114688000Ki", "306828856017", "110"),
        "secondary": budget("37950m", "98201600Ki", "1157142799697", "110"),
    }
    profiles = {entry["node"]: raw[host] for host, entry in INVENTORY.items()}
    objects["nodes"] = [
        {
            "metadata": {"name": name, "labels": {"kubernetes.io/hostname": name}},
            "status": {
                "conditions": [{"type": "Ready", "status": "True"}],
                "allocatable": capacity,
            },
        }
        for name, capacity in profiles.items()
    ]
    reserve = {host: budget("2", "11Gi", "9Gi", "3") for host in measured}
    journal = Journal(tmp_path / "state")
    reviewed = [{"name": "ai-runtime", "serviceAccount": "default"}]
    kube = Mock()
    kube.get.return_value = {"data": {}}
    quotas = Mock(return_value=True)
    grant = Mock(return_value=None)
    monkeypatch.setattr(aging_quota, "reconcile_shared_quotas", quotas)
    monkeypatch.setattr(aging_quota, "reserve_deployment_grant", grant)

    def reconcile(budgets):
        aging_quota.reconcile_native_aging(
            kube,
            objects,
            budgets,
            reserve,
            plan=None,
            ready=budgets.keys(),
            profiles=profiles,
            deployments=reviewed,
        )

    def observe(budgets, now):
        return observe_batch_protection(
            journal,
            objects,
            budgets,
            registry_ready=True,
            headroom=reserve,
            now=now,
            profiles=profiles,
            native_only=True,
            deployments=reviewed,
        )

    assert unreserved_demand(objects, measured, profiles=profiles) == set()
    assert (
        unreserved_demand(objects, measured, profiles=profiles, headroom=reserve)
        == set()
    )
    assert observe(measured, now=100) is None
    assert observe(measured, now=2000) is None
    assert journal.read(JOURNAL)["firstEligible"] == {}
    assert journal.read(JOURNAL)["selection"] == {}
    reconcile(measured)
    assert quotas.call_args.kwargs["selected"] is None
    grant.assert_not_called()

    restored = measured | {"secondary": budget("33.25", "88Gi", "10Gi", "4")}
    for resource, too_small in budget(
        "33.249", str(88 * 2**30 - 1), "10239Mi", "3"
    ).items():
        short = restored | {"secondary": restored["secondary"] | {resource: too_small}}
        assert (
            unreserved_demand(objects, short, profiles=profiles, headroom=reserve)
            == set()
        )
        assert observe(short, now=2050) is None
        assert journal.read(JOURNAL)["firstEligible"] == {}

    assert unreserved_demand(
        objects, restored, profiles=profiles, headroom=reserve
    ) == {"secondary"}
    assert observe(restored, now=2100) is None
    assert journal.read(JOURNAL)["firstEligible"] == {"wl": 2100}

    reconcile(restored)
    assert quotas.call_args.kwargs["selected"] == "secondary"
    assert quotas.call_args.kwargs["requests"] == podset_requests(podset)
    grant.assert_called_once_with(kube, wl, objects["pods"][0], "secondary")


def test_admitted_deployment_grant_does_not_starve_gated_native_jobs(monkeypatch):
    wl, objects = fixture()
    objects |= {"workloads": [wl], "nodes": []}
    wl["spec"]["podSets"][0]["template"] = {"spec": {"containers": []}}
    wl["status"] = {"conditions": [{"type": "Admitted", "status": "True"}]}
    grant = {
        "jobUID": "",
        "podUID": "pod",
        "workloadUID": "wl",
        "queue": LANES["secondary"],
    }
    kube = Mock()
    kube.get.return_value = {"data": grant}
    quotas = Mock(return_value=True)
    release = Mock(return_value="ordinary-released")
    monkeypatch.setattr(aging_quota, "reconcile_shared_quotas", quotas)
    monkeypatch.setattr(aging_native, "release_standard_job", release)
    monkeypatch.setattr(aging_quota, "reclaim_native_grant", Mock())
    monkeypatch.setattr(aging_quota, "reserve_deployment_grant", Mock(return_value=None))

    def reconcile():
        quotas.reset_mock()
        release.reset_mock()
        return aging_quota.reconcile_native_aging(
            kube,
            objects,
            {},
            {},
            plan=None,
            ready={"secondary"},
            deployments=[{"name": "ai-runtime", "serviceAccount": "default"}],
        )

    assert reconcile() == "ordinary-released"
    assert quotas.call_args.kwargs["selected"] is None
    assert quotas.call_args.kwargs["ordinary_ready"] is True

    # A grant still being handed off, or finishing, keeps ordinary releases closed.
    for conditions in (
        [],
        [{"type": "Admitted", "status": "True"}, {"type": "Finished", "status": "True"}],
    ):
        wl["status"] = {"conditions": conditions}
        reconcile()
        release.assert_not_called()
