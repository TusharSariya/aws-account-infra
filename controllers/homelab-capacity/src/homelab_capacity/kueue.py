"""Kueue admission protocol for retained, bounded worker capacity."""

from datetime import UTC, datetime

from .config import INVENTORY
from .roles import SERVICE_HOST, WAKE_ORDER

CHECK = "homelab-host-ready"
CONTROLLER = "homelab.tfdraw.dev/retained-host-power"
FLAVORS = {"homelab-worker": "primary", "homelab-secondary": "secondary"}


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


def reconcile_quotas(kube, budgets):
    """Only runtime nominalQuota fields belong to this controller."""
    queue = kube.get("clusterqueues.kueue.x-k8s.io", "homelab-compute")
    operations = []
    for gi, group in enumerate(queue["spec"]["resourceGroups"]):
        for fi, flavor in enumerate(group["flavors"]):
            host = FLAVORS[flavor["name"]]
            for ri, resource in enumerate(flavor["resources"]):
                value = budgets.get(host, {}).get(resource["name"], "0")
                if str(resource["nominalQuota"]) != value:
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
    from .capacity import quantity
    from .effective import RESOURCES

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


def owns_sleep_cordon(node, record):
    metadata = node["metadata"]
    annotations = metadata.get("annotations", {})
    return (
        record.get("phase") == "quiesced"
        and record.get("service_host", "primary") == SERVICE_HOST
        and bool(record.get("id"))
        and annotations.get("homelab.tfdraw.dev/power-intent") == "sleep"
        and annotations.get("homelab.tfdraw.dev/power-operation") == record["id"]
        and bool(metadata.get("uid"))
        and record.get("node", {}).get("metadata", {}).get("uid") == metadata["uid"]
    )


def unreserved_demand(
    objects,
    potential,
    *,
    unavailable=frozenset(),
    awake=frozenset(),
    recovering=frozenset(),
    profiles=None,
    sleep_records=None,
):
    """Wake only when reviewed placement and a measured budget both fit."""
    from .capacity import quantity
    from .feasibility import available_budget, placement

    nodes = {node["metadata"]["name"]: node for node in objects["nodes"]}
    workers, free = {}, {}
    blocked = set(unavailable)
    ordered_hosts = sorted(WAKE_ORDER, key=lambda host: (host not in awake, host not in recovering))
    for host in ordered_hosts:
        name = INVENTORY[host]["node"]
        node, sample = nodes.get(name), potential.get(host)
        if host in blocked or not node:
            continue
        if node.get("spec", {}).get("unschedulable") and not owns_sleep_cordon(
            node, (sleep_records or {}).get(host, {})
        ):
            blocked.add(host)
            continue
        if not sample:
            continue
        status = node.get("status", {})
        if any(
            condition["type"] in {"MemoryPressure", "DiskPressure", "PIDPressure"}
            and condition["status"] == "True"
            for condition in status.get("conditions", [])
        ):
            continue
        budget = available_budget(sample)
        reviewed = (profiles or {}).get(name, {})
        allocatable = status.get("allocatable", {})
        for resource in budget:
            ceiling = min(
                quantity(bound[resource])
                for bound in (sample, reviewed, allocatable)
                if resource in bound
            )
            budget[resource] = ceiling
        workers[host], free[host] = node, budget

    for workload in objects["workloads"]:
        if not owned(workload) or finished(workload):
            continue
        for assignment in workload["status"]["admission"].get("podSetAssignments", []):
            for resource, flavor in assignment.get("flavors", {}).items():
                host = FLAVORS.get(flavor)
                budget = free.get(host, {})
                if resource in budget:
                    budget[resource] -= quantity(
                        assignment.get("resourceUsage", {}).get(
                            resource, assignment.get("count", 1) if resource == "pods" else 0
                        )
                    )

    demand = set()
    pending = (workload for workload in objects["workloads"] if pending_hosts(workload))
    for workload in sorted(pending, key=queue_order):
        ci = workload["metadata"]["namespace"] == "arc-runners"
        if ci and SERVICE_HOST in blocked:
            continue
        podsets = workload.get("spec", {}).get("podSets", [])
        after = placement(podsets, workers, free)
        if after is None:
            continue
        demand.update(host for host in workers if after[host] is not free[host])
        if ci:
            demand.add(SERVICE_HOST)
        free = after
    return demand
