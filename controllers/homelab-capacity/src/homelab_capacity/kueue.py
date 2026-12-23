"""Kueue admission protocol for retained, bounded worker capacity."""

from datetime import UTC, datetime
from decimal import Decimal

from .capacity import quantity
from .config import INVENTORY
from .effective import RESOURCES
from .roles import SERVICE_HOST, WAKE_ORDER

CHECK = "homelab-host-ready"
CONTROLLER = "homelab.tfdraw.dev/retained-host-power"
STANDARD_FLAVORS = {"homelab-worker": "primary", "homelab-secondary": "secondary"}
PROTECTED_FLAVORS = {
    f"{flavor}-protected": host for flavor, host in STANDARD_FLAVORS.items()
}
FLAVORS = STANDARD_FLAVORS | PROTECTED_FLAVORS


def queue_order(workload):
    """Match the retained queue's Kueue priority, requeue timestamp and UID order."""
    meta, spec = workload["metadata"], workload.get("spec", {})
    ref = spec.get("priorityClassRef") or {}
    interactive = (
        ref.get("name") == "homelab-interactive"
        and ref.get("group") == "kueue.x-k8s.io"
        and ref.get("kind") == "WorkloadPriorityClass"
        and spec.get("priority") == 1000
    )
    timestamp = meta.get("creationTimestamp", "")
    for condition in workload.get("status", {}).get("conditions", []):
        if (
            condition["type"] == "Evicted"
            and condition["status"] == "True"
            and condition.get("reason") in {"PodsReadyTimeout", "AdmissionCheck"}
        ):
            timestamp = condition.get("lastTransitionTime", timestamp)
            break
    # Kubernetes serializes these timestamps in UTC RFC 3339.
    return (-1000 if interactive else 0, timestamp, meta["uid"])


def finished(workload):
    return any(
        c["type"] == "Finished" and c["status"] == "True"
        for c in workload.get("status", {}).get("conditions", [])
    )


def owned(workload):
    """Only the retained-server queue is inside this controller's power domain."""
    return (
        workload.get("status", {}).get("admission", {}).get("clusterQueue")
        == "homelab-compute"
    )


def assigned_hosts(workload):
    if (
        not owned(workload)
        or finished(workload)
        or workload["metadata"].get("deletionTimestamp")
    ):
        return set()
    admission = workload.get("status", {}).get("admission")
    if not admission:
        return set()
    hosts = set()
    for assignment in admission.get("podSetAssignments", []):
        if assignment.get("count", 1) <= 0:
            continue
        for flavor in assignment.get("flavors", {}).values():
            if flavor not in FLAVORS:
                raise ValueError("Unregistered resource flavor: " + flavor)
            hosts.add(FLAVORS[flavor])
    return hosts


def dependencies(workload):
    hosts = assigned_hosts(workload)
    if hosts and workload["metadata"]["namespace"] == "arc-runners":
        hosts.add(SERVICE_HOST)  # Registry dependency follows the data.
    return hosts


def admission_patch(workload, ready_hosts, *, registry_ready=True):
    """CAS the entire status with UID/resourceVersion tests; preserve other checks."""
    import copy

    status = workload.get("status", {})
    checks = copy.deepcopy(status.get("admissionChecks", []))
    check = next((c for c in checks if c["name"] == CHECK), None)
    if not owned(workload) or not check or finished(workload):
        return None
    invalid = None
    try:
        needed = dependencies(workload)
    except ValueError as exc:
        needed, invalid = set(), str(exc)
    if not needed and not invalid:
        return None
    # Never evict already admitted work in response to a transient observation.
    if any(
        c["type"] == "Admitted" and c["status"] == "True"
        for c in status.get("conditions", [])
    ):
        return None
    waiting_for_registry = (
        workload["metadata"]["namespace"] == "arc-runners" and not registry_ready
    )
    state = (
        "Ready"
        if not invalid and needed <= ready_hosts and not waiting_for_registry
        else "Pending"
    )
    message = invalid or (
        "Worker and dependencies ready"
        if state == "Ready"
        else "Waiting for: "
        + ", ".join(
            sorted(
                (needed - ready_hosts)
                | ({"ARC registry"} if waiting_for_registry else set())
            )
        )
    )
    if check.get("state") == state and check.get("message") == message:
        return None
    check.update(
        state=state,
        message=message,
        lastTransitionTime=datetime.now(UTC).isoformat(),
    )
    return [
        {"op": "test", "path": "/metadata/uid", "value": workload["metadata"]["uid"]},
        {
            "op": "test",
            "path": "/metadata/resourceVersion",
            "value": workload["metadata"]["resourceVersion"],
        },
        {"op": "add", "path": "/status/admissionChecks", "value": checks},
    ]


