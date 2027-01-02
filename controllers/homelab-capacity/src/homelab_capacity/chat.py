"""Shared application shutdown safeguards. Keep the original Lease keys for rolling upgrades. Only the always-on gateway can admit writes."""

import json
import math
import time
import uuid
from datetime import datetime

from .errors import RetryObservation

NAMESPACE = "homelab-services"
GATEWAY = "llm-chat-gateway"
REGISTRY = {
    GATEWAY: ("open-webui", "litellm"),
    "gemini-gateway": ("gemini-studio", "gemini-compression", "gemini-sync"),
}
APPLICATIONS = {(NAMESPACE, name) for group in REGISTRY.values() for name in group}
DRAIN = "homelab.tfdraw.dev/chat-drain"
STATUS = "homelab.tfdraw.dev/chat-status"
STARTUP_ACK = "homelab.tfdraw.dev/chat-startup-ack"
STARTUP_PREFIX = "startup:"
PARKED_PREFIX = "parked:"
PARKED_ACK = "homelab.tfdraw.dev/chat-parked-ack"
LEASE = "leases.coordination.k8s.io"


def enabled(gateway):
    return (
        gateway["name"] in REGISTRY
        and gateway["namespace"] == NAMESPACE
        and gateway["host"] == "primary"
        and gateway.get("activityPolicy") == REGISTRY[gateway["name"]][0]
    )


def gateway_lease(objects, name):
    lease = next(
        (
            obj
            for obj in objects["leases"]
            if obj["metadata"].get("namespace") == NAMESPACE
            and obj["metadata"]["name"] == name
        ),
        None,
    )
    try:
        age = (
            time.time() - datetime.fromisoformat(lease["spec"]["renewTime"]).timestamp()
        )
        if 0 <= age <= 30 and any(
            pod["metadata"].get("namespace") == NAMESPACE
            and pod["metadata"].get("labels", {}).get("app") == name
            and pod["metadata"]["uid"] == lease["spec"]["holderIdentity"]
            and not pod["metadata"].get("deletionTimestamp")
            and any(
                c["type"] == "Ready" and c["status"] == "True"
                for c in pod.get("status", {}).get("conditions", [])
            )
            for pod in objects["pods"]
        ):
            return lease
    except (KeyError, TypeError, ValueError):
        pass
    raise RetryObservation("Gateway Lease is unverified")


def expecting_telemetry(objects, name=GATEWAY):
    """A deliberately scaled-down application cannot report runs."""
    for item in objects["deployments"]:
        meta = item["metadata"]
        if (meta["namespace"], meta["name"]) == (NAMESPACE, REGISTRY[name][0]):
            return item["spec"].get("replicas", 1) != 0
    return True  # Missing inventory is not evidence of a safe stop.


def read_status(annotations):
    status = json.loads(annotations[STATUS])
    if not 0 <= time.time() - status["at"] <= 20:
        raise ValueError("Stale chat sample")
    for key in ("pending", "runs"):
        if type(status[key]) is not int or status[key] < 0:
            raise ValueError("Invalid chat work count")
    if not isinstance(status["drained"], str):
        raise ValueError("Invalid drain acknowledgement")
    background = status.get("background", 0)
    if type(background) is not int or background < 0:
        raise ValueError("Invalid background count")
    return status


def observe(objects, annotations, active, name=GATEWAY):
    last = float(annotations["homelab.tfdraw.dev/last-activity"])
    if not math.isfinite(last) or last < 0:
        raise ValueError("Invalid chat activity")
    result = {"last_activity": last, "requests": active, "runs": None, "pending": None}
    if expecting_telemetry(objects, name):
        status = read_status(annotations)
        result.update(runs=status["runs"], pending=status["pending"])
        if name != GATEWAY:
            result["background"] = status["background"]
    return result


# Fields the gateway rewrites every few seconds. Everything else is ownership or a fence.
HEARTBEAT = {
    STATUS,
    STARTUP_ACK,
    "homelab.tfdraw.dev/active",
    "homelab.tfdraw.dev/last-activity",
    "homelab.tfdraw.dev/studio-request",
}


def fence_unchanged(before, after):
    def stable(lease):
        meta = lease["metadata"]
        return (
            meta.get("deletionTimestamp"),
            meta.get("labels") or {},
            {
                k: v
                for k, v in (meta.get("annotations") or {}).items()
                if k not in HEARTBEAT
            },
            {k: v for k, v in lease["spec"].items() if k != "renewTime"},
        )

    return stable(before) == stable(after)


def annotate(kube, lease, key, value):
    """Write one coordinator annotation without losing to the gateway heartbeat."""
    kube.guarded(
        LEASE,
        lease,
        [
            {
                "op": "add",
                "path": "/metadata/annotations/" + key.replace("/", "~1"),
                "value": value,
            }
        ],
        unchanged=fence_unchanged,
    )


def set_drain(kube, lease, value):
    annotate(kube, lease, DRAIN, value)


def drained(kube, objects, last_seen, name=GATEWAY):
    """Wait one reconciliation for a fresh zero-work sample *after* closing admission."""
    if not expecting_telemetry(objects, name):
        return True
    lease = kube.get(LEASE, name, NAMESPACE)
    annotations = lease["metadata"]["annotations"]
    token = annotations.get(DRAIN)
    if not token:
        set_drain(kube, lease, str(uuid.uuid4()))
        return False
    try:
        status = read_status(annotations)
        return (
            status["drained"] == token
            and float(annotations["homelab.tfdraw.dev/last-activity"]) <= last_seen
            and not status["runs"]
            and not status["pending"]
            and not status.get("background")
            and annotations["homelab.tfdraw.dev/active"] == "0"
        )
    except (ValueError, KeyError, TypeError):
        return False


def parked(lease):
    return (
        lease.get("metadata", {})
        .get("annotations", {})
        .get(DRAIN, "")
        .startswith(PARKED_PREFIX)
    )
