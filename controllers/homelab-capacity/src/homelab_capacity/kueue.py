"""Kueue admission protocol for retained, bounded worker capacity."""

import time
from collections import defaultdict
from datetime import UTC, datetime
from decimal import Decimal

from .aging_deployment import MODEL_NAMESPACE
from .aging_native import LANES
from .aging_native import NAMESPACE as AGING_NAMESPACE
from .capacity import quantity, requests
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
PROTECTED_TAINT = "homelab.tfdraw.dev/interactive-headroom"
STATELESS_POOL = "homelab.tfdraw.dev/stateless-compute"


def interactive_priority(workload):
    spec = workload.get("spec", {})
    ref = spec.get("priorityClassRef") or {}
    return (
        ref.get("name") == "homelab-interactive"
        and ref.get("group") == "kueue.x-k8s.io"
        and ref.get("kind") == "WorkloadPriorityClass"
        and spec.get("priority") == 1000
    )


def queue_order(workload):
    """Match the retained queue's Kueue priority, requeue timestamp and UID order."""
    meta = workload["metadata"]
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
    return (-1000 if interactive_priority(workload) else 0, timestamp, meta["uid"])


def interactive_headroom(pool):
    config = pool.get("interactiveHeadroom", {})
    return config.get("byWorker", {}) if config.get("flavorsEnabled") else {}


def protected_quota(total, requested):
    return {
        r: min(amount, quantity(requested.get(r, 0))) for r, amount in total.items()
    }


def finished(workload):
    return any(
        c["type"] == "Finished" and c["status"] == "True"
        for c in workload.get("status", {}).get("conditions", [])
    )