def partition_quotas(queue, budgets, headroom):
    """Partition one physical capacity budget across the flavors on each worker."""
    nominal = {
        flavor["name"]: {
            resource["name"]: quantity(resource["nominalQuota"])
            for resource in flavor["resources"]
        }
        for group in queue["spec"]["resourceGroups"]
        for flavor in group["flavors"]
    }
    status = queue.get("status", {})
    observed = any(
        condition["type"] == "Active"
        and condition.get("observedGeneration") == queue["metadata"].get("generation")
        for condition in status.get("conditions", [])
    )
    reserved = {
        flavor["name"]: {
            resource["name"]: quantity(resource.get("total", 0))
            for resource in flavor["resources"]
        }
        for flavor in status.get("flavorsReservation", [])
    }
    values = {}
    for standard, host in STANDARD_FLAVORS.items():
        if standard not in nominal:
            continue
        protected = f"{standard}-protected"
        budget = budgets.get(host, {})
        if protected not in nominal:
            values[standard] = budget
            continue
        for flavor in (standard, protected):
            values[flavor] = {}
        if not budget:
            continue
        total = {resource: quantity(budget.get(resource, 0)) for resource in RESOURCES}
        usage = {
            flavor: {
                resource: reserved.get(flavor, {}).get(resource, Decimal(0))
                for resource in RESOURCES
            }
            for flavor in (standard, protected)
        }
        if any(usage[standard][r] + usage[protected][r] > total[r] for r in RESOURCES):
            continue
        target_protected = {
            r: min(total[r], quantity(headroom.get(host, {}).get(r, 0)))
            for r in RESOURCES
        }
        target_standard = {r: total[r] - target_protected[r] for r in RESOURCES}
        for flavor, other, target in (
            (standard, protected, target_standard),
            (protected, standard, target_protected),
        ):
            for r in RESOURCES:
                # Retain room for both previously granted quota and existing reservations.
                # Only transfer room after Kueue has observed the smaller earlier quota.
                occupied = max(nominal[other][r], usage[other][r])
                safe = max(Decimal(0), min(target[r], total[r] - occupied))
                values[flavor][r] = format(
                    safe if observed else min(safe, nominal[flavor][r]), "f"
                )
    return values


def reconcile_quotas(kube, budgets, headroom=None):
    """Only runtime nominalQuota fields belong to this controller."""
    queue = kube.get("clusterqueues.kueue.x-k8s.io", "homelab-compute")
    values = partition_quotas(queue, budgets, headroom or {})
    operations = []
    for gi, group in enumerate(queue["spec"]["resourceGroups"]):
        for fi, flavor in enumerate(group["flavors"]):
            for ri, resource in enumerate(flavor["resources"]):
                value = values[flavor["name"]].get(resource["name"], "0")
                if quantity(resource["nominalQuota"]) != quantity(value):
                    operations.append(
                        {
                            "op": "replace",
                            "path": f"/spec/resourceGroups/{gi}/flavors/{fi}/resources/{ri}/nominalQuota",
                            "value": value,
                        }
                    )
    if operations:
        kube.guarded("clusterqueues.kueue.x-k8s.io", queue, operations)


def pending_hosts(workload):
    """Wake only explicitly registered local queues, even before reservation.

    Node selectors/required affinity remain authoritative at Kueue admission.
    ARC demand includes its registry dependency.
    """
    if (
        finished(workload)
        or workload["metadata"].get("deletionTimestamp")
        or workload.get("status", {}).get("admission")
        or workload.get("spec", {}).get("active") is False
    ):
        return set()
    key = (workload["metadata"]["namespace"], workload.get("spec", {}).get("queueName"))
    if key not in {
        ("arc-runners", "ci"),
        ("homelab-jobs", "argo"),
        ("homelab-models", "ai"),
        ("homelab-services", "homelab-interactive"),
        ("homelab-services", "homelab-background"),
    }:
        return set()
    selectors = [
        p["template"]["spec"].get("nodeSelector", {}).get("kubernetes.io/hostname")
        for p in workload.get("spec", {}).get("podSets", [])
    ]
    forced = {host for host, node in INVENTORY.items() if node["node"] in selectors}
    if key[0] in {"arc-runners", "homelab-models"} or not forced:
        forced.add(SERVICE_HOST)
    return forced


