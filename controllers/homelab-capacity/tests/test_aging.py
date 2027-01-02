from homelab_capacity.aging import (
    JOURNAL,
    Thresholds,
    WaitingBatch,
    fits,
    plan_protection,
)
from homelab_capacity.capacity import quantity
from homelab_capacity.journal import Journal


def resources(cpu=0, memory=0, scratch=0, pods=0):
    return {
        "cpu": quantity(cpu),
        "memory": quantity(memory),
        "ephemeral-storage": quantity(scratch),
        "pods": quantity(pods),
    }


def test_backfill_and_protect_only_worker_02_as_capacity_drains(tmp_path):
    journal = Journal(tmp_path)
    large = WaitingBatch("large", resources(24, "40Gi", "20Gi", 1), 0, ("02", "01"))
    # These are standard capacities after the separate interactive share.
    budgets = {
        "02": resources(30, "64Gi", "80Gi", 70),
        "01": resources(16, "80Gi", "100Gi", 100),
    }
    running = {"02": resources(18, "10Gi", "4Gi", 3)}
    assert plan_protection(journal, [large], budgets, running, set(), now=0) is None
    assert not fits(large.requests, resources(12, "54Gi", "76Gi", 67))
    backfill = 12
    for request in (4, 2, 1, 2):
        assert request <= backfill
        backfill -= request
    assert backfill == 3
    running["02"] = resources(27, "10Gi", "4Gi", 7)

    # New coordinator process reads the original first-eligible time.
    journal = Journal(tmp_path)
    selected = plan_protection(journal, [large], budgets, running, set(), now=600)
    assert (selected.uid, selected.worker, selected.protected) == ("large", "02", False)
    assert selected.batch_free["02"]["cpu"] == 3
    for at, usage in [(1200, 27), (1600, 15), (1850, 8), (1900, 6)]:
        running["02"]["cpu"] = quantity(usage)
        plan = plan_protection(journal, [large], budgets, running, set(), now=at)
        assert plan.protected
        assert plan.batch_free["02"]["cpu"] == 0
        assert plan.batch_free["02"]["memory"] == quantity("14Gi")
        assert plan.batch_free["02"]["ephemeral-storage"] == quantity("56Gi")
        assert plan.batch_free["01"] == budgets["01"]
        assert not fits(resources(1), plan.batch_free["02"])
        assert fits(resources(1), plan.batch_free["01"])
    assert plan.ready
    assert plan.missed_target
    assert journal.read(JOURNAL)["lastMissedTarget"]["blockingResources"] == ["cpu"]

    # The full 24-CPU claim replaces the hold. Completion releases that claim.
    running["02"]["cpu"] += quantity(24)
    assert (
        plan_protection(journal, [large], budgets, running, {"large"}, now=1901) is None
    )
    assert journal.read(JOURNAL)["firstEligible"] == {}
    assert journal.read(JOURNAL)["lastMissedTarget"]["uid"] == "large"
    small = WaitingBatch("small", resources(2), 1902, ("02",))
    running["02"]["cpu"] -= large.requests["cpu"]
    assert plan_protection(journal, [small], budgets, running, set(), now=2502) is None


def test_only_continuously_feasible_active_batch_can_hold(tmp_path):
    journal = Journal(tmp_path)
    budgets = {"02": resources(30), "01": resources(28)}
    running = {"02": resources(25), "01": resources(25)}
    latest = WaitingBatch("a-newer", resources(23), 2, ("02", "01"))
    oldest = WaitingBatch("z-older", resources(24), 1, ("02", "01"))
    impossible = WaitingBatch("impossible", resources(31), 0, ("02", "01"))
    blocked = WaitingBatch("dependency", resources(22), 0, ())
    candidates = [latest, oldest, impossible, blocked]
    thresholds = Thresholds(select=1, protect=2, alert=3)
    assert (
        plan_protection(
            journal, candidates, budgets, running, set(), now=0, thresholds=thresholds
        )
        is None
    )
    assert journal.read(JOURNAL)["firstEligible"] == {"a-newer": 0, "z-older": 0}

    plan = plan_protection(
        journal, candidates, budgets, running, set(), now=2, thresholds=thresholds
    )
    assert (plan.uid, plan.worker) == ("z-older", "02")

    # Maintenance removes 02 from the authorized snapshot without waking it.
    budgets.pop("02")
    plan = plan_protection(
        journal, candidates, budgets, running, set(), now=3, thresholds=thresholds
    )
    assert (plan.uid, plan.worker) == ("z-older", "01")

    # Losing eligibility or being canceled/expired releases the selection.
    candidates.remove(oldest)
    plan = plan_protection(
        journal, candidates, budgets, running, set(), now=4, thresholds=thresholds
    )
    assert (plan.uid, plan.worker) == ("a-newer", "01")
    assert (
        plan_protection(
            journal, [], budgets, running, set(), now=5, thresholds=thresholds
        )
        is None
    )
    assert (
        plan_protection(
            journal, [latest], budgets, running, set(), now=6, thresholds=thresholds
        )
        is None
    )
    assert journal.read(JOURNAL)["firstEligible"] == {"a-newer": 6}


