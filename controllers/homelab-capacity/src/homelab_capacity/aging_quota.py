"""Guarded writer for a pre-staged Kueue Cohort and native batch lanes."""

from decimal import Decimal

from .aging_deployment import (
    MODEL_NAMESPACE,
    deployment_handoff,
    deployment_source,
    reserve_deployment_grant,
)
from .aging_native import GRANT, LANES, NAMESPACE
from .capacity import quantity
from .effective import RESOURCES
from .kueue import CHECK, STANDARD_FLAVORS, finished

COHORT = "homelab-batch-capacity"
COHORT_RESOURCE = "cohorts.kueue.x-k8s.io"
QUEUE_RESOURCE = "clusterqueues.kueue.x-k8s.io"
STANDARD_QUEUE = "homelab-compute"


def quota_entries(obj, expected):
    entries = {}
    for gi, group in enumerate(obj["spec"]["resourceGroups"]):
        for fi, flavor in enumerate(group["flavors"]):
            if flavor["name"] in entries:
                raise ValueError("Duplicate aging quota flavor")
            entries[flavor["name"]] = {
                r["name"]: (r, f"/spec/resourceGroups/{gi}/flavors/{fi}/resources/{ri}")
                for ri, r in enumerate(flavor["resources"])
            }
    if set(entries) != set(expected) or any(
        set(resources) != set(RESOURCES) for resources in entries.values()
    ):
        raise ValueError("Unexpected aging quota shape")
    return entries


def quota_changes(entries, key, values):
    changes = []
    for flavor, amounts in values.items():
        for resource, amount in amounts.items():
            quota, path = entries[flavor][resource]
            if key not in quota:
                raise ValueError("Aging quota field must be explicit")
            if quantity(quota[key]) != amount:
                changes.append(
                    {
                        "op": "replace",
                        "path": f"{path}/{key}",
                        "value": format(amount, "f"),
                    }
                )
    return changes


def shared_layout(standard, cohort, lanes):
    """Require standalone root accounting and no additive standard nominal quota."""
    if cohort["spec"].get("parentName"):
        raise ValueError("Batch capacity Cohort must be a root")
    if any(
        lane["spec"].get("stopPolicy", "None") not in {"None", "Hold"}
        for lane in lanes.values()
    ):
        raise ValueError("Unexpected protected lane stop policy")
    for queue in (standard, *lanes.values()):
        spec = queue["spec"]
        checks = spec.get("admissionChecksStrategy", {}).get("admissionChecks", [])
        if (
            spec.get("cohortName") != COHORT
            or spec.get("preemption", {}).get("withinClusterQueue", "Never") != "Never"
            or spec.get("preemption", {}).get("reclaimWithinCohort", "Never") != "Never"
            or spec.get("preemption", {})
            .get("borrowWithinCohort", {})
            .get("policy", "Never")
            != "Never"
            or {"name": CHECK} not in checks
        ):
            raise ValueError("Unexpected aging ClusterQueue policy")
    aliases = {f"{flavor}-protected" for flavor in STANDARD_FLAVORS}
    main = quota_entries(standard, STANDARD_FLAVORS.keys() | aliases)
    shared = quota_entries(cohort, STANDARD_FLAVORS)
    protected = {}
    for flavor, worker in STANDARD_FLAVORS.items():
        protected[worker] = quota_entries(lanes[worker], {flavor})
        for r in RESOURCES:
            if any(
                quantity(e[flavor][r][0]["nominalQuota"])
                for e in (main, protected[worker])
            ):
                raise ValueError("Standard nominal quota must live only in the Cohort")
            alias = main[f"{flavor}-protected"][r][0]
            if (
                "lendingLimit" not in alias
                or "borrowingLimit" not in alias
                or any(
                    quantity(alias[key]) for key in ("lendingLimit", "borrowingLimit")
                )
            ):
                raise ValueError("Interactive alias must have no borrowing or lending")
    return main, shared, protected


