from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest
from homelab_capacity.effective import commitments, effective
from homelab_capacity.kueue import (
    PROTECTED_TAINT,
    admission_budget,
    admission_patch,
    unreserved_demand,
)

G = 1024**3


def fixture():
    now = datetime.now(UTC)
    node = {
        "metadata": {"name": "talos-worker-01"},
        "status": {
            "conditions": [{"type": "Ready", "status": "True"}],
            "allocatable": {
                "cpu": "38",
                "memory": "110Gi",
                "ephemeral-storage": "300Gi",
                "pods": "110",
            },
        },
    }
    fs = {"time": now.isoformat(), "usedBytes": 20 * G, "availableBytes": 280 * G}
    summary = {
        "node": {
            "nodeName": "talos-worker-01",
            "fs": fs,
            "runtime": {"imageFs": deepcopy(fs)},
        },
        "pods": [],
    }
    objects = {
        k: []
        for k in [
            "pods",
            "deployments",
            "statefulsets",
            "daemonsets",
            "clusters",
            "workloads",
            "nodes",
        ]
    }
    objects["nodes"] = [node]
    return node, objects, summary


def pod(name, cpu="2", memory="4Gi", scratch="10Gi", queued=False):
    return {
        "metadata": {
            "uid": name,
            "name": name,
            "namespace": "svc",
            "labels": {
                "app": name,
                **({"kueue.x-k8s.io/queue-name": "ci"} if queued else {}),
            },
        },
        "spec": {
            "nodeName": "talos-worker-01",
            "containers": [
                {
                    "resources": {
                        "requests": {
                            "cpu": cpu,
                            "memory": memory,
                            "ephemeral-storage": scratch,
                        }
                    }
                }
            ],
        },
    }


def test_capacity_tracks_actual_commitments_and_not_instant_cpu_use():
    node, objects, summary = fixture()
    objects["pods"] = [pod("platform"), pod("compute", queued=True)]
    objects["workloads"] = [
        {
            "metadata": {"ownerReferences": [{"uid": "compute"}]},
            "status": {"admission": {"clusterQueue": "homelab-compute"}},
        }
    ]
    result = effective(node, objects, summary)["quotas"]
    assert result == {
        "cpu": "36.000",
        "memory": str(106 * G),
        "pods": "109",
        "ephemeral-storage": str(270 * G),
    }
    objects["pods"][0]["spec"]["containers"][0]["resources"]["requests"]["cpu"] = "4"
    assert effective(node, objects, summary)["quotas"]["cpu"] == "34.000"


def test_scaled_down_templates_init_sidecars_and_overhead_are_reserved():
    node, objects, summary = fixture()
    template = pod("service")
    template["spec"].pop("nodeName")
    template["spec"]["overhead"] = {"cpu": "250m"}
    template["spec"]["initContainers"] = [
        {"restartPolicy": "Always", "resources": {"requests": {"cpu": "1"}}},
        {"resources": {"requests": {"cpu": "8"}}},
    ]
    controller = {
        "metadata": {"uid": "d", "name": "service", "namespace": "svc"},
        "spec": {"replicas": 0, "template": template},
    }
    objects["deployments"] = [controller]
    saved = deepcopy(controller)
    saved["spec"]["replicas"] = 2
    record = {
        "phase": "quiesced",
        "objects": [{"resource": "deployments", "object": saved}],
    }
    assert commitments(node, objects, record)["cpu"] == 18.5
    assert effective(node, objects, summary, record)["quotas"]["pods"] == "108"


def test_storage_reclaims_without_double_counting_shared_filesystems():
    node, objects, summary = fixture()
    objects["pods"] = [pod("compute", queued=True)]
    objects["workloads"] = [
        {
            "metadata": {"ownerReferences": [{"uid": "compute"}]},
            "status": {"admission": {"clusterQueue": "homelab-compute"}},
        }
    ]
    summary["pods"] = [
        {"podRef": {"uid": "compute"}, "ephemeral-storage": {"usedBytes": 5 * G}}
    ]
    assert effective(node, objects, summary)["quotas"]["ephemeral-storage"] == str(
        285 * G
    )
    summary["node"]["fs"]["availableBytes"] = 0
    assert effective(node, objects, summary)["quotas"]["ephemeral-storage"] == str(
        5 * G
    )
    summary["node"]["fs"]["availableBytes"] = 280 * G
    assert effective(node, objects, summary)["quotas"]["ephemeral-storage"] == str(
        285 * G
    )


