"""Placement and drain for the opt-in portable Studio deployment."""

import time
from uuid import uuid4

from . import chat, placement
from .capacity import requests
from .config import INVENTORY
from .effective import RESOURCES
from .errors import RetryObservation
from .gateway import STUDIO_REQUEST
from .kueue import (
    finished,
    interactive_fits,
    interactive_headroom,
    reservation_usage,
    startup_budgets,
)
from .roles import SERVICE_HOST
from .roles import WAKE_ORDER as WAKE_ORDER

GATEWAY = "gemini-gateway"
POLICY = "gemini-studio-portable"
WEB = "gemini-studio"
GENERATION = "gemini-generation"
SYNC = "gemini-sync-owner"
ROLES = {GENERATION: "foregroundGeneration", SYNC: "foregroundSync"}
NAMES = (WEB, GENERATION, SYNC)
OWNER = "homelab.tfdraw.dev/gemini-studio-owner"
TOKEN = "homelab.tfdraw.dev/gemini-owner-generation"
PREVIOUS = "homelab.tfdraw.dev/gemini-previous-generation"
SELECTOR = {placement.POOL: "true", OWNER: "true"}
JOURNAL = "studio-placement.json"
STARTUP_SECONDS = 1200


def member(meta):
    return meta.get("namespace") == chat.NAMESPACE and meta.get("name") in NAMES


def enabled(gateway):
    return (
        gateway["name"] == GATEWAY
        and gateway["namespace"] == chat.NAMESPACE
        and gateway.get("activityPolicy") == POLICY
    )


def deployments(objects):
    items = {
        d["metadata"]["name"]: d
        for d in objects.get("deployments", [])
        if member(d["metadata"])
    }
    if not any(
        OWNER
        in d.get("spec", {}).get("template", {}).get("spec", {}).get("nodeSelector", {})
        for d in items.values()
    ):
        return {}
    if not {WEB, GENERATION} <= items.keys():
        raise RetryObservation("Portable Studio roles are incomplete")
    if any(
        d["metadata"].get("namespace") == chat.NAMESPACE
        and d["metadata"]["name"] in {"gemini-compression", "gemini-sync"}
        and d["spec"].get("replicas", 1)
        for d in objects.get("deployments", [])
    ):
        raise RetryObservation(
            "Legacy Studio workers must be stopped before portable startup"
        )
    for name, d in items.items():
        spec = d["spec"]
        pod = spec["template"]["spec"]
        selector = pod.get("nodeSelector", {})
        hostname = selector.get("kubernetes.io/hostname")
        if (
            {k: v for k, v in selector.items() if k != "kubernetes.io/hostname"}
            != SELECTOR
            or (hostname and hostname not in {n["node"] for n in INVENTORY.values()})
            or (spec.get("replicas", 1) and not hostname)
            or pod.get("nodeName")
            or any("persistentVolumeClaim" in v for v in pod.get("volumes", []))
            or spec.get("replicas", 1) not in {0, 1}
            or spec.get("strategy", {}).get("type") != "Recreate"
            or (
                name in {WEB, GENERATION}
                and not any(
                    env.get("name") == "STUDIO_REQUIRE_OWNER_FENCE"
                    and env.get("value") == "1"
                    for c in pod.get("containers", [])
                    for env in c.get("env", [])
                )
            )
        ):
            raise RetryObservation("Unsafe portable Studio Deployment")
    return items


def registered(objects):
    nodes = {n["metadata"]["name"]: n for n in objects["nodes"]}
    workers = {
        h: nodes[e["node"]]
        for h, e in INVENTORY.items()
        if e["node"] in nodes
        and nodes[e["node"]]["metadata"]["uid"] == e["node_uid"]
        and nodes[e["node"]]["status"]["nodeInfo"]["systemUUID"] == e["system_uuid"]
    }
    selected = [
        n["metadata"]["name"]
        for n in nodes.values()
        if n["metadata"].get("labels", {}).get(OWNER) == "true"
    ]
    owners = [h for h, n in workers.items() if n["metadata"]["name"] in selected]
    if selected and (len(selected) != 1 or len(owners) != 1):
        raise RetryObservation("Studio ownership is unresolved")
    return workers, next(iter(owners), None)


def owner(objects):
    if deployments(objects):
        return registered(objects)[1]
    return SERVICE_HOST


def pods(objects, name):
    return [
        p
        for p in objects["pods"]
        if p["metadata"].get("namespace") == chat.NAMESPACE
        and p["metadata"].get("labels", {}).get("app") == name
        and p.get("status", {}).get("phase") not in {"Succeeded", "Failed"}
    ]


