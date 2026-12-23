import copy

import pytest
from homelab_capacity.aging_native import GRANT, LANES, NAMESPACE
from homelab_capacity.aging_quota import (
    COHORT,
    COHORT_RESOURCE,
    QUEUE_RESOURCE,
    STANDARD_QUEUE,
    reclaim_native_grant,
    reconcile_shared_quotas,
)
from homelab_capacity.effective import RESOURCES
from homelab_capacity.kueue import CHECK, STANDARD_FLAVORS


def groups(flavors, *, limits=True):
    return [
        {
            "flavors": [
                {
                    "name": flavor,
                    "resources": [
                        {
                            "name": r,
                            "nominalQuota": "0",
                            **(
                                {"borrowingLimit": "0", "lendingLimit": "0"}
                                if limits
                                else {}
                            ),
                        }
                        for r in RESOURCES
                    ],
                }
                for flavor in flavors
            ],
        }
    ]


def resource(name, spec):
    return {
        "metadata": {
            "name": name,
            "generation": 1,
            "uid": name,
            "resourceVersion": "1",
        },
        "spec": spec,
        "status": {
            "conditions": [
                {"type": "Active", "status": "True", "observedGeneration": 1}
            ]
        },
    }


class FakeKube:
    def __init__(self):
        aliases = [f"{flavor}-protected" for flavor in STANDARD_FLAVORS]
        parent = resource(
            COHORT, {"resourceGroups": groups(STANDARD_FLAVORS, limits=False)}
        )

        def queue(name, flavors, stop):
            return resource(
                name,
                {
                    "cohortName": COHORT,
                    "stopPolicy": stop,
                    "admissionChecksStrategy": {"admissionChecks": [{"name": CHECK}]},
                    "resourceGroups": groups(flavors),
                },
            )

        self.objects = {
            (COHORT_RESOURCE, COHORT): parent,
            (QUEUE_RESOURCE, STANDARD_QUEUE): queue(
                STANDARD_QUEUE, [*STANDARD_FLAVORS, *aliases], "None"
            ),
        }
        self.objects.update(
            {
                (QUEUE_RESOURCE, LANES[worker]): queue(LANES[worker], [flavor], "Hold")
                for flavor, worker in STANDARD_FLAVORS.items()
            }
        )
        self.writes = []

    def get(self, kind, name=None):
        if name is None:
            return {
                "items": [
                    copy.deepcopy(obj)
                    for (k, _), obj in self.objects.items()
                    if kind == k
                ]
            }
        return copy.deepcopy(self.objects[(kind, name)])

    def guarded(self, kind, obj, operations):
        current = self.objects[(kind, obj["metadata"]["name"])]
        assert current["metadata"] == obj["metadata"]
        for op in operations:
            parent = current
            *keys, field = op["path"].strip("/").split("/")
            for key in keys:
                parent = parent[int(key)] if isinstance(parent, list) else parent[key]
            parent[field] = op["value"]
        current["metadata"]["generation"] += 1
        current["metadata"]["resourceVersion"] = str(current["metadata"]["generation"])
        current["status"]["conditions"] = [
            {
                "type": "Active",
                "status": "False"
                if current.get("spec", {}).get("stopPolicy") == "Hold"
                else "True",
                "observedGeneration": current["metadata"]["generation"],
            }
        ]
        self.writes.append((kind, obj["metadata"]["name"]))


def amounts(cpu, pods="100"):
    return {"cpu": cpu, "memory": "64Gi", "ephemeral-storage": "80Gi", "pods": pods}


def value(obj, flavor, key, r="cpu"):
    flavors = obj["spec"]["resourceGroups"][0]["flavors"]
    return next(
        q[key]
        for f in flavors
        if f["name"] == flavor
        for q in f["resources"]
        if q["name"] == r
    )


