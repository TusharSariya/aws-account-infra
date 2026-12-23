from homelab_capacity.effective import RESOURCES
from homelab_capacity.kueue import (
    CHECK,
    admission_patch,
    dependencies,
    partition_quotas,
    pending_hosts,
)
import pytest


def workload(flavor="homelab-secondary", namespace="arc-runners"):
    return {
        "metadata": {
            "namespace": namespace,
            "uid": "original",
            "resourceVersion": "12",
        },
        "status": {
            "admission": {
                "clusterQueue": "homelab-compute",
                "podSetAssignments": [{"flavors": {"cpu": flavor}}],
            },
            "admissionChecks": [{"name": CHECK, "state": "Pending"}],
        },
    }


def test_secondary_ci_waits_for_primary_nexus_too():
    w = workload()
    assert dependencies(w) == {"primary", "secondary"}
    assert admission_patch(w, {"secondary"})[-1]["value"][0]["state"] == "Pending"
    patch = admission_patch(w, {"primary", "secondary"})
    assert patch[0]["value"] == "original" and patch[1]["value"] == "12"
    assert patch[-1]["value"][0]["state"] == "Ready"


def test_portable_non_ci_can_use_secondary_alone():
    assert dependencies(workload(namespace="homelab-jobs")) == {"secondary"}


def test_unknown_flavor_blocks_instead_of_waking_wrong_host():
    with pytest.raises(ValueError, match="Unregistered"):
        dependencies(workload("unregistered"))


def test_finished_and_already_admitted_are_not_mutated():
    w = workload()
    w["status"]["conditions"] = [{"type": "Admitted", "status": "True"}]
    assert admission_patch(w, set()) is None
    w["status"]["conditions"] = [{"type": "Finished", "status": "True"}]
    assert dependencies(w) == set()


def test_foreign_desktop_queue_never_wakes_or_mutates():
    w = workload("desktop-gpu", namespace="homelab-inference")
    w["status"]["admission"]["clusterQueue"] = "desktop-compute"
    assert dependencies(w) == set()
    assert admission_patch(w, {"primary", "secondary"}) is None


def test_bad_owned_flavor_stays_pending_without_stopping_other_admissions():
    bad = workload("unregistered")
    assert (
        admission_patch(bad, {"primary", "secondary"})[-1]["value"][0]["state"]
        == "Pending"
    )
    assert (
        admission_patch(workload(), {"primary", "secondary"})[-1]["value"][0]["state"]
        == "Ready"
    )


@pytest.mark.parametrize("queue_name", ["homelab-interactive", "homelab-background"])
def test_registered_app_queues_report_pinned_worker_demand(queue_name):
    w = workload(namespace="homelab-services")
    w["status"] = {}
    w["spec"] = {
        "queueName": queue_name,
        "podSets": [{"template": {"spec": {"nodeSelector": {"kubernetes.io/hostname": "talos-worker-02"}}}}],
    }
    assert pending_hosts(w) == {"secondary"}
    w["spec"]["queueName"] = "other"
    assert pending_hosts(w) == set()


def quota_fixture(standard, protected, *, observed=True, reserved=()):
    flavors = {
        "homelab-worker": ("4", "8Gi", "8Gi", "8"),
        "homelab-secondary": standard,
        "homelab-secondary-protected": protected,
    }
    return {
        "metadata": {"generation": 5},
        "spec": {
            "resourceGroups": [
                {
                    "flavors": [
                        {
                            "name": flavor,
                            "resources": [
                                {"name": r, "nominalQuota": v}
                                for r, v in zip(RESOURCES, quotas)
                            ],
                        }
                        for flavor, quotas in flavors.items()
                        if quotas is not None
                    ],
                }
            ],
        },
        "status": {
            "conditions": [
                {"type": "Active", "observedGeneration": 5 if observed else 4}
            ],
            "flavorsReservation": [
                {"name": flavor, "resources": [{"name": "cpu", "total": cpu}]}
                for flavor, cpu in reserved
            ],
        },
    }


def test_protected_alias_has_same_physical_host():
    w = workload("homelab-secondary-protected", namespace="homelab-jobs")
    assert dependencies(w) == {"secondary"}
    assert admission_patch(w, {"secondary"})[-1]["value"][0]["state"] == "Ready"


def test_budget_transfer_waits_for_kueue_observation_after_standard_reduction():
    standard, protected = "homelab-secondary", "homelab-secondary-protected"
    total = ("8", "16Gi", "16Gi", "16")
    standard_target = ("6", "12Gi", "12Gi", "12")
    zero = ("0",) * 4
    budgets = {
        "primary": dict(zip(RESOURCES, ("4", "8Gi", "8Gi", "8"))),
        "secondary": dict(zip(RESOURCES, total)),
    }
    headroom = {"secondary": dict(zip(RESOURCES, ("2", "4Gi", "4Gi", "4")))}
    values = partition_quotas(quota_fixture(total, zero), budgets, headroom)
    assert values[standard] == dict(
        zip(RESOURCES, ("6", "12884901888", "12884901888", "12"))
    )
    assert values[protected] == dict.fromkeys(RESOURCES, "0")
    pending = quota_fixture(standard_target, zero, observed=False)
    assert partition_quotas(pending, budgets, headroom)[protected] == dict.fromkeys(
        RESOURCES, "0"
    )
    settled = quota_fixture(
        standard_target,
        zero,
        reserved=[(standard, "7")],
    )
    assert partition_quotas(settled, budgets, headroom)[protected]["cpu"] == "1"
    assert (
        partition_quotas(quota_fixture(standard_target, zero), budgets, headroom)[
            protected
        ]["cpu"]
        == "2"
    )
    assert values["homelab-worker"] == budgets["primary"]


def test_shrink_and_rollback_keep_existing_reservations_inside_worker_accounting():
    standard, protected = "homelab-secondary", "homelab-secondary-protected"
    standard_target, protected_target = (
        ("6", "12Gi", "12Gi", "12"),
        ("2", "4Gi", "4Gi", "4"),
    )
    queue = quota_fixture(
        standard_target,
        protected_target,
        reserved=[(standard, "5"), (protected, "2")],
    )
    total = {"secondary": dict(zip(RESOURCES, ("8", "16Gi", "16Gi", "16")))}
    values = partition_quotas(queue, total, {})
    assert values[standard]["cpu"] == "6"
    assert values[protected]["cpu"] == "0"
    total["secondary"]["cpu"] = "6"
    values = partition_quotas(queue, total, {})
    assert not values[standard] and not values[protected]
    values = partition_quotas(queue, {}, {})
    assert not values[standard] and not values[protected]


def test_no_alias_leaves_existing_quota_path_unchanged():
    total = {"secondary": dict(zip(RESOURCES, ("8", "16Gi", "16Gi", "16")))}
    queue = quota_fixture(("6", "12Gi", "12Gi", "12"), None)
    assert partition_quotas(queue, total, {})["homelab-secondary"] == total["secondary"]
