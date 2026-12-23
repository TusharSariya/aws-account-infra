"""Two-phase, UID-bound transfer of a suspended native Job to an aging lane."""

from .aging import ADMISSION_GATE

NAMESPACE = "homelab-services"
QUEUE_LABEL = "kueue.x-k8s.io/queue-name"
GATE_ANNOTATION = "kueue.x-k8s.io/admission-gated-by"
BACKGROUND = "homelab-background"
GRANT = "homelab-native-aging-grant"
LANES = {
    "primary": "homelab-aging-primary",
    "secondary": "homelab-aging-secondary",
}
ROLES = {"gemini-compression", "gemini-sync"}


def job_owner(workload):
    owners = [
        owner
        for owner in workload["metadata"].get("ownerReferences", [])
        if owner.get("apiVersion") == "batch/v1"
        and owner.get("kind") == "Job"
        and owner.get("controller") is True
        and owner.get("uid")
    ]
    return owners[0] if len(owners) == 1 else None


def reserve_native_grant(kube, workload, worker):
    """CAS an empty grant after the coordinator has fenced the batch lane."""
    metadata = workload["metadata"]
    owner = job_owner(workload)
    if (
        not owner
        or metadata.get("namespace") != NAMESPACE
        or not metadata.get("uid")
        or metadata.get("deletionTimestamp")
        or metadata.get("annotations", {}).get(GATE_ANNOTATION) != ADMISSION_GATE
        or workload.get("spec", {}).get("active") is False
        or workload.get("status", {}).get("admission")
    ):
        return None
    grant = kube.get("configmaps", GRANT, NAMESPACE)
    expected = {
        "jobUID": owner["uid"],
        "workloadUID": metadata["uid"],
        "queue": LANES[worker],
    }
    if grant.get("data") == expected:
        return expected
    if workload["spec"].get("queueName") != BACKGROUND or any(
        grant.get("data", {}).values()
    ):
        return None
    kube.guarded(
        "configmaps", grant, [{"op": "add", "path": "/data", "value": expected}]
    )
    return expected


def native_handoff(kube, workload, grant, worker):
    """Advance at most one API write after the quota actuator fenced the lane.

    The coordinator must read the current grant, ensure the selected worker
    is ready, and stop new reservations on invalidation. The grant must bind
    both object UIDs and be written before a Job can be routed.
    """
    queue = LANES[worker]
    metadata = workload["metadata"]
    if (
        not grant.get("jobUID")
        or not grant.get("workloadUID")
        or metadata.get("namespace") != NAMESPACE
        or metadata.get("deletionTimestamp")
        or grant.get("workloadUID") != metadata.get("uid")
        or grant.get("queue") != queue
        or workload.get("status", {}).get("admission")
        or workload.get("spec", {}).get("active") is False
    ):
        return None
    owner = job_owner(workload)
    if not owner or owner["uid"] != grant["jobUID"]:
        return None
    job = kube.get("jobs", owner["name"], NAMESPACE)
    source = job["metadata"]
    role = job["spec"]["template"]["spec"].get("serviceAccountName")
    if (
        source.get("uid") != grant["jobUID"]
        or source.get("deletionTimestamp")
        or role not in ROLES
        or not source["name"].startswith(role + "-")
        or not job["spec"].get("suspend")
        or source.get("annotations", {}).get(GATE_ANNOTATION) != ADMISSION_GATE
        or metadata.get("annotations", {}).get(GATE_ANNOTATION) != ADMISSION_GATE
    ):
        return None

    job_queue = source.get("labels", {}).get(QUEUE_LABEL)
    workload_queue = workload["spec"].get("queueName")
    if job_queue == workload_queue == BACKGROUND:
        patch = [
            {
                "op": "replace",
                "path": "/metadata/labels/" + QUEUE_LABEL.replace("/", "~1"),
                "value": queue,
            }
        ]
        kube.guarded("jobs", job, patch)
        return "routed"
    if job_queue == workload_queue == queue:
        patch = [
            {
                "op": "remove",
                "path": "/metadata/annotations/" + GATE_ANNOTATION.replace("/", "~1"),
            }
        ]
        kube.guarded("jobs", job, patch)
        return "released"
    return None


def release_standard_job(kube, fitting):
    """Release the first fitting gated Job in ordinary queue order."""
    for workload in fitting:
        meta = workload["metadata"]
        if (
            meta.get("namespace") != NAMESPACE
            or workload["spec"].get("queueName") != BACKGROUND
            or meta.get("annotations", {}).get(GATE_ANNOTATION) != ADMISSION_GATE
        ):
            continue
        owner = job_owner(workload)
        if not owner:
            continue
        job = kube.get("jobs", owner["name"], NAMESPACE)
        source = job["metadata"]
        if (
            source.get("uid") != owner["uid"]
            or source.get("deletionTimestamp")
            or source.get("labels", {}).get(QUEUE_LABEL) != BACKGROUND
            or source.get("annotations", {}).get(GATE_ANNOTATION) != ADMISSION_GATE
            or job["spec"]["template"]["spec"].get("serviceAccountName") not in ROLES
            or job["spec"].get("suspend") is not True
        ):
            continue
        kube.guarded(
            "jobs",
            job,
            [
                {
                    "op": "remove",
                    "path": "/metadata/annotations/"
                    + GATE_ANNOTATION.replace("/", "~1"),
                }
            ],
        )
        return "ordinary-released"
    return None