def test_shared_quota_only_arms_selected_worker_and_closes_on_maintenance():
    kube = FakeKube()
    budget = {"primary": amounts("16"), "secondary": amounts("32")}
    headroom = {host: {"cpu": "2", "pods": "4"} for host in budget}
    demand = {"cpu": "24", "memory": "40Gi", "ephemeral-storage": "20Gi", "pods": "1"}
    for tick in range(10):
        before = len(kube.writes)
        armed = reconcile_shared_quotas(
            kube, budget, headroom, selected="secondary", requests=demand
        )
        assert len(kube.writes) - before <= 1
        if armed:
            break
    assert armed
    parent, standard = (
        kube.get(COHORT_RESOURCE, COHORT),
        kube.get(QUEUE_RESOURCE, STANDARD_QUEUE),
    )
    lane = kube.get(QUEUE_RESOURCE, LANES["secondary"])
    assert value(parent, "homelab-secondary", "nominalQuota") == "30"
    assert value(standard, "homelab-secondary", "nominalQuota") == "0"
    assert value(standard, "homelab-secondary", "borrowingLimit") == "6"
    assert value(standard, "homelab-secondary-protected", "nominalQuota") == "2"
    assert value(standard, "homelab-worker", "borrowingLimit") == "14"
    assert value(lane, "homelab-secondary", "borrowingLimit") == "24"

    assert not reconcile_shared_quotas(kube, budget, headroom)
    assert kube.writes[-1] == (QUEUE_RESOURCE, LANES["secondary"])
    assert kube.get(QUEUE_RESOURCE, LANES["secondary"])["spec"]["stopPolicy"] == "Hold"
    for _ in range(5):
        reconcile_shared_quotas(kube, budget, headroom)
    assert (
        value(
            kube.get(QUEUE_RESOURCE, STANDARD_QUEUE),
            "homelab-secondary",
            "borrowingLimit",
        )
        == "30"
    )
    assert (
        value(
            kube.get(QUEUE_RESOURCE, LANES["secondary"]),
            "homelab-secondary",
            "borrowingLimit",
        )
        == "0"
    )


def test_shared_quota_rejects_an_additive_capacity_source():
    kube = FakeKube()
    kube.objects[(QUEUE_RESOURCE, "unexpected")] = resource(
        "unexpected", {"cohortName": COHORT}
    )
    with pytest.raises(ValueError, match="membership"):
        reconcile_shared_quotas(kube, {}, {})
    assert kube.writes == []


def test_cleanup_keeps_grant_through_stale_hold_and_owner_or_reservation():
    kube = FakeKube()
    lane = kube.get(QUEUE_RESOURCE, LANES["secondary"])
    grant = resource(GRANT, {})
    grant["metadata"]["namespace"] = NAMESPACE
    grant["data"] = {
        "jobUID": "job",
        "workloadUID": "workload",
        "queue": LANES["secondary"],
    }
    kube.objects[("configmaps", GRANT)] = copy.deepcopy(grant)
    objects = {"jobs": [], "workloads": []}
    assert not reclaim_native_grant(kube, lane, grant, objects)
    lane["status"]["conditions"][0]["status"] = "False"
    objects["jobs"] = [{"metadata": {"uid": "job"}}]
    assert not reclaim_native_grant(kube, lane, grant, objects)
    objects["jobs"].clear()
    objects["workloads"] = [
        {
            "metadata": {"uid": "another"},
            "status": {"admission": {"clusterQueue": LANES["secondary"]}},
        }
    ]
    assert not reclaim_native_grant(kube, lane, grant, objects)
    objects["workloads"].clear()
    assert reclaim_native_grant(kube, lane, grant, objects)
    assert kube.get("configmaps", GRANT)["data"] == {
        "jobUID": "",
        "workloadUID": "",
        "queue": "",
    }


def test_pending_admission_keeps_grant_until_admitted(monkeypatch):
    from unittest.mock import Mock

    from homelab_capacity import aging_quota

    queue = LANES["secondary"]
    kube = Mock()
    kube.get.return_value = {
        "data": {"jobUID": "job", "workloadUID": "workload", "queue": queue},
    }
    workload = {
        "metadata": {
            "namespace": NAMESPACE,
            "uid": "workload",
            "ownerReferences": [
                {
                    "apiVersion": "batch/v1",
                    "kind": "Job",
                    "controller": True,
                    "uid": "job",
                }
            ],
        },
        "spec": {
            "podSets": [
                {
                    "count": 1,
                    "template": {
                        "spec": {
                            "containers": [
                                {
                                    "resources": {"requests": {"cpu": "24"}},
                                }
                            ]
                        }
                    },
                }
            ]
        },
        "status": {"admission": {"clusterQueue": queue}},
    }
    objects = {
        "workloads": [workload],
        "jobs": [{"metadata": {"uid": "job"}, "spec": {"suspend": True}}],
    }
    writer = Mock(return_value=False)
    reclaim = Mock()
    monkeypatch.setattr(aging_quota, "reconcile_shared_quotas", writer)
    monkeypatch.setattr(aging_quota, "reclaim_native_grant", reclaim)
    aging_quota.reconcile_native_aging(kube, objects, {}, {}, None, {"secondary"})
    assert writer.call_args.kwargs["selected"] == "secondary"
    assert writer.call_args.kwargs["requests"]["cpu"] == 24
    reclaim.assert_not_called()

    workload["status"]["conditions"] = [{"type": "Admitted", "status": "True"}]
    aging_quota.reconcile_native_aging(kube, objects, {}, {}, None, {"secondary"})
    assert writer.call_args.kwargs["selected"] is None
    reclaim.assert_called_once()
