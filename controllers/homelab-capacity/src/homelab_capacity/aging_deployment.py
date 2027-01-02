"""UID-fenced handoff for fresh, gated Pods of a reviewed Deployment."""

from .aging import ADMISSION_GATE
from .aging_native import GATE_ANNOTATION, GRANT, LANES, NAMESPACE, QUEUE_LABEL

MODEL_NAMESPACE = "homelab-models"
MODEL_QUEUE = "ai"
SCHEDULING_GATE = "kueue.x-k8s.io/admission"


def controller_owner(obj, api, kind):
    owners = [
        ref
        for ref in obj["metadata"].get("ownerReferences", [])
        if ref.get("controller") is True
    ]
    if (
        len(owners) == 1
        and owners[0].get("apiVersion") == api
        and owners[0].get("kind") == kind
    ):
        return owners[0]
    return None


def related(objects, resource, owner):
    if not owner:
        return None
    return next(
        (
            obj
            for obj in objects[resource]
            if obj["metadata"].get("namespace") == MODEL_NAMESPACE
            and obj["metadata"]["uid"] == owner.get("uid")
            and obj["metadata"]["name"] == owner.get("name")
            and not obj["metadata"].get("deletionTimestamp")
        ),
        None,
    )


def deployment_source(workload, objects, reviewed, *, routed=False):
    """Resolve the exact Kueue-owned Pod, ReplicaSet, and registered Deployment."""
    meta = workload["metadata"]
    spec = workload["spec"]
    podsets = spec.get("podSets", [])
    if (
        not reviewed
        or meta.get("namespace") != MODEL_NAMESPACE
        or meta.get("deletionTimestamp")
        or len(podsets) != 1
        or podsets[0].get("count") != 1
        or (
            spec.get("queueName") != MODEL_QUEUE
            and spec.get("queueName") not in LANES.values()
        )
        or (
            not routed
            and meta.get("annotations", {}).get(GATE_ANNOTATION) != ADMISSION_GATE
        )
    ):
        return None
    pod = related(objects, "pods", controller_owner(workload, "v1", "Pod"))
    if not pod:
        return None
    pod_spec, pod_meta = pod["spec"], pod["metadata"]
    if (
        pod_spec.get("nodeName")
        or pod.get("status", {}).get("phase") not in {None, "Pending"}
        or not any(
            g["name"] == SCHEDULING_GATE for g in pod_spec.get("schedulingGates", [])
        )
        or (
            not routed
            and pod_meta.get("annotations", {}).get(GATE_ANNOTATION) != ADMISSION_GATE
        )
    ):
        return None
    replica = related(
        objects, "replicasets", controller_owner(pod, "apps/v1", "ReplicaSet")
    )
    deployment = related(
        objects,
        "deployments",
        controller_owner(replica, "apps/v1", "Deployment") if replica else None,
    )
    if not deployment or deployment["spec"].get("replicas", 1) != 1:
        return None
    deployment_name = deployment["metadata"]["name"]
    account = pod_spec.get("serviceAccountName", "default")
    if not any(
        entry["name"] == deployment_name and entry["serviceAccount"] == account
        for entry in reviewed
    ):
        return None
    if (
        deployment["spec"]["template"]["metadata"]
        .get("annotations", {})
        .get(GATE_ANNOTATION)
        != ADMISSION_GATE
        or deployment["metadata"].get("labels", {}).get(QUEUE_LABEL) != MODEL_QUEUE
        or replica["spec"]["template"]["spec"].get("serviceAccountName", "default")
        != account
    ):
        return None
    return pod


def reserve_deployment_grant(kube, workload, pod, worker):
    grant = kube.get("configmaps", GRANT, NAMESPACE)
    expected = {
        "jobUID": "",
        "podUID": pod["metadata"]["uid"],
        "workloadUID": workload["metadata"]["uid"],
        "queue": LANES[worker],
    }
    if grant.get("data") == expected:
        return expected
    if workload["spec"].get("queueName") != MODEL_QUEUE or any(
        grant.get("data", {}).values()
    ):
        return None
    kube.guarded(
        "configmaps", grant, [{"op": "add", "path": "/data", "value": expected}]
    )
    return expected


def deployment_handoff(kube, workload, observed_pod, grant, worker):
    """Only change the selected Pod while it is still gated and unreserved."""
    uid = observed_pod["metadata"]["uid"]
    queue = LANES[worker]
    if (
        grant.get("podUID") != uid
        or grant.get("workloadUID") != workload["metadata"]["uid"]
        or grant.get("queue") != queue
        or workload.get("status", {}).get("admission")
        or workload["spec"].get("active") is False
        or workload["metadata"].get("annotations", {}).get(GATE_ANNOTATION)
        != ADMISSION_GATE
    ):
        return None
    pod = kube.get("pods", observed_pod["metadata"]["name"], MODEL_NAMESPACE)
    meta = pod["metadata"]
    if (
        meta["uid"] != uid
        or meta.get("deletionTimestamp")
        or meta.get("annotations", {}).get(GATE_ANNOTATION) != ADMISSION_GATE
        or pod["spec"].get("nodeName")
        or not any(
            g["name"] == SCHEDULING_GATE for g in pod["spec"].get("schedulingGates", [])
        )
    ):
        return None
    pod_queue = meta.get("labels", {}).get(QUEUE_LABEL)
    workload_queue = workload["spec"].get("queueName")
    if pod_queue == workload_queue == MODEL_QUEUE:
        kube.guarded(
            "pods",
            pod,
            [
                {
                    "op": "replace",
                    "path": "/metadata/labels/" + QUEUE_LABEL.replace("/", "~1"),
                    "value": queue,
                }
            ],
        )
        return "routed"
    if pod_queue == workload_queue == queue:
        kube.guarded(
            "pods",
            pod,
            [
                {
                    "op": "remove",
                    "path": "/metadata/annotations/"
                    + GATE_ANNOTATION.replace("/", "~1"),
                }
            ],
        )
        return "released"
    return None