def reconcile_shared_quotas(
    kube, budgets, headroom, *, selected=None, requests=None, ordinary_ready=False
):
    """Reconcile both batch lanes against one pool. Returns readiness for handoff.

    The main queue and lane must already be staged with zero standard nominal
    quotas. Do not route a producer until this function returns True on a
    later observation. The configured interactive ceiling is withheld from
    standard even if that alias is temporarily closed.
    """
    standard = kube.get(QUEUE_RESOURCE, STANDARD_QUEUE)
    cohort = kube.get(COHORT_RESOURCE, COHORT)
    lanes = {worker: kube.get(QUEUE_RESOURCE, queue) for worker, queue in LANES.items()}
    for resource, field, expected in (
        (QUEUE_RESOURCE, "cohortName", {STANDARD_QUEUE, *LANES.values()}),
        (COHORT_RESOURCE, "parentName", set()),
    ):
        snapshot = kube.get(resource)
        if (
            snapshot.get("metadata", {}).get("continue")
            or {
                obj["metadata"]["name"]
                for obj in snapshot["items"]
                if obj["spec"].get(field) == COHORT
            }
            != expected
        ):
            raise ValueError("Unexpected or incomplete aging Cohort membership")
    main, shared, protected = shared_layout(standard, cohort, lanes)
    current = {}
    standard_cap, interactive, capacities, lane_caps = {}, {}, {}, {}
    active_worker = None
    for flavor, worker in STANDARD_FLAVORS.items():
        alias = f"{flavor}-protected"
        total = {r: quantity(budgets.get(worker, {}).get(r, 0)) for r in RESOURCES}
        ceiling = {r: quantity(headroom.get(worker, {}).get(r, 0)) for r in RESOURCES}
        if any(
            quantity(main[alias][r][0]["nominalQuota"]) > ceiling[r] for r in RESOURCES
        ):
            raise ValueError(
                "Close interactive aliases before reducing their configured ceiling"
            )
        usage = next(
            (
                f["resources"]
                for f in standard.get("status", {}).get("flavorsReservation", [])
                if f["name"] == alias
            ),
            [],
        )
        reserved = {r["name"]: quantity(r.get("total", 0)) for r in usage}
        interactive[alias] = {r: min(ceiling[r], total[r]) for r in RESOURCES}
        capacities[flavor] = {
            r: max(
                Decimal(0),
                total[r]
                - max(
                    ceiling[r],
                    reserved.get(r, 0),
                    quantity(main[alias][r][0]["nominalQuota"]),
                ),
            )
            for r in RESOURCES
        }
        desired = {r: quantity((requests or {}).get(r, 0)) for r in RESOURCES}
        opens = (
            selected == worker
            and standard["spec"].get("stopPolicy", "None") == "None"
            and bool(requests)
            and desired["pods"] > 0
            and all(
                Decimal(0) <= desired[r] <= capacities[flavor][r] for r in RESOURCES
            )
        )
        if opens:
            active_worker = worker
        lane_caps[worker] = {
            flavor: desired if opens else dict.fromkeys(RESOURCES, Decimal(0))
        }
        standard_cap[flavor] = {
            r: capacities[flavor][r] - lane_caps[worker][flavor][r] for r in RESOURCES
        }
        current[flavor] = {
            r: quantity(shared[flavor][r][0]["nominalQuota"]) for r in RESOURCES
        }

    # Close previously armed lanes before removing their borrowing fence. Hold
    # leaves existing reservations intact and never evicts a running Job.
    for worker, lane in lanes.items():
        if worker != active_worker and lane["spec"].get("stopPolicy") != "Hold":
            kube.guarded(
                QUEUE_RESOURCE,
                lane,
                [{"op": "add", "path": "/spec/stopPolicy", "value": "Hold"}],
            )
            return False

    # First shrink the shared capacity. Interactive increases are safe only
    # after the Cohort has the capacity already withheld for that alias.
    shrinking = {
        flavor: {r: min(amounts[r], current[flavor][r]) for r in RESOURCES}
        for flavor, amounts in capacities.items()
    }
    steps = [
        (COHORT_RESOURCE, cohort, quota_changes(shared, "nominalQuota", shrinking)),
        (
            QUEUE_RESOURCE,
            standard,
            quota_changes(main, "nominalQuota", interactive)
            + quota_changes(main, "borrowingLimit", standard_cap),
        ),
        (COHORT_RESOURCE, cohort, quota_changes(shared, "nominalQuota", capacities)),
    ]
    for resource, obj, changes in steps:
        if changes:
            kube.guarded(resource, obj, changes)
            return False
    for worker, lane in lanes.items():
        changes = quota_changes(protected[worker], "borrowingLimit", lane_caps[worker])
        if changes:
            kube.guarded(QUEUE_RESOURCE, lane, changes)
            return False
    if not active_worker:
        return ordinary_ready and standard["spec"].get("stopPolicy", "None") == "None"
    lane = lanes[active_worker]
    if lane["spec"].get("stopPolicy") != "None":
        kube.guarded(
            QUEUE_RESOURCE,
            lane,
            [{"op": "add", "path": "/spec/stopPolicy", "value": "None"}],
        )
        return False
    return all(
        any(
            c["type"] == "Active"
            and c["status"] == "True"
            and c.get("observedGeneration") == queue["metadata"]["generation"]
            for c in queue.get("status", {}).get("conditions", [])
        )
        for queue in (lane, standard)
    )


