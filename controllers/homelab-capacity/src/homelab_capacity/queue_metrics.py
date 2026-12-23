"""Bounded, read-only queue observations for the private coordinator scrape."""

from collections import defaultdict
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

from .aging_native import job_owner
from .kueue import finished, interactive_priority, owned, pending_hosts
from .policy import owner

PREFIX = "homelab_kueue_"


def transition(obj, name):
    return next(
        (
            c
            for c in obj.get("status", {}).get("conditions", [])
            if c.get("type") == name and c.get("status") == "True"
        ),
        None,
    )


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.timestamp() if parsed.tzinfo else None
    except (TypeError, ValueError, OverflowError):
        return None


def role_for(workload, pods):
    namespace = workload["metadata"]["namespace"]
    if namespace in ("arc-runners", "homelab-jobs", "homelab-models"):
        return {"arc-runners": "ci", "homelab-jobs": "argo", "homelab-models": "ai"}[
            namespace
        ]
    job = job_owner(workload)
    if job:
        name = job.get("name", "")
        for role in ("compression", "sync"):
            if name.startswith(f"gemini-{role}-"):
                return role
    for pod in pods:
        app = pod["metadata"].get("labels", {}).get("app", "")
        if app in {"open-webui", "litellm"}:
            return "chat"
        if app in {"gemini-studio", "gemini-generation"}:
            return "studio"
    return "application"


def pod_started(pod):
    status = pod.get("status", {})
    if status.get("phase") == "Succeeded" or transition(pod, "Ready"):
        return True
    return any(
        state.get("startedAt")
        for container in status.get("containerStatuses", [])
        for state in (
            container.get("state", {}).get("running", {}),
            container.get("state", {}).get("terminated", {}),
            container.get("lastState", {}).get("terminated", {}),
        )
    )


def queue_samples(objects, *, now, first_eligible=None, aging_alert_seconds=1800):
    """Aggregate current waiting phases. Eligibility comes only from a fresh planner."""
    children = defaultdict(list)
    for pod in objects["pods"]:
        meta = pod["metadata"]
        if meta.get("deletionTimestamp"):
            continue
        children[meta["uid"]].append(pod)
        parent = owner(pod)
        if parent and parent.get("kind") == "Job" and parent.get("uid"):
            children[parent["uid"]].append(pod)

    ages = defaultdict(list)

    def record(labels, stage, since):
        if isinstance(since, (int, float)) and 0 <= since <= now:
            ages[(*labels, stage)].append(now - since)

    for workload in objects["workloads"]:
        meta = workload["metadata"]
        spec = workload.get("spec", {})
        if (
            meta.get("deletionTimestamp")
            or spec.get("active") is False
            or finished(workload)
            or not (owned(workload) or pending_hosts(workload))
        ):
            continue
        parent = owner(workload)
        supported = (
            parent and parent.get("kind") in {"Pod", "Job"} and parent.get("uid")
        )
        pods = children.get(parent["uid"], []) if supported else []
        labels = (
            "interactive" if interactive_priority(workload) else "standard",
            role_for(workload, pods),
        )
        admitted = transition(workload, "Admitted")
        reserved = transition(workload, "QuotaReserved")
        if admitted:
            if supported and not any(pod_started(pod) for pod in pods):
                record(
                    labels,
                    "admitted_waiting_start",
                    timestamp(admitted.get("lastTransitionTime")),
                )
        elif reserved:
            record(
                labels,
                "reserved_waiting_admission",
                timestamp(reserved.get("lastTransitionTime")),
            )
        elif not workload.get("status", {}).get("admission"):
            record(labels, "unreserved", timestamp(meta.get("creationTimestamp")))
            if first_eligible is not None:
                record(labels, "eligible_unreserved", first_eligible.get(meta["uid"]))

    lines = [f"{PREFIX}observed_timestamp_seconds {now:.3f}"]
    if first_eligible is not None:
        lines.append(f"{PREFIX}aging_alert_threshold_seconds {aging_alert_seconds}")
    for (priority, role, stage), values in sorted(ages.items()):
        labels = f'{{priority_class="{priority}",role="{role}",stage="{stage}"}}'
        lines.append(f"{PREFIX}oldest_wait_seconds{labels} {max(values):.3f}")
        lines.append(f"{PREFIX}waiting_workloads{labels} {len(values)}")
    return ("\n".join(lines) + "\n").encode()


class QueueMetrics:
    """Serve the last completed observation without doing work on scrape."""

    def __init__(self):
        self.payload = b""

    def publish(self, objects, **kwargs):
        self.payload = queue_samples(objects, **kwargs)

    def start(self, port):
        metrics = self

        class Handler(BaseHTTPRequestHandler):
            def setup(self):
                self.request.settimeout(2)
                super().setup()

            def do_GET(self):  # noqa: N802 - HTTP handler API
                if self.path != "/metrics":
                    self.send_error(404)
                    return
                body = metrics.payload
                self.send_response(200 if body else 503)
                self.send_header("Content-Type", "text/plain; version=0.0.4")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        server = HTTPServer(("", port), Handler)
        Thread(target=server.serve_forever, name="queue-metrics", daemon=True).start()
        return server