def admission_budget(workloads, budgets, ready, *, registry_ready=True):
    """Select fitting reservations against this tick's capacity before readiness.

    Kueue normally accounts for these resources. Rechecking closes the window
    between a service commitment increase and old reservations being admitted.
    """
    available = {
        h: {r: quantity(budgets.get(h, {}).get(r, "0")) for r in RESOURCES}
        for h in ready
    }

    def usage(w):
        totals = {}
        for assignment in (
            w.get("status", {}).get("admission", {}).get("podSetAssignments", [])
        ):
            flavors = assignment.get("flavors", {})
            hosts = {FLAVORS[f] for f in flavors.values()}
            if len(hosts) != 1:
                raise ValueError("All resources must use one registered worker")
            host = next(iter(hosts))
            amounts = totals.setdefault(host, {r: quantity("0") for r in RESOURCES})
            for r in RESOURCES:
                amounts[r] += quantity(
                    assignment.get("resourceUsage", {}).get(
                        r, assignment.get("count", 1) if r == "pods" else "0"
                    )
                )
        return totals

    candidates = []
    for w in workloads:
        if not owned(w) or finished(w):
            continue
        if any(
            c["type"] == "Admitted" and c["status"] == "True"
            for c in w.get("status", {}).get("conditions", [])
        ):
            for host, amounts in usage(w).items():
                if host in available:
                    for r, amount in amounts.items():
                        available[host][r] -= amount
        elif not w["metadata"].get("deletionTimestamp"):
            candidates.append(w)
    allowed = set()
    for w in sorted(candidates, key=queue_order):
        demand = usage(w)
        if (
            demand
            and dependencies(w) <= ready
            and (w["metadata"]["namespace"] != "arc-runners" or registry_ready)
            and all(
                h in available and all(v <= available[h][r] for r, v in amounts.items())
                for h, amounts in demand.items()
            )
        ):
            allowed.add(w["metadata"]["uid"])
            for h, amounts in demand.items():
                for r, v in amounts.items():
                    available[h][r] -= v
    return allowed


def unreserved_demand(
    objects,
    potential,
    *,
    unavailable=frozenset(),
    awake=frozenset(),
    recovering=frozenset(),
):
    """Prefer fitting awake hosts, then sleeping hosts in retained flavor order."""
    from .capacity import requests
    from .effective import eligible

    nodes = {
        host: next(
            (n for n in objects["nodes"] if n["metadata"]["name"] == entry["node"]),
            None,
        )
        for host, entry in INVENTORY.items()
    }
    free = {
        h: {r: quantity(potential.get(h, {}).get(r, "0")) for r in RESOURCES}
        for h in nodes
    }
    for w in objects["workloads"]:
        if not owned(w) or finished(w):
            continue
        for a in w.get("status", {}).get("admission", {}).get("podSetAssignments", []):
            for r in RESOURCES:
                flavor = a.get("flavors", {}).get(r)
                if flavor in FLAVORS:
                    free[FLAVORS[flavor]][r] -= quantity(
                        a.get("resourceUsage", {}).get(
                            r, a.get("count", 1) if r == "pods" else 0
                        )
                    )
    demand = set()
    pending = (w for w in objects["workloads"] if pending_hosts(w))
    for w in sorted(pending, key=queue_order):
        podsets = w.get("spec", {}).get("podSets", [])
        candidates = [
            h
            for h in WAKE_ORDER
            if h not in unavailable
            and nodes[h]
            and potential.get(h)
            and all(eligible(p["template"]["spec"], nodes[h]) for p in podsets)
        ]
        if not candidates:
            continue
        amounts = {
            r: sum(
                (
                    quantity(p.get("count", 1))
                    * (1 if r == "pods" else requests(p["template"], r))
                    for p in podsets
                ),
                quantity(0),
            )
            for r in RESOURCES
        }
        fits = [
            h for h in candidates if all(amounts[r] <= free[h][r] for r in RESOURCES)
        ]
        if not fits:
            continue
        host = min(fits, key=lambda h: (h not in awake, h not in recovering))
        if w["metadata"]["namespace"] == "arc-runners" and SERVICE_HOST in unavailable:
            continue
        demand.add(host)
        if w["metadata"]["namespace"] == "arc-runners":
            demand.add(SERVICE_HOST)
        for r in RESOURCES:
            free[host][r] -= amounts[r]
    return demand