def reclaim_native_grant(kube, lane, grant, objects):
    """Release a fenced grant only after the source and reservation are gone."""
    if lane["spec"].get("stopPolicy") != "Hold" or not any(
        c["type"] == "Active"
        and c["status"] == "False"
        and c.get("observedGeneration") == lane["metadata"]["generation"]
        for c in lane.get("status", {}).get("conditions", [])
    ):
        return False
    data = grant.get("data", {})
    if (
        not (data.get("jobUID") or data.get("podUID"))
        or data.get("queue") != lane["metadata"]["name"]
    ):
        return False
    if any(
        job["metadata"]["uid"] == data["jobUID"]
        and not any(
            c["type"] in {"Complete", "Failed"} and c["status"] == "True"
            for c in job.get("status", {}).get("conditions", [])
        )
        for job in objects["jobs"]
    ):
        return False
    if data.get("podUID") and any(
        pod["metadata"]["uid"] == data["podUID"]
        and pod.get("status", {}).get("phase") not in {"Succeeded", "Failed"}
        for pod in objects["pods"]
    ):
        return False
    owner_uid = data.get("jobUID") or data.get("podUID")
    for workload in objects["workloads"]:
        meta, status = workload["metadata"], workload.get("status", {})
        related = meta["uid"] == data.get("workloadUID") or any(
            o["uid"] == owner_uid for o in meta.get("ownerReferences", [])
        )
        reserved = status.get("admission", {}).get("clusterQueue") == data["queue"]
        if (related or reserved) and not finished(workload):
            return False
    if (
        grant["metadata"]["name"] != GRANT
        or grant["metadata"]["namespace"] != NAMESPACE
    ):
        return False
    kube.guarded(
        "configmaps",
        grant,
        [
            {
                "op": "replace",
                "path": "/data",
                "value": {"jobUID": "", "workloadUID": "", "queue": ""},
            }
        ],
    )
    return True