def _fits(host, items, budget, headroom, usage):
    if not all(r in budget for r in RESOURCES):
        return False
    templates = [d["spec"]["template"] for d in items.values()]
    if any(
        (len(templates) if r == "pods" else sum(requests(p, r) for p in templates))
        > budget[r]
        for r in RESOURCES
    ):
        return False
    return interactive_fits(
        host, items[WEB]["spec"]["template"], budget, headroom, usage
    )


def candidates(control, objects, items, workers, observations):
    usage = reservation_usage(objects["workloads"])
    headroom = interactive_headroom(control.config.get("capacity", {}).get("pool", {}))
    return [
        host
        for host, budget in startup_budgets(control, workers, observations)
        if _fits(host, items, budget, headroom.get(host, {}), usage)
    ]


def activity(objects):
    lease = chat.gateway_lease(objects, GATEWAY)
    annotations = lease["metadata"]["annotations"]
    stamp = float(annotations[placement.ACTIVITY])
    if not 0 <= stamp <= time.time() + 5:
        raise RetryObservation("Invalid Studio gateway activity")
    return lease, stamp


def _set_owner(control, workers, host, *, remove=False):
    with control.interlocks[host].guard():
        path = "/metadata/labels/" + OWNER.replace("/", "~1")
        op = (
            {"op": "remove", "path": path}
            if remove
            else {"op": "add", "path": path, "value": "true"}
        )
        control.kube.guarded("nodes", workers[host], [op])


def _start(control, item, host, record):
    with control.interlocks[host].guard():
        template = item["spec"]["template"]
        annotations = {
            **template.get("metadata", {}).get("annotations", {}),
            TOKEN: record["generation"],
            PREVIOUS: record["previous"],
        }
        control.kube.guarded(
            "deployments",
            item,
            [
                {
                    "op": "add",
                    "path": "/spec/template/metadata/annotations",
                    "value": annotations,
                },
                {
                    "op": "add",
                    "path": "/spec/template/spec/nodeSelector/kubernetes.io~1hostname",
                    "value": INVENTORY[host]["node"],
                },
                {"op": "add", "path": "/spec/replicas", "value": 1},
            ],
        )


def _scale_observed(item):
    return item.get("status", {}).get("observedGeneration", 0) >= item["metadata"].get(
        "generation", 0
    )


def _verified_ready(item):
    return (
        item["spec"].get("replicas") == 1
        and item.get("status", {}).get("readyReplicas") == 1
        and _scale_observed(item)
    )


def _matches_owner(item, host, generation):
    template = item["spec"]["template"]
    return (
        template["metadata"].get("annotations", {}).get(TOKEN) == generation
        and template["spec"]["nodeSelector"].get("kubernetes.io/hostname")
        == INVENTORY[host]["node"]
    )


def _stop_role(control, items, host):
    for name in reversed(NAMES):
        item = items.get(name)
        if item and item["spec"].get("replicas", 1):
            with control.interlocks[host].guard():
                control.kube.guarded(
                    "deployments",
                    item,
                    [{"op": "add", "path": "/spec/replicas", "value": 0}],
                )
            return True
    return False


def _park_former_owner(control, objects, items, current, observation):
    if (
        not observation
        or not observation.identity_ok
        or observation.power != "off"
        or observation.maintenance
        or observation.mains_transition
    ):
        raise RetryObservation("Former Studio owner isolation is unverified")
    if _stop_role(control, items, current):
        return False
    if not all(map(_scale_observed, items.values())) or any(
        pods(objects, name) for name in NAMES
    ):
        raise RetryObservation("Wait for former Studio Pods to disappear")
    return True


def _track_startup_pods(control, objects, record):
    uids = set(record.get("startup_pods", []))
    observed = {
        pod["metadata"]["uid"]
        for pod in objects["pods"]
        if pod["metadata"].get("namespace") == chat.NAMESPACE
        and pod["metadata"].get("labels", {}).get("app") in NAMES
        and "uid" in pod["metadata"]
    }
    if observed - uids:
        record["startup_pods"] = sorted(uids | observed)
        control.journal.write(JOURNAL, record)


