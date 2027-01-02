from copy import deepcopy
from decimal import Decimal

import pytest

from homelab_capacity.feasibility import available_budget, placement, podset_requests
from homelab_capacity.kueue import unreserved_demand


PRIMARY = "talos-worker-01"
SECONDARY = "talos-worker-02"
LIMITS = {"cpu": "37950m", "memory": "90Gi", "ephemeral-storage": "230Gi", "pods": "100"}


def node(name):
    return {"metadata": {"name": name}, "status": {"allocatable": LIMITS.copy()}}


def podset(cpu="1", name=None, *, count=1, requests=None):
    return {
        "count": count,
        "template": {"spec": {
            "containers": [{"resources": {"requests": {"cpu": cpu} | (requests or {})}}],
            **({"nodeSelector": {"kubernetes.io/hostname": name}} if name else {}),
        }},
    }


def pending(*sets):
    return {
        "metadata": {"namespace": "homelab-jobs", "uid": "queued"},
        "spec": {"queueName": "argo", "podSets": list(sets)},
    }


def inventory(*workloads):
    return {"nodes": [node(PRIMARY), node(SECONDARY)], "workloads": list(workloads)}


@pytest.mark.parametrize("pod", [
    podset("48"),
    podset("20", count=2),
    podset(name="control-plane"),
    podset(requests={"nvidia.com/gpu": "1"}),
    podset(requests={"ephemeral-storage": "240Gi"}),
    podset(requests={"memory": "91Gi"}),
])
def test_impossible_requests_do_not_wake(pod):
    assert not unreserved_demand(inventory(pending(pod)), {"primary": LIMITS, "secondary": LIMITS})


def test_conflicting_placement_single_worker_and_asymmetric_budgets():
    demand = pending(podset("31", SECONDARY))
    assert unreserved_demand(inventory(demand), {"primary": LIMITS, "secondary": LIMITS}) == {"secondary"}
    reduced = LIMITS | {"cpu": "30"}
    assert not unreserved_demand(inventory(demand), {"primary": LIMITS, "secondary": reduced})
    assert not unreserved_demand(inventory(demand), {"primary": LIMITS, "secondary": LIMITS},
                                 unavailable={"secondary"})


def test_group_sets_use_independent_bounded_workers():
    left = podset("25", PRIMARY)
    right = podset("25", SECONDARY)
    assert unreserved_demand(inventory(pending(left, right)), {
        "primary": LIMITS, "secondary": LIMITS
    }) == {"primary", "secondary"}
    assert not unreserved_demand(inventory(pending(left, podset("25", PRIMARY))), {
        "primary": LIMITS, "secondary": LIMITS
    })


def test_held_for_pressure_or_unknown_until_inventory_update():
    demand = pending(podset(name=SECONDARY))
    observed = inventory(demand)
    assert not unreserved_demand(observed, {})
    assert not unreserved_demand(observed, {"primary": LIMITS})
    assert unreserved_demand(observed, {"secondary": LIMITS}) == {"secondary"}
    observed["nodes"][1]["status"]["conditions"] = [{"type": "MemoryPressure", "status": "True"}]
    assert not unreserved_demand(observed, {"secondary": LIMITS})
    observed["nodes"][1]["status"]["conditions"][0]["status"] = "False"
    assert unreserved_demand(observed, {"secondary": LIMITS}) == {"secondary"}


def test_hardware_change_cannot_authorize_stale_larger_budget():
    demand = pending(podset("32", SECONDARY))
    observed = inventory(demand)
    observed["nodes"][1]["status"]["allocatable"]["cpu"] = "30"
    assert not unreserved_demand(observed, {"secondary": LIMITS})


def test_busy_workers_hold_until_required_budget_returns():
    reservation = deepcopy(pending())
    reservation["status"] = {"admission": {
        "clusterQueue": "homelab-compute",
        "podSetAssignments": [{"flavors": {"cpu": "homelab-secondary"}, "resourceUsage": {"cpu": "10"}}]
    }}
    demand = pending(podset("32", SECONDARY))
    assert not unreserved_demand(inventory(reservation, demand), {"secondary": LIMITS})
    assert unreserved_demand(inventory(demand), {"secondary": LIMITS}) == {"secondary"}


def test_requests_account_for_ordered_init_sidecars_overhead_and_partial_admission():
    item = podset("1", count=3)
    item["minCount"] = 2
    item["template"]["spec"].update(
        initContainers=[
            {"resources": {"requests": {"cpu": "1"}}, "restartPolicy": "Always"},
            {"resources": {"requests": {"cpu": "2"}}},
        ],
        overhead={"cpu": "250m"},
    )
    demand = podset_requests(item)
    assert demand["cpu"] == Decimal("6.5")
    assert demand["pods"] == 2
    assert placement([item], {"a": node(PRIMARY)}, {"a": available_budget(LIMITS)}) is not None


def test_arc_dependency_cannot_wake_operator_cordoned_service_host(monkeypatch):
    from homelab_capacity import kueue

    monkeypatch.setattr(kueue, "SERVICE_HOST", "primary")
    runner = pending(podset(name=SECONDARY))
    runner["metadata"]["namespace"] = "arc-runners"
    runner["spec"]["queueName"] = "ci"
    objects = inventory(runner)
    budgets = {"secondary": LIMITS}
    assert unreserved_demand(objects, budgets) == {"primary", "secondary"}
    objects["nodes"][0]["spec"] = {"unschedulable": True}
    assert not unreserved_demand(objects, budgets)
