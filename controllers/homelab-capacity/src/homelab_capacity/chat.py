"""Chat-specific shutdown safeguards. Only the always-on gateway can admit writes."""

import json
import math
import time
import uuid

NAMESPACE = "homelab-services"
GATEWAY = "llm-chat-gateway"
APPLICATIONS = {(NAMESPACE, "open-webui"), (NAMESPACE, "litellm")}
DRAIN = "homelab.tfdraw.dev/chat-drain"
STATUS = "homelab.tfdraw.dev/chat-status"
LEASE = "leases.coordination.k8s.io"


def enabled(gateway):
    return (
        gateway["name"] == GATEWAY
        and gateway["namespace"] == NAMESPACE
        and gateway["host"] == "primary"
        and gateway.get("activityPolicy") == "open-webui"
    )


def expecting_telemetry(objects):
    """A deliberately scaled-down application cannot report runs."""
    for item in objects["deployments"]:
        meta = item["metadata"]
        if (meta["namespace"], meta["name"]) == (NAMESPACE, "open-webui"):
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
    return status


def observe(objects, annotations, active):
    last = float(annotations["homelab.tfdraw.dev/last-activity"])
    if not math.isfinite(last) or last < 0:
        raise ValueError("Invalid chat activity")
    result = {"last_activity": last, "requests": active, "runs": None, "pending": None}
    if expecting_telemetry(objects):
        status = read_status(annotations)
        result.update(runs=status["runs"], pending=status["pending"])
    return result


def set_drain(kube, lease, value):
    kube.guarded(
        LEASE,
        lease,
        [
            {
                "op": "add",
                "path": "/metadata/annotations/homelab.tfdraw.dev~1chat-drain",
                "value": value,
            }
        ],
    )


def drained(kube, objects, last_seen):
    """Wait one reconciliation for a fresh zero-work sample *after* closing admission."""
    if not expecting_telemetry(objects):
        return True
    lease = kube.get(LEASE, GATEWAY, NAMESPACE)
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
            and annotations["homelab.tfdraw.dev/active"] == "0"
        )
    except (ValueError, KeyError, TypeError):
        return False
