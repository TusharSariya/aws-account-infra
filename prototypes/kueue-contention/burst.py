"""Drive a finite image backlog through the checked-in dispatcher window."""

import time
from pathlib import Path
from tempfile import TemporaryDirectory

from homelab_capacity import gemini_dispatch as dispatch
from homelab_capacity.aging import JOURNAL, Thresholds, observe_batch_protection
from homelab_capacity.config import INVENTORY
from homelab_capacity.journal import Journal
from homelab_capacity.queue_metrics import queue_samples

RESERVE = {"cpu": "2", "memory": "11Gi", "ephemeral-storage": "9Gi", "pods": "3"}
ROLE_ITEMS = {"compression": 80, "sync": 20}
LIMITS = {"compression": 2, "sync": 1}
BATCH_SIZE = 4
NAMESPACE = "homelab-services"


def truth(obj, flag):
    return any(
        c["type"] == flag and c["status"] == "True"
        for c in obj.get("status", {}).get("conditions", ())
    )


class Burst:
    def __init__(self, fixture):
        self.fixture = fixture
        self.state = {"intent": None, "retry": {}}
        self.submitted = 0
        self.maximum_waiting = 0
        self.maximum_outstanding = dict.fromkeys(ROLE_ITEMS, 0)
        self.maximum_age = dict.fromkeys(ROLE_ITEMS, 0)

    def observe(self, workloads):
        jobs = self.fixture.get(
            "jobs",
            "-n",
            NAMESPACE,
            "-l",
            f"{dispatch.PRODUCER}={dispatch.PRODUCER_NAME}",
        )["items"]
        if any(dispatch.outcome(job) in {"failed", "cancelled"} for job in jobs):
            raise RuntimeError("Synthetic burst work failed or was cancelled")
        reserved = {
            owner["uid"]
            for workload in workloads
            if workload.get("status", {}).get("admission")
            and not self.fixture.scheduler.finished(workload)
            for owner in workload["metadata"].get("ownerReferences", ())
            if owner["kind"] == "Job" and owner.get("controller")
        }
        complete = dict.fromkeys(ROLE_ITEMS, 0)
        for job in jobs:
            if dispatch.outcome(job) == "complete":
                complete[job["metadata"]["labels"][dispatch.ROLE]] += 1
        counts = {
            role: {
                "runnable": total - complete[role] * BATCH_SIZE,
                "active_leases": 0,
                "delayed": 0,
                "pending_retries": 0,
                "oldest_pending_seconds": 1,
            }
            for role, total in ROLE_ITEMS.items()
        }
        choice, summary = dispatch.choose_role(
            counts, jobs, reserved, self.state, LIMITS, time.time()
        )
        waiting = sum(row["waiting"] for row in summary.values())
        if waiting > 2:
            raise RuntimeError("The dispatcher overfilled the standard waiting window")
        self.maximum_waiting = max(self.maximum_waiting, waiting)
        for role, row in summary.items():
            if row["waiting"] > 1 or row["outstanding"] > LIMITS[role]:
                raise RuntimeError(f"The dispatcher exceeded its {role} limit")
            self.maximum_outstanding[role] = max(
                self.maximum_outstanding[role], row["outstanding"]
            )
            self.maximum_age[role] = max(
                self.maximum_age[role], row["oldestWaitingSeconds"]
            )
        return choice, complete

    def submit(self, role):
        self.submitted += 1
        job = self.fixture.job("gemini-" + role, f"burst-{self.submitted:03d}")
        job["metadata"]["labels"].update(
            {dispatch.PRODUCER: dispatch.PRODUCER_NAME, dispatch.ROLE: role}
        )
        self.fixture.submit(job, dispatcher=True)
        return job["metadata"]["name"]

    def drain(self):
        fixture = self.fixture
        deadline = time.monotonic() + 480
        while time.monotonic() < deadline:
            choice, complete = self.observe(fixture.tick())
            if all(
                complete[role] * BATCH_SIZE == amount
                for role, amount in ROLE_ITEMS.items()
            ):
                if self.submitted != sum(complete.values()):
                    raise RuntimeError("Unexpected duplicate submissions")
                return complete
            if choice:
                self.submit(choice)
                continue
            for pod in fixture.pods(NAMESPACE):
                job = (
                    pod["metadata"]
                    .get("labels", {})
                    .get("batch.kubernetes.io/job-name", "")
                )
                if "-burst-" in job and truth(pod, "Ready"):
                    fixture.release(pod)
                    break
            else:
                time.sleep(0.3)
        raise RuntimeError("Bounded backlog did not drain within the fixture deadline")