def test_stale_storage_and_wrong_node_fail_closed():
    node, objects, summary = fixture()
    summary["node"]["fs"]["time"] = (
        datetime.now(UTC) - timedelta(seconds=31)
    ).isoformat()
    with pytest.raises(ValueError, match="Fresh"):
        effective(node, objects, summary)
    summary["node"]["nodeName"] = "other"
    with pytest.raises(ValueError, match="identity"):
        effective(node, objects, summary)


def workload(name, cpu="2", admitted=False):
    return {
        "metadata": {
            "uid": name,
            "name": name,
            "namespace": "homelab-jobs",
            "resourceVersion": "1",
        },
        "spec": {"queueName": "argo"},
        "status": {
            "admission": {
                "clusterQueue": "homelab-compute",
                "podSetAssignments": [
                    {
                        "count": 1,
                        "flavors": {
                            r: "homelab-worker"
                            for r in ["cpu", "memory", "ephemeral-storage", "pods"]
                        },
                        "resourceUsage": {
                            "cpu": cpu,
                            "memory": "1Gi",
                            "ephemeral-storage": "1Gi",
                            "pods": "1",
                        },
                    }
                ],
            },
            "admissionChecks": [{"name": "homelab-host-ready", "state": "Pending"}],
            "conditions": [{"type": "Admitted", "status": "True"}] if admitted else [],
        },
    }


@pytest.mark.parametrize(
    "resource,value",
    [("cpu", "0"), ("memory", "0"), ("ephemeral-storage", "0"), ("pods", "0")],
)
def test_each_exhausted_resource_stops_new_work_but_preserves_running(resource, value):
    budget = {"cpu": "10", "memory": "10Gi", "ephemeral-storage": "10Gi", "pods": "10"}
    budget[resource] = value
    running = workload("running", admitted=True)
    assert (
        admission_budget([running, workload("new")], {"primary": budget}, {"primary"})
        == set()
    )
    assert admission_patch(running, set()) is None


def test_small_job_bypasses_large_and_cancellation_releases_capacity():
    budget = {
        "primary": {
            "cpu": "4",
            "memory": "10Gi",
            "ephemeral-storage": "10Gi",
            "pods": "10",
        }
    }
    big, small = workload("a-big", "5"), workload("b-small", "1")
    assert admission_budget([big, small], budget, {"primary"}) == {"b-small"}
    running = workload("running", "4", True)
    assert not admission_budget([running, small], budget, {"primary"})
    running["metadata"]["deletionTimestamp"] = "now"
    assert not admission_budget([running, small], budget, {"primary"})
    running["status"]["conditions"].append({"type": "Finished", "status": "True"})
    assert admission_budget([running, small], budget, {"primary"}) == {"b-small"}


def test_unreserved_work_requires_measured_eligible_capacity():
    node, objects, _ = fixture()
    secondary = deepcopy(node)
    secondary["metadata"]["name"] = "talos-worker-02"
    objects["nodes"].append(secondary)
    w = workload("new")
    w.pop("status")
    template = pod("new")
    template["spec"].pop("nodeName")
    w["spec"]["podSets"] = [{"count": 1, "template": template}]
    objects["workloads"] = [w]
    assert unreserved_demand(objects, {}) == set()
    quotas = {"cpu": "8", "memory": "8Gi", "ephemeral-storage": "20Gi", "pods": "10"}
    assert unreserved_demand(
        objects, {"primary": dict(quotas, cpu="0"), "secondary": quotas}
    ) == {"secondary"}
    template["spec"]["nodeSelector"] = {"kubernetes.io/hostname": "talos-worker-01"}
    assert (
        unreserved_demand(
            objects, {"primary": dict(quotas, cpu="0"), "secondary": quotas}
        )
        == set()
    )
    w["spec"]["queueName"] = "desktop-gpu"
    assert unreserved_demand(objects, {}) == set()


def test_orphaned_terminating_compute_remains_committed_until_stopped():
    node, objects, summary = fixture()
    running = pod("orphan", cpu="38", queued=True)
    running["metadata"]["deletionTimestamp"] = "now"
    objects["pods"] = [running]
    assert effective(node, objects, summary)["quotas"]["cpu"] == "0.000"
    running["status"] = {"phase": "Succeeded"}
    assert effective(node, objects, summary)["quotas"]["cpu"] == "38.000"