def reconcile_native_aging(
    kube,
    objects,
    budgets,
    headroom,
    plan,
    ready,
    profiles=None,
    registry_ready=True,
    *,
    deployments=(),
):
    """Actuate only the current UID, with all unknown or unavailable lanes held."""
    from .aging_native import native_handoff, release_standard_job, reserve_native_grant
    from .feasibility import podset_requests
    from .kueue import unreserved_demand

    grant = kube.get("configmaps", GRANT, NAMESPACE)
    data = grant.get("data", {})
    uid = data.get("workloadUID")
    if uid:
        selected = next(
            (h for h, queue in LANES.items() if queue == data.get("queue")), None
        )
    else:
        selected = plan.worker if plan and plan.protected else None
        uid = plan.uid if selected else None
    fitting = []
    if not uid and deployments:
        fitting_workers = {}
        unreserved_demand(
            objects,
            {h: budgets[h] for h in ready if h in budgets},
            awake=ready,
            profiles=profiles,
            headroom=headroom,
            fitting=fitting,
            fitting_workers=fitting_workers,
            registry_ready=registry_ready,
        )
        for candidate in fitting:
            if not deployment_source(candidate, objects, deployments):
                continue
            candidate_uid = candidate["metadata"]["uid"]
            assigned = fitting_workers[candidate_uid]
            if len(assigned) == 1:
                uid = candidate_uid
                selected = next(iter(assigned))
                break
    if selected not in ready:
        selected = None
    target = next(
        (w for w in objects["workloads"] if selected and w["metadata"]["uid"] == uid),
        None,
    )
    if target and (
        target["metadata"].get("namespace") not in {NAMESPACE, MODEL_NAMESPACE}
        or target["metadata"].get("deletionTimestamp")
        or any(
            c["type"] == "Admitted" and c["status"] == "True"
            for c in target.get("status", {}).get("conditions", [])
        )
        or target.get("spec", {}).get("active") is False
        or finished(target)
    ):
        target = None
    requests = None
    source_pod = None
    if target:
        from .aging import ADMISSION_GATE
        from .aging_native import job_owner

        if target["metadata"]["namespace"] == MODEL_NAMESPACE:
            source_pod = deployment_source(
                target, objects, deployments, routed=bool(data.get("podUID"))
            )
            if (
                source_pod
                and data.get("podUID")
                and data["podUID"] != source_pod["metadata"]["uid"]
            ):
                source_pod = None
            eligible_source = source_pod is not None
        else:
            owner = job_owner(target)
            annotation = (
                target["metadata"]
                .get("annotations", {})
                .get("kueue.x-k8s.io/admission-gated-by")
            )
            eligible_source = False
            if owner and (
                data.get("jobUID") == owner["uid"]
                if data.get("jobUID")
                else annotation == ADMISSION_GATE
            ):
                job = next(
                    (
                        j
                        for j in objects["jobs"]
                        if j["metadata"]["uid"] == owner["uid"]
                    ),
                    None,
                )
                eligible_source = bool(
                    job
                    and not job["metadata"].get("deletionTimestamp")
                    and job["spec"].get("suspend")
                )
        if eligible_source:
            requests = dict.fromkeys(RESOURCES, Decimal(0))
            for podset in target["spec"].get("podSets", []):
                for resource, amount in podset_requests(podset).items():
                    if resource not in requests and amount:
                        raise ValueError("Unexpected aged resource")
                    if resource in requests:
                        requests[resource] += amount
    # A Deployment Pod runs indefinitely and keeps its grant. Once admitted it
    # no longer needs protection, so it must not hold back other gated work.
    parked = bool(data.get("podUID")) and any(
        w["metadata"]["uid"] == data.get("workloadUID")
        and not finished(w)
        and any(
            c["type"] == "Admitted" and c["status"] == "True"
            for c in w.get("status", {}).get("conditions", [])
        )
        for w in objects["workloads"]
    )
    idle = not any(data.values()) or parked
    armed = reconcile_shared_quotas(
        kube,
        budgets,
        headroom,
        selected=selected if requests else None,
        requests=requests,
        ordinary_ready=idle and not target,
    )
    if armed and target and not target.get("status", {}).get("admission"):
        if source_pod:
            token = reserve_deployment_grant(kube, target, source_pod, selected)
            if token:
                return deployment_handoff(kube, target, source_pod, token, selected)
            return None
        token = reserve_native_grant(kube, target, selected)
        if token:
            return native_handoff(kube, target, token, selected)
    if armed and not target and idle:
        if not deployments or parked:
            unreserved_demand(
                objects,
                {host: budgets[host] for host in ready if host in budgets},
                awake=ready,
                profiles=profiles,
                headroom=headroom,
                fitting=fitting,
                registry_ready=registry_ready,
            )
        return release_standard_job(kube, fitting)
    if data.get("workloadUID") and not requests and data.get("queue") in LANES.values():
        lane = kube.get(QUEUE_RESOURCE, data["queue"])
        reclaim_native_grant(kube, lane, grant, objects)
    return None