def inspect_ages(fixture, host, workloads):
    node = fixture.get("node", fixture.node_names[host])
    node["metadata"]["name"] = INVENTORY[host]["node"]
    # Replay the reviewed synthetic envelope. The Kind machine's allocatable
    # memory can be smaller than the simulated protected and standard ceilings.
    node["status"]["allocatable"] = fixture.budgets[host]
    pods = fixture.pods(NAMESPACE) + fixture.pods("arc-runners")
    objects = {"workloads": workloads, "pods": pods, "nodes": [node]}
    now = time.time()
    thresholds = Thresholds()
    with TemporaryDirectory(prefix="contention-aging-") as path:
        journal = Journal(Path(path))

        def observe(at):
            return observe_batch_protection(
                journal,
                objects,
                fixture.budgets,
                registry_ready=True,
                headroom=fixture.headroom,
                now=at,
                thresholds=thresholds,
            )

        observe(now)
        ages = journal.read(JOURNAL, {})["firstEligible"]
        if len(ages) != len(ROLE_ITEMS):
            raise RuntimeError("Saturated native Jobs did not both qualify as eligible")
        aged_at = now + thresholds.alert
        protected = observe(aged_at)
        if not (
            protected
            and protected.worker == host
            and protected.missed_target
            and protected.blocking_resources
            and protected.protected
        ):
            raise RuntimeError(
                "Aged waiting work did not report its selected worker and blocked target"
            )
        if journal.read(JOURNAL, {})["firstEligible"] != ages:
            raise RuntimeError("The continuously eligible clock was reset")

    metrics = queue_samples(objects, now=aged_at, first_eligible=ages).decode()
    measurements = {}
    for role in ROLE_ITEMS:
        for stage in ("unreserved", "eligible_unreserved"):
            prefix = (
                f'homelab_kueue_oldest_wait_seconds{{priority_class="standard",'
                f'role="{role}",stage="{stage}"}} '
            )
            age = next(
                (
                    float(line.removeprefix(prefix))
                    for line in metrics.splitlines()
                    if line.startswith(prefix)
                ),
                0,
            )
            if age < thresholds.alert:
                raise RuntimeError(f"Missing aged {stage} metrics for {role}")
            measurements.setdefault(role, {})[stage] = age
    return {
        "shadow_clock_seconds": thresholds.alert,
        "ages_by_role": measurements,
        "selected_worker": protected.worker,
        "blocking_resources": protected.blocking_resources,
    }


def run_burst(fixture):
    host = "secondary"
    runner = fixture.runner("fixture-arc-burst", host)
    fillers = [fixture.job("gemini-" + role, "filler") for role in ROLE_ITEMS]
    standard = {
        host: [{"spec": runner["spec"]}, *[job["spec"]["template"] for job in fillers]]
    }
    fixture.budgets_for(standard, True, reserve=RESERVE)
    fixture.eligible = fixture.ready = {host}
    running = fixture.start_standard(runner, fillers)
    burst = Burst(fixture)
    for _ in ROLE_ITEMS:
        choice, _ = burst.observe(fixture.tick())
        if not choice:
            raise RuntimeError("The dispatcher did not fill its initial wait window")
        key = f"{NAMESPACE}/{burst.submit(choice)}"
        # StrictFIFO can leave later Workloads untried behind a blocked head.
        fixture.wait(
            lambda workloads: any(
                fixture.key(workload) == key
                and not workload.get("status", {}).get("admission")
                for workload in workloads
            ),
            f"{key} did not appear unreserved",
        )
    for role in ("open-webui", "gemini-studio", "gemini-generation"):
        fixture.interactive(role, host)
    fixture.interactive_ready(host)

    workloads = fixture.tick()
    choice, _ = burst.observe(workloads)
    if choice is not None:
        raise RuntimeError("A saturated dispatcher continued submitting")
    aging = inspect_ages(fixture, host, workloads)

    for pod in running[1:]:
        fixture.release(pod)
    complete = burst.drain()
    fixture.release(running[0])
    metrics = queue_samples(
        {"workloads": fixture.tick(), "pods": fixture.pods(NAMESPACE)}, now=time.time()
    ).decode()
    if any('stage="unreserved"' in line for line in metrics.splitlines()):
        raise RuntimeError("Queue telemetry retained a drained backlog")
    return {
        "images_by_role": ROLE_ITEMS,
        "completed_jobs_by_role": complete,
        "peak_waiting_jobs": burst.maximum_waiting,
        "peak_outstanding_jobs_by_role": burst.maximum_outstanding,
        "oldest_wait_seconds_by_role": burst.maximum_age,
        "aging_observation": aging,
    }