def owned(workload):
    """Only the retained-server queue is inside this controller's power domain."""
    assigned = workload.get("status", {}).get("admission", {}).get("clusterQueue")
    return assigned == "homelab-compute" or (
        assigned in LANES.values()
        and workload["metadata"].get("namespace") in {AGING_NAMESPACE, MODEL_NAMESPACE}
        and workload.get("spec", {}).get("queueName") == assigned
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
        target_protected = protected_quota(total, headroom.get(host, {}))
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
    if queue["spec"].get("cohortName"):
        raise ValueError("Standalone quota writer cannot manage a shared ClusterQueue")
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
    if key[0] in {AGING_NAMESPACE, MODEL_NAMESPACE} and key[1] in LANES.values():
        return {host for host, queue in LANES.items() if queue == key[1]}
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


def tolerates_interactive_headroom(template):
    return any(
        toleration.get("key") == PROTECTED_TAINT
        and toleration.get("operator", "Equal") == "Equal"
        and toleration.get("value") == "true"
        and toleration.get("effect") == "NoSchedule"
        for toleration in template["spec"].get("tolerations", [])
    )


def reservation_usage(workloads):
    usage = defaultdict(lambda: defaultdict(Decimal))
    for workload in workloads:
        if not owned(workload) or finished(workload):
            continue
        for assignment in workload["status"]["admission"].get("podSetAssignments", []):
            for resource, flavor in assignment.get("flavors", {}).items():
                if flavor not in FLAVORS:
                    continue
                usage[flavor][resource] += quantity(
                    assignment.get("resourceUsage", {}).get(
                        resource,
                        assignment.get("count", 1) if resource == "pods" else 0,
                    )
                )
    return usage


def free_flavor_capacity(standard, budget, headroom, usage):
    protected = f"{standard}-protected"
    reserve = protected_quota(budget, headroom)
    # Older reservations can consume spare capacity from the other partition.
    # Charge each reservation once when calculating the remaining flavor quotas.
    return {
        flavor: {
            r: total - max(other_quota[r], usage[other][r]) - usage[flavor][r]
            for r, total in budget.items()
        }
        for flavor, other, other_quota in (
            (protected, standard, {r: budget[r] - reserve[r] for r in budget}),
            (standard, protected, reserve),
        )
    }


def interactive_fits(host, template, budget, headroom, usage):
    if not all(resource in budget for resource in RESOURCES):
        return False
    standard = next(
        flavor for flavor, worker in STANDARD_FLAVORS.items() if worker == host
    )
    free = free_flavor_capacity(standard, budget, headroom, usage)
    return any(
        (flavor not in PROTECTED_FLAVORS or tolerates_interactive_headroom(template))
        and all(
            (1 if resource == "pods" else requests(template, resource))
            <= available[resource]
            for resource in RESOURCES
        )
        for flavor, available in free.items()
    )


def startup_budgets(control, workers, observations):
    """Return fresh awake budgets before eligible workers' safe pre-sleep budgets."""
    awake, sleeping = [], []
    pool = control.config.get("capacity", {}).get("pool", {})
    for host in WAKE_ORDER:
        obs, node = observations.get(host), workers.get(host)
        state = control.states[host]
        if (
            not obs
            or not node
            or not obs.identity_ok
            or not obs.complete
            or obs.maintenance
            or state.paused
            or state.shutdown_requested
            or state.pending
            or state.phase in {"blocked", "draining", "stopping"}
            or control.config["modes"][host] != "automatic"
            or node["metadata"].get("labels", {}).get(STATELESS_POOL) != "true"
            or node["metadata"].get("deletionTimestamp")
        ):
            continue
        if any(
            c["type"] in {"MemoryPressure", "DiskPressure", "PIDPressure"}
            and c["status"] == "True"
            for c in node.get("status", {}).get("conditions", [])
        ):
            continue
        if node.get("spec", {}).get("unschedulable"):
            saved = control.journal.read(host + "-platform.json", {})
            if obs.power != "off" or not owns_sleep_cordon(node, saved):
                continue
        sample = control.journal.read(host + "-capacity.json", {})
        limits = pool.get("feasibilityProfiles", {})
        bounds = (
            limits.get(node["metadata"]["name"], {}),
            node.get("status", {}).get("allocatable", {}),
        )
        measured = {
            r: min(
                [
                    quantity(value),
                    *(quantity(bound[r]) for bound in bounds if r in bound),
                ]
            )
            for r, value in sample.get("quotas", {}).items()
        }
        if (
            obs.power == "on"
            and obs.ready
            and 0 <= time.time() - sample.get("observed_at", 0) <= 30
        ):
            awake.append((host, measured))
        elif obs.power == "off" and (not obs.mains_transition or obs.cloud_healthy):
            # Off workers cannot produce a fresh measurement. Their last safe
            # budget only permits boot; admission still needs a fresh sample.
            sleeping.append((host, measured))
    return awake + sleeping


def unreserved_demand(
    objects,
    potential,
    *,
    unavailable=frozenset(),
    awake=frozenset(),
    recovering=frozenset(),
    profiles=None,
    headroom=None,
    sleep_records=None,
    fitting=None,
    fitting_workers=None,
    registry_ready=True,
):
    """Wake only when reviewed placement and a measured budget both fit."""
    from .feasibility import available_budget, placement

    def permits_protected(podset, flavor):
        return (aged_host is None or FLAVORS[flavor] == aged_host) and (
            flavor not in PROTECTED_FLAVORS
            or (
                protected_producer
                and tolerates_interactive_headroom(podset["template"])
            )
        )

    usage = reservation_usage(objects["workloads"])
    nodes = {node["metadata"]["name"]: node for node in objects["nodes"]}
    workers, free = {}, {}
    standard_flavor = {host: flavor for flavor, host in STANDARD_FLAVORS.items()}
    blocked = set(unavailable)
    ordered_hosts = sorted(
        WAKE_ORDER, key=lambda host: (host not in awake, host not in recovering)
    )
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
        quotas = free_flavor_capacity(
            standard_flavor[host], budget, (headroom or {}).get(host, {}), usage
        )
        workers.update({flavor: node for flavor in quotas})
        free.update(quotas)

    demand = set()
    pending = (workload for workload in objects["workloads"] if pending_hosts(workload))
    for workload in sorted(pending, key=queue_order):
        ci = workload["metadata"]["namespace"] == "arc-runners"
        if ci and (SERVICE_HOST in blocked or not registry_ready):
            continue
        podsets = workload.get("spec", {}).get("podSets", [])
        protected_producer = (
            workload["metadata"]["namespace"] == "homelab-services"
            and workload["spec"].get("queueName") == "homelab-interactive"
            and interactive_priority(workload)
        )
        aged_host = next(
            (
                host
                for host, queue in LANES.items()
                if workload["metadata"]["namespace"]
                in {AGING_NAMESPACE, MODEL_NAMESPACE}
                and workload["spec"].get("queueName") == queue
            ),
            None,
        )
        after = placement(podsets, workers, free, allows=permits_protected)
        if after is None:
            continue
        if fitting is not None:
            fitting.append(workload)
        assigned = {FLAVORS[f] for f in workers if after[f] is not free[f]}
        if fitting_workers is not None:
            fitting_workers[workload["metadata"]["uid"]] = assigned
        demand.update(assigned)
        if ci:
            demand.add(SERVICE_HOST)
        free = after
    return demand
