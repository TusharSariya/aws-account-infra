from homelab_capacity.kueue import CHECK, admission_patch, dependencies, pending_hosts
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