def test_worker02_first_preserves_physical_flavors_and_blocks_unfit_jobs(monkeypatch):
    from homelab_capacity import kueue

    monkeypatch.setattr(kueue, "SERVICE_HOST", "secondary")
    monkeypatch.setattr(kueue, "WAKE_ORDER", ("secondary", "primary"))
    first, objects, _ = fixture()
    second = deepcopy(first)
    second["metadata"]["name"] = "talos-worker-02"
    objects["nodes"].append(second)
    w = workload("new")
    w.pop("status")
    template = pod("new")
    template["spec"].pop("nodeName")
    w["spec"]["podSets"] = [{"count": 1, "template": template}]
    objects["workloads"] = [w]
    budgets = {h: dict(first["status"]["allocatable"]) for h in kueue.WAKE_ORDER}
    assert unreserved_demand(objects, {}) == set()
    assert unreserved_demand(objects, budgets) == {"secondary"}
    budgets["secondary"]["cpu"] = "0"
    assert unreserved_demand(objects, budgets) == {"primary"}
    assert unreserved_demand(objects, budgets, unavailable={"primary"}) == set()
    w["metadata"]["namespace"] = "arc-runners"
    w["spec"]["queueName"] = "ci"
    assert unreserved_demand(objects, budgets) == {"primary", "secondary"}
    assert unreserved_demand(objects, budgets, unavailable={"secondary"}) == set()
    budgets["secondary"]["cpu"] = "4"
    assert unreserved_demand(objects, budgets) == {"secondary"}
    w["spec"]["podSets"][0]["count"] = 100
    assert unreserved_demand(objects, {}) == set()
    assert unreserved_demand(objects, budgets) == set()


def interactive(workload):
    workload["spec"].update(
        priority=1000,
        priorityClassRef={
            "group": "kueue.x-k8s.io",
            "kind": "WorkloadPriorityClass",
            "name": "homelab-interactive",
        },
    )
    return workload


def pending(name, cpu="2", *, hostname=None):
    w = workload(name)
    w.pop("status")
    template = pod(name, cpu=cpu)
    template["spec"].pop("nodeName")
    if hostname:
        template["spec"]["nodeSelector"] = {"kubernetes.io/hostname": hostname}
    w["spec"]["podSets"] = [{"count": 1, "template": template}]
    return w


def test_valid_interactive_overtakes_older_batch_for_admission():
    batch, chat = workload("older"), interactive(workload("newer"))
    batch["metadata"]["creationTimestamp"] = "2026-01-01T00:00:00Z"
    chat["metadata"]["creationTimestamp"] = "2026-01-02T00:00:00Z"
    budget = {
        "primary": {
            "cpu": "2",
            "memory": "8Gi",
            "ephemeral-storage": "20Gi",
            "pods": "10",
        }
    }
    assert admission_budget([batch, chat], budget, {"primary"}) == {"newer"}
    chat["spec"]["priorityClassRef"]["kind"] = "PriorityClass"
    assert admission_budget([chat, batch], budget, {"primary"}) == {"older"}


def test_queue_uses_eviction_timestamp_and_uid_tie_break():
    first, second = workload("a"), workload("b")
    timestamp = "2026-01-01T00:00:00Z"
    for w in (first, second):
        w["metadata"]["creationTimestamp"] = timestamp
        w["spec"]["priority"] = 0
    budget = {
        "primary": {
            "cpu": "2",
            "memory": "8Gi",
            "ephemeral-storage": "20Gi",
            "pods": "10",
        }
    }
    assert admission_budget([second, first], budget, {"primary"}) == {"a"}
    first["status"]["conditions"].append(
        {
            "type": "Evicted",
            "status": "True",
            "reason": "AdmissionCheck",
            "lastTransitionTime": "2026-01-02T00:00:00Z",
        }
    )
    assert admission_budget([first, second], budget, {"primary"}) == {"b"}


def test_pending_priority_uses_awake_capacity_with_overflow_and_cancellation():
    first, objects, _ = fixture()
    second = deepcopy(first)
    second["metadata"]["name"] = "talos-worker-02"
    objects["nodes"].append(second)
    batch, chat = (
        pending("older"),
        interactive(pending("newer", hostname="talos-worker-02")),
    )
    batch["metadata"]["creationTimestamp"] = "2026-01-01T00:00:00Z"
    chat["metadata"]["creationTimestamp"] = "2026-01-02T00:00:00Z"
    objects["workloads"] = [batch, chat]
    capacity = {"cpu": "2", "memory": "8Gi", "ephemeral-storage": "20Gi", "pods": "10"}
    budgets = {"primary": capacity, "secondary": capacity}
    assert unreserved_demand(objects, budgets, awake={"secondary"}) == {
        "primary",
        "secondary",
    }
    assert unreserved_demand(
        objects, budgets, awake={"secondary"}, unavailable={"primary"}
    ) == {"secondary"}
    chat["spec"]["active"] = False
    assert unreserved_demand(objects, budgets, awake={"secondary"}) == {"secondary"}
    assert unreserved_demand(objects, budgets, awake={"primary"}) == {"primary"}
    assert unreserved_demand(objects, budgets) == {"primary"}