def _retire_start(control, objects, items, current, obs, lease, stamp, record):
    # An expired intent may still point at a different worker than the
    # registered owner. Leave that former owner's roles and gate alone.
    if current and current != record["host"]:
        raise RetryObservation("Timed-out Studio owner label has changed")
    role_pods = [pod for name in NAMES for pod in pods(objects, name)]
    annotations = lease["metadata"]["annotations"]
    token = annotations.get(chat.DRAIN)
    running = [item for item in items.values() if item["spec"].get("replicas", 1)]
    if running:
        if not current or not obs or not obs.identity_ok:
            raise RetryObservation("Timed-out Studio owner observation is unavailable")
        state = control.states[current]
        if (
            obs.maintenance
            or obs.mains_transition
            or state.paused
            or state.phase in {"blocked", "stopping"}
        ):
            raise RetryObservation("Timed-out Studio owner is unavailable")
        if any(
            pod["spec"].get("nodeName") not in {None, "", INVENTORY[current]["node"]}
            for pod in role_pods
        ):
            raise RetryObservation("Studio Pods are outside the timed-out owner")
        if any(
            not _matches_owner(item, current, record["generation"]) for item in running
        ):
            raise RetryObservation("Timed-out Studio roles have stale ownership")
        if obs.power == "off":
            _park_former_owner(control, objects, items, current, obs)
            return
        if obs.power != "on":
            raise RetryObservation("Timed-out Studio owner power is unverified")
        if not token:
            token = record.get("timeout_drain") or str(uuid4())
            record["timeout_drain"] = token
            control.journal.write(JOURNAL, record)
            with control.interlocks[current].guard():
                chat.set_drain(control.kube, lease, token)
            return
        if token != record.get("timeout_drain"):
            raise RetryObservation("Timed-out Studio roles have a separate drain")
        if not drained(control, objects, stamp):
            raise RetryObservation("Timed-out Studio roles are awaiting drain")
        _stop_role(control, items, current)
        return

    if role_pods or not all(map(_scale_observed, items.values())):
        raise RetryObservation("Timed-out Studio Pods are still retiring")
    startup_pods = set(record.get("startup_pods", []))
    if any(
        not finished(w) and placement.matches_pods(w, startup_pods)
        for w in objects["workloads"]
    ):
        raise RetryObservation("Timed-out Studio quota is still retiring")
    if token and token == record.get("timeout_drain"):
        with control.interlocks[record["host"]].guard():
            chat.set_drain(control.kube, lease, "")
    record.pop("timeout_drain", None)
    record.pop("startup_pods", None)
    record["retiring"] = False
    control.journal.write(JOURNAL, record)


