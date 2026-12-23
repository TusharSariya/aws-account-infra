"""Plan worker-local batch protection. Only a pre-reservation actuator may use it."""

from dataclasses import dataclass
from decimal import Decimal

from .effective import RESOURCES

JOURNAL = "kueue-aging.json"


@dataclass(frozen=True)
class Thresholds:
    select: int = 600
    protect: int = 1200
    alert: int = 1800

    def __post_init__(self):
        if not 0 < self.select <= self.protect <= self.alert:
            raise ValueError("Aging thresholds must be positive and ordered")


@dataclass(frozen=True)
class WaitingBatch:
    uid: str
    requests: dict[str, Decimal]
    queued_at: float
    # Ordered, dependency-ready, placement-compatible workers. Omit unknown,
    # sleeping and maintenance workers. All pod sets must fit on one worker.
    workers: tuple[str, ...]


@dataclass(frozen=True)
class Protection:
    uid: str
    worker: str
    protected: bool
    ready: bool
    blocking_resources: tuple[str, ...]
    missed_target: bool
    batch_free: dict[str, dict[str, Decimal]]


def fits(requests, available):
    return all(requests[resource] <= available[resource] for resource in RESOURCES)


def plan_protection(
    journal, waiting, capacity, reserved, claims, *, now, thresholds=Thresholds()
):
    """Persist first continuous eligibility and plan a hold on one batch worker.

    The caller supplies a complete observation under the coordinator lock.
    Capacity excludes interactive headroom. Reserved includes pending and
    admitted standard reservations, and claims contains their workload UIDs.
    Waiting contains only active, unexpired batch workloads with dependencies
    satisfied and reviewed placement. Observability gaps must skip this call.

    The batch_free result applies to competitors. A pre-reservation actuator
    must bind the protected share to the selected UID before offering it to
    Kueue, preserving the running reservations and the interactive share.
    """
    previous = journal.read(JOURNAL, {})
    free = {
        worker: {
            r: max(Decimal(0), limit[r] - reserved.get(worker, {}).get(r, 0))
            for r in RESOURCES
        }
        for worker, limit in capacity.items()
    }
    eligible = {
        job.uid: (job, workers)
        for job in waiting
        if job.uid not in claims
        and (
            workers := tuple(
                w
                for w in job.workers
                if w in capacity and fits(job.requests, capacity[w])
            )
        )
    }
    first = {uid: previous.get("firstEligible", {}).get(uid, now) for uid in eligible}
    old_selection = previous.get("selection", {})
    selected_uid = old_selection.get("uid")
    selected_worker = old_selection.get("worker")
    assignment = eligible.get(selected_uid)
    if not assignment or selected_worker not in assignment[1]:
        selected_uid = selected_worker = None
        for uid in sorted(
            first, key=lambda uid: (first[uid], eligible[uid][0].queued_at, uid)
        ):
            job, workers = eligible[uid]
            if now - first[uid] < thresholds.select:
                break
            if not any(fits(job.requests, free[w]) for w in workers):
                selected_uid, selected_worker = uid, workers[0]
                break

    selection = {}
    last_missed = previous.get("lastMissedTarget")
    result = None
    if selected_uid:
        job, _ = eligible[selected_uid]
        age = now - first[selected_uid]
        protected = age >= thresholds.protect
        blocking = tuple(
            r for r in RESOURCES if job.requests[r] > free[selected_worker][r]
        )
        selection = {"uid": selected_uid, "worker": selected_worker}
        if old_selection.get("uid") == selected_uid and (
            missed := old_selection.get("missedTarget")
        ):
            selection["missedTarget"] = missed
        if age >= thresholds.alert and blocking and "missedTarget" not in selection:
            last_missed = {**selection, "at": now, "blockingResources": list(blocking)}
            selection["missedTarget"] = last_missed
        if protected:
            free[selected_worker] = {
                r: max(Decimal(0), free[selected_worker][r] - job.requests[r])
                for r in RESOURCES
            }
        result = Protection(
            selected_uid,
            selected_worker,
            protected,
            not blocking,
            blocking,
            "missedTarget" in selection,
            free,
        )

    state = {
        "firstEligible": first,
        "selection": selection,
        "lastMissedTarget": last_missed,
    }
    if previous != state:
        journal.write(JOURNAL, state)
    return result