@pytest.mark.parametrize(
    "namespace,queue", [("homelab-jobs", "argo"), ("homelab-services", "homelab-background")]
)
def test_standard_demand_uses_reviewed_worker_capacity_after_headroom(namespace, queue):
    first, objects, _ = fixture()
    second = deepcopy(first)
    second["metadata"]["name"] = "talos-worker-02"
    objects["nodes"].append(second)
    batch = pending("standard", cpu="5")
    batch["metadata"]["namespace"] = namespace
    batch["spec"]["queueName"] = queue
    objects["workloads"] = [batch]
    sample = {"memory": "16Gi", "ephemeral-storage": "64Gi", "pods": "10"}
    budgets = {"primary": sample | {"cpu": "6"}, "secondary": sample | {"cpu": "8"}}
    reserve = {"cpu": "2", "memory": "4Gi", "ephemeral-storage": "10Gi", "pods": "1"}
    headroom = dict.fromkeys(budgets, reserve)

    assert unreserved_demand(objects, budgets, awake={"primary"}) == {"primary"}
    assert unreserved_demand(objects, budgets, awake={"primary"}, headroom=headroom) == {
        "secondary"
    }
    assert unreserved_demand(
        objects, budgets, headroom=headroom, unavailable={"secondary"},
    ) == set()
    profiles = {"talos-worker-02": sample | {"cpu": "6"}}
    assert unreserved_demand(
        objects, budgets, headroom=headroom, profiles=profiles,
    ) == set()


def test_only_marked_interactive_podsets_wake_into_unoccupied_protected_capacity():
    node, objects, _ = fixture()
    existing = workload("standard-reservation", cpu="6")
    chat = interactive(pending("chat", hostname="talos-worker-01"))
    chat["metadata"]["namespace"] = "homelab-services"
    chat["spec"]["queueName"] = "homelab-interactive"
    spec = chat["spec"]["podSets"][0]["template"]["spec"]
    objects["workloads"] = [existing, chat]
    budgets = {"primary": {"cpu": "8", "memory": "16Gi", "ephemeral-storage": "64Gi", "pods": "10"}}
    headroom = {"primary": {"cpu": "2", "memory": "4Gi", "ephemeral-storage": "10Gi", "pods": "1"}}

    assert unreserved_demand(objects, budgets, headroom=headroom) == set()
    spec["tolerations"] = [{"operator": "Exists"}]
    assert unreserved_demand(objects, budgets, headroom=headroom) == set()
    spec["tolerations"] = [{"key": PROTECTED_TAINT, "value": "true", "effect": "NoSchedule"}]
    assert unreserved_demand(objects, budgets, headroom=headroom) == {"primary"}
    chat["spec"]["queueName"] = "homelab-background"
    assert unreserved_demand(objects, budgets, headroom=headroom) == set()
    chat["spec"]["queueName"] = "homelab-interactive"

    # Older standard reservations can remain above the new standard cap.
    assignment = existing["status"]["admission"]["podSetAssignments"][0]
    assignment["resourceUsage"]["cpu"] = "7"
    assert unreserved_demand(objects, budgets, headroom=headroom) == set()
    spec["containers"][0]["resources"]["requests"]["cpu"] = "1"
    assert unreserved_demand(objects, budgets, headroom=headroom) == {"primary"}

    from homelab_capacity.roles import SERVICE_HOST

    node["spec"] = {"unschedulable": True}
    node["metadata"]["uid"] = "worker-01"
    node["metadata"]["annotations"] = {
        "homelab.tfdraw.dev/power-intent": "sleep",
        "homelab.tfdraw.dev/power-operation": "owned-sleep",
    }
    sleep_records = {
        "primary": {
            "phase": "quiesced",
            "service_host": SERVICE_HOST,
            "id": "owned-sleep",
            "node": {"metadata": {"uid": "worker-01"}},
        }
    }
    assert unreserved_demand(objects, budgets, headroom=headroom) == set()
    assert unreserved_demand(
        objects, budgets, headroom=headroom, sleep_records=sleep_records
    ) == {"primary"}
    node["metadata"]["annotations"]["homelab.tfdraw.dev/power-operation"] = "stale"
    assert unreserved_demand(
        objects, budgets, headroom=headroom, sleep_records=sleep_records
    ) == set()