def test_legacy_255_profile_cannot_protect_the_preferred_service_worker(tmp_path):
    # Sanitized observed nominal quotas before separate interactive headroom.
    budgets = {
        "02": resources("28.730", 76813115392, 1112881587537, 92),
        "01": resources("37.830", 117212614656, 253081254609, 107),
    }
    legacy = WaitingBatch("playground", resources("31.35", "77Gi", pods=1), 0, ("02",))
    assert not fits(legacy.requests, budgets["02"])
    assert fits(legacy.requests, budgets["01"])
    journal = Journal(tmp_path)
    assert plan_protection(journal, [legacy], budgets, {}, set(), now=0) is None
    assert plan_protection(journal, [legacy], budgets, {}, set(), now=1800) is None
    assert journal.read(JOURNAL)["firstEligible"] == {}


def test_observe_aging_uses_current_batch_budget_and_preserves_deadline(
    tmp_path, monkeypatch
):
    from homelab_capacity.aging import observe_batch_protection
    from homelab_capacity.config import INVENTORY
    from homelab_capacity.kueue import FLAVORS
    from homelab_capacity.roles import SERVICE_HOST

    host = SERVICE_HOST
    node_name = INVENTORY[host]["node"]
    standard = next(
        f for f, h in FLAVORS.items() if h == host and not f.endswith("-protected")
    )
    protected = f"{standard}-protected"
    monkeypatch.setitem(FLAVORS, protected, host)

    def pending(uid, cpu, *, namespace="homelab-jobs", queue="argo", priority=0):
        return {
            "metadata": {
                "uid": uid,
                "namespace": namespace,
                "creationTimestamp": "2026-01-01T00:00:00Z",
            },
            "spec": {
                "queueName": queue,
                "priority": priority,
                "podSets": [
                    {
                        "count": 1,
                        "template": {
                            "spec": {
                                "containers": [
                                    {"resources": {"requests": {"cpu": str(cpu)}}}
                                ]
                            }
                        },
                    }
                ],
            },
        }

    def reserved(uid, flavor, cpu):
        workload = pending(uid, cpu)
        workload["status"] = {
            "admission": {
                "clusterQueue": "homelab-compute",
                "podSetAssignments": [
                    {
                        "flavors": {"cpu": flavor, "pods": flavor},
                        "resourceUsage": {"cpu": str(cpu), "pods": "1"},
                    }
                ],
            }
        }
        return workload

    large = pending("eligible", 24)
    residents = (reserved("runner", standard, 8), reserved("protected", protected, 4))
    gated = pending("gated", 20)
    gated["metadata"]["annotations"] = {
        "kueue.x-k8s.io/admission-gated-by": "pending-external-dependency"
    }
    objects = {
        "nodes": [{"metadata": {"name": node_name}}],
        "workloads": [
            large,
            *residents,
            gated,
            pending("too-large-for-standard", 27),
            pending("needs-registry", 1, namespace="arc-runners", queue="ci"),
            pending(
                "interactive",
                1,
                namespace="homelab-services",
                queue="homelab-interactive",
                priority=1000,
            ),
        ],
    }
    budget = {host: resources(30, "80Gi", "90Gi", 100)}
    headroom = {host: resources(2, "6Gi", "4Gi", 4)}
    thresholds = Thresholds(select=1, protect=2, alert=3)

    def observe(at, *, budgets=budget):
        return observe_batch_protection(
            Journal(tmp_path),
            objects,
            budgets,
            registry_ready=False,
            headroom=headroom,
            now=at,
            thresholds=thresholds,
        )

    assert observe(0) is None
    journal = Journal(tmp_path)
    assert journal.read(JOURNAL)["firstEligible"] == {"eligible": 0}
    selected = observe(3)
    assert (selected.uid, selected.worker, selected.protected) == (
        "eligible",
        host,
        True,
    )
    assert selected.blocking_resources == ("cpu",)
    assert selected.batch_free[host]["cpu"] == 0
    assert selected.missed_target

    # The quota claim replaces the hold while both flavor reservations count.
    objects["workloads"][0] = reserved("eligible", standard, 24)
    assert observe(4) is None
    assert journal.read(JOURNAL)["firstEligible"] == {}
    objects["workloads"][0] = large
    assert observe(5, budgets={}) is None
    assert journal.read(JOURNAL)["firstEligible"] == {}
    assert observe(6) is None
    assert journal.read(JOURNAL)["firstEligible"] == {"eligible": 6}