def reconcile(control, objects, observations):
    items = deployments(objects)
    if not items:
        return
    if any(
        (
            app.get("operation")
            or app.get("status", {}).get("operationState", {}).get("phase")
            in {"Running", "Terminating"}
        )
        for app in objects["applications"]
        if app["metadata"]["name"] == "homelab-gemini-studio"
    ):
        raise RetryObservation("Studio release is in progress")
    workers, current = registered(objects)
    lease, stamp = activity(objects)
    if chat.parked(lease):
        return  # The release owns this gate until its verified reopening.
    record = control.journal.read(JOURNAL, {})
    last = record.get("activity", 0)
    # Older gateways publish only the activity stamp. Upgraded gateways
    # identify a new request separately from completions and drain telemetry.
    try:
        request = float(lease["metadata"]["annotations"].get(STUDIO_REQUEST, stamp))
    except (TypeError, ValueError):
        raise RetryObservation("Invalid Studio gateway request") from None
    if not 0 <= request <= stamp:
        raise RetryObservation("Invalid Studio gateway request")
    last_request = record.get("request", last)
    requested = request > last_request and -5 <= time.time() - request <= 30
    running = any(d["spec"].get("replicas", 1) for d in items.values())
    identities = {name: item["metadata"]["uid"] for name, item in items.items()}
    if (current and not record) or (record and record["uids"] != identities):
        raise RetryObservation("Verify Studio deployment identities before starting")
    if record.get("starting") or record.get("retiring"):
        _track_startup_pods(control, objects, record)
    if record.get("starting"):
        timed_out = time.time() >= record.get("deadline", float("inf"))
        shutdown = control.states[record["host"]].shutdown_requested
    else:
        timed_out = shutdown = False
    if timed_out or shutdown:
        # A web process may have committed the durable CAS before readiness.
        # Keep both generations even if the last Kubernetes write was ambiguous.
        record.update(
            starting=False,
            cancelled=True,
            retiring=current in {None, record["host"]},
            activity=max(last, stamp),
            request=max(last_request, request),
        )
        record.pop("deadline", None)
        control.journal.write(JOURNAL, record)
        reason = "timed out" if timed_out else "cancelled by worker shutdown"
        raise RetryObservation(
            f"Studio startup {reason}; retiring the attempted startup"
        )
    old = observations.get(current)
    state = control.states.get(current)
    if not record.get("starting") and (
        not requested or (record.get("retiring") and state and state.shutdown_requested)
    ):
        if record.get("retiring"):
            _retire_start(control, objects, items, current, old, lease, stamp, record)
        return
    cancelling_drain = bool(
        old
        and old.power == "on"
        and old.identity_ok
        and not old.maintenance
        and state
        and state.phase == "draining"
        and not state.paused
        and not state.shutdown_requested
    )
    if (
        requested
        and old
        and current == record.get("host")
        and not old.maintenance
        and not state.paused
        and not state.shutdown_requested
        and (old.ready or cancelling_drain)
    ):
        old.demand = True
    if not record.get("starting"):
        possible = candidates(control, objects, items, workers, observations)
        if cancelling_drain:
            possible = [current]
        elif current and running and old and old.ready:
            if current not in possible and not _verified_ready(items[WEB]):
                raise RetryObservation("Current Studio owner is unavailable")
            if state.paused or state.shutdown_requested or old.maintenance:
                raise RetryObservation("Current Studio owner is unavailable")
            possible = [current]
        if not possible:
            raise RetryObservation("No eligible Studio worker with verified capacity")
        target = possible[0]
        if target != current and current:
            if not _park_former_owner(control, objects, items, current, old):
                return
        elif not current and (running or any(pods(objects, name) for name in NAMES)):
            raise RetryObservation("Studio replicas exist without an assigned owner")
        if record.get("cancelled"):
            record["host"] = target
        elif not record or target != record["host"]:
            record.update(
                host=target,
                previous=record.get("generation", ""),
                generation=str(uuid4()),
            )
        token = lease["metadata"]["annotations"].get(chat.DRAIN)
        if not record.get("cancelled") or token == record.get("timeout_drain"):
            record["resume_drain"] = token
        record.pop("retiring", None)
        record.update(
            uids=identities,
            activity=stamp,
            request=request,
            starting=True,
            deadline=time.time() + STARTUP_SECONDS,
        )
        control.journal.write(JOURNAL, record)

    host = record["host"]
    obs = observations.get(host)
    target_state = control.states[host]
    if (
        not obs
        or not obs.identity_ok
        or (obs.maintenance and target_state.phase not in {"waking", "restoring"})
        or target_state.paused
        or target_state.shutdown_requested
        or target_state.phase in {"blocked", "stopping"}
    ):
        raise RetryObservation("Selected Studio worker is unavailable")
    if current != host:
        if current:
            if _park_former_owner(
                control, objects, items, current, observations.get(current)
            ):
                _set_owner(control, workers, current, remove=True)
        else:
            if running or any(pods(objects, name) for name in NAMES):
                raise RetryObservation(
                    "Studio replicas exist without an assigned owner"
                )
            _set_owner(control, workers, host)
        return
    if target_state.phase == "draining":
        obs.demand = True
        return
    if not obs.ready:
        if (
            not running
            and not cancelling_drain
            and control.states[host].phase not in {"waking", "restoring"}
            and host not in candidates(control, objects, items, workers, observations)
        ):
            raise RetryObservation("Studio owner cannot be safely woken")
        obs.demand = True
        return
    obs.demand = True
    web = items[WEB]
    if any(
        item["spec"].get("replicas", 1)
        and not _matches_owner(item, host, record["generation"])
        for item in items.values()
    ):
        raise RetryObservation("Studio template has a stale ownership generation")
    for name in NAMES:
        if name not in items:
            continue
        item = items[name]
        if not item["spec"].get("replicas", 1):
            _start(control, item, host, record)
            return
        # Web must establish the durable fence before any optional role starts.
        if name == WEB and not _verified_ready(web):
            return
    token = lease["metadata"]["annotations"].get(chat.DRAIN)
    if token and token == record.get("resume_drain"):
        with control.interlocks[host].guard():
            chat.set_drain(control.kube, lease, "")
    record.update(
        starting=False,
        activity=max(stamp, record["activity"]),
        request=max(request, last_request),
    )
    for key in (
        "deadline",
        "cancelled",
        "resume_drain",
        "timeout_drain",
        "startup_pods",
    ):
        record.pop(key, None)
    control.journal.write(JOURNAL, record)


def drained(control, objects, last_seen):
    items = deployments(objects)
    if not items or not items[WEB]["spec"].get("replicas", 1):
        return not any(
            item["spec"].get("replicas", 1)
            or any(p["spec"].get("nodeName") for p in pods(objects, name))
            for name, item in items.items()
        )
    lease, _ = activity(objects)
    if chat.parked(lease):
        return False
    annotations = lease["metadata"]["annotations"]
    token = annotations.get(chat.DRAIN)
    if not token:
        chat.set_drain(control.kube, lease, str(uuid4()))
        return False
    try:
        sample = chat.read_status(annotations)
        if (
            sample["drained"] != token
            or float(annotations[placement.ACTIVITY]) > last_seen
            or annotations["homelab.tfdraw.dev/active"] != "0"
            or sample["runs"]
            or sample["pending"]
            or sample.get("background")
        ):
            return False
    except (KeyError, ValueError, TypeError):
        return False
    record = control.journal.read(JOURNAL, {})
    if sample.get("generation") != record.get("generation") or not record:
        return False
    for name, key in ROLES.items():
        item = items.get(name)
        if item and (
            _verified_ready(item)
            or any(p["spec"].get("nodeName") for p in pods(objects, name))
        ):
            role = sample.get(key)
            if not role or role.get("drained") != token or role.get("pending") != 0:
                return False
    return True