@pytest.mark.parametrize(
    "awake,paused,cordon,expected,reserve_secondary",
    [
        ({"primary"}, set(), "owned", [], False),
        ({"secondary"}, set(), "owned", [], False),
        (set(), set(), "owned", ["secondary"], False),
        (set(), {"secondary"}, "owned", ["primary"], False),
        (set(), {"primary", "secondary"}, "owned", [], False),
        (set(), set(), "uncordoned", ["secondary"], False),
        (set(), set(), "operator", [], False),
        (set(), set(), "missing-record", [], False),
        (set(), set(), "wrong-operation", [], False),
        (set(), set(), "wrong-node", [], False),
        (set(), set(), "completed-record", [], False),
        ({"primary"}, set(), "owned", [], True),
        ({"primary"}, {"secondary"}, "owned", [], True),
    ],
)
def test_coordinator_restarts_with_measured_budgets_and_wakes_only_when_needed(
    tmp_path, monkeypatch, awake, paused, cordon, expected, reserve_secondary
):
    from time import time
    from types import SimpleNamespace

    from homelab_capacity import kueue
    from homelab_capacity.coordinator import Coordinator
    from homelab_capacity.journal import Journal
    from homelab_capacity.lifecycle import Observation

    monkeypatch.setattr(kueue, "WAKE_ORDER", ("secondary", "primary"))
    first, objects, _ = fixture()
    second = deepcopy(first)
    second["metadata"]["name"] = "talos-worker-02"
    objects["nodes"].append(second)
    objects.update(leases=[], workloads=[interactive(pending("chat"))])
    if reserve_secondary:
        reserved = workload("protected")
        assignment = reserved["status"]["admission"]["podSetAssignments"][0]
        assignment["flavors"] = dict.fromkeys(
            assignment["flavors"], "homelab-secondary-protected"
        )
        objects["workloads"].append(reserved)
    journal = Journal(str(tmp_path))
    quota = dict(first["status"]["allocatable"])
    for host, node in zip(("primary", "secondary"), (first, second), strict=True):
        node["metadata"]["uid"] = host
        journal.write(host + ".json", {"paused": host in paused})
        journal.write(host + "-capacity.json", {"quotas": quota, "observed_at": time()})
        if host in awake or cordon == "uncordoned":
            continue
        node["spec"] = {"unschedulable": True}
        if cordon != "operator":
            node["metadata"]["annotations"] = {
                "homelab.tfdraw.dev/power-intent": "sleep",
                "homelab.tfdraw.dev/power-operation": (
                    "different-operation" if cordon == "wrong-operation" else host + "-sleep"
                ),
            }
        if cordon != "missing-record":
            journal.write(host + "-platform.json", {
                "phase": "complete" if cordon == "completed-record" else "quiesced",
                "service_host": kueue.SERVICE_HOST,
                "id": host + "-sleep",
                "node": {"metadata": {"uid": "different-node" if cordon == "wrong-node" else host}},
            })
    api = SimpleNamespace(
        inventory=lambda: objects,
        get=lambda *_: {
            "spec": {"controllerName": kueue.CONTROLLER},
            "status": {"conditions": [{"type": "Active", "status": "True"}]},
        },
        patch=lambda *_, **_kwargs: None,
    )
    controller = Coordinator(
        {
            "modes": {"primary": "wake", "secondary": "wake"},
            "capacity": {"pool": {"dynamic": True}},
        },
        kube=api,
        management=SimpleNamespace(),
        journal=journal,
    )
    monkeypatch.setattr(
        controller,
        "observation",
        lambda host, _: Observation(
            power="on" if host in awake else "off",
            identity_ok=True,
            ready=host in awake,
            complete=True,
        ),
    )
    effects, advertised = [], {}
    monkeypatch.setattr(controller, "effect", lambda host, *_: effects.append(host))
    monkeypatch.setattr(
        kueue, "reconcile_quotas", lambda _, budgets, **_kwargs: advertised.update(budgets)
    )
    controller.tick()
    assert effects == expected
    expected_advertised = {
        host: quota if host in awake else {} for host in ("primary", "secondary")
    }
    if reserve_secondary and "secondary" not in paused:
        expected_advertised["secondary"] = quota
    assert advertised == expected_advertised


def test_unavailable_nexus_blocks_arc_without_blocking_other_reservations():
    compute, runner = workload("compute"), workload("runner")
    runner["metadata"]["namespace"] = "arc-runners"
    quota = {"cpu": "4", "memory": "8Gi", "ephemeral-storage": "20Gi", "pods": "10"}
    assert admission_budget(
        [runner, compute], {"primary": quota}, {"primary"}, registry_ready=False
    ) == {"compute"}
    patch = admission_patch(runner, {"primary"}, registry_ready=False)
    check = patch[-1]["value"][0]
    assert check["state"] == "Pending"
    assert check["message"] == "Waiting for: ARC registry"
