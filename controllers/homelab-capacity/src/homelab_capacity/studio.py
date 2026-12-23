"""Placement and drain for the opt-in portable Studio deployment."""

import time
from uuid import uuid4

from . import chat, placement
from .capacity import quantity, requests
from .config import INVENTORY
from .effective import RESOURCES
from .errors import RetryObservation
from .kueue import FLAVORS, finished, owned
from .roles import SERVICE_HOST, WAKE_ORDER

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


def _fits(host, items, sample, objects):
    budget = sample.get("quotas", {})
    if not all(r in budget for r in RESOURCES):
        return False
    available = {r: quantity(budget[r]) for r in RESOURCES}
    templates = [d["spec"]["template"] for d in items.values()]
    if any(
        (len(templates) if r == "pods" else sum(requests(p, r) for p in templates))
        > available[r]
        for r in RESOURCES
    ):
        return False
    for w in objects["workloads"]:
        if not owned(w) or finished(w):
            continue
        admission = w["status"]["admission"]
        for a in admission.get("podSetAssignments", []):
            for r, flavor in a["flavors"].items():
                if r in available and FLAVORS.get(flavor) == host:
                    available[r] -= quantity(
                        a.get("resourceUsage", {}).get(
                            r, a.get("count", 1) if r == "pods" else "0"
                        )
                    )
    return all(
        (1 if r == "pods" else requests(items[WEB]["spec"]["template"], r))
        <= available[r]
        for r in RESOURCES
    )


def candidates(control, objects, items, workers, observations):
    awake, sleeping = [], []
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
            or node["metadata"].get("labels", {}).get(placement.POOL) != "true"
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
            annotations = node["metadata"].get("annotations", {})
            saved = control.journal.read(host + "-platform.json", {})
            if not (
                obs.power == "off"
                and saved.get("phase") == "quiesced"
                and saved.get("id")
                and saved.get("node", {}).get("metadata", {}).get("uid")
                == node["metadata"]["uid"]
                and annotations.get("homelab.tfdraw.dev/power-operation") == saved["id"]
                and annotations.get("homelab.tfdraw.dev/power-intent") == "sleep"
            ):
                continue
        sample = control.journal.read(host + "-capacity.json", {})
        limits = (
            control.config.get("capacity", {})
            .get("pool", {})
            .get("feasibilityProfiles", {})
        )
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
        if not _fits(host, items, {"quotas": measured}, objects):
            continue
        if (
            obs.power == "on"
            and obs.ready
            and 0 <= time.time() - sample.get("observed_at", 0) <= 30
        ):
            awake.append(host)
        elif obs.power == "off" and (not obs.mains_transition or obs.cloud_healthy):
            # Off workers cannot produce a fresh measurement. Their last safe
            # budget only permits boot; admission still needs a fresh sample.
            sleeping.append(host)
    return awake + sleeping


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


def _verified_ready(item):
    return (
        item["spec"].get("replicas") == 1
        and item.get("status", {}).get("readyReplicas") == 1
        and item["status"].get("observedGeneration", 0)
        >= item["metadata"].get("generation", 0)
    )


def _park_former_owner(control, objects, items, current, observation):
    if (
        not observation
        or not observation.identity_ok
        or observation.power != "off"
        or observation.maintenance
        or observation.mains_transition
    ):
        raise RetryObservation("Former Studio owner isolation is unverified")
    for name in reversed(NAMES):
        item = items.get(name)
        if item and item["spec"].get("replicas", 1):
            with control.interlocks[current].guard():
                control.kube.guarded(
                    "deployments",
                    item,
                    [{"op": "add", "path": "/spec/replicas", "value": 0}],
                )
            return False
    if any(pods(objects, name) for name in NAMES):
        raise RetryObservation("Wait for former Studio Pods to disappear")
    return True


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
    record = control.journal.read(JOURNAL, {})
    last = record.get("activity", 0)
    requested = stamp > last and -5 <= time.time() - stamp <= 30
    running = any(d["spec"].get("replicas", 1) for d in items.values())
    identities = {name: item["metadata"]["uid"] for name, item in items.items()}
    if (current and not record) or (record and record["uids"] != identities):
        raise RetryObservation("Verify Studio deployment identities before starting")
    if not requested and not record.get("starting"):
        return
    if record.get("deadline", float("inf")) < time.time() and record.get("starting"):
        raise RetryObservation(
            "Studio startup timed out; verify durable ownership before retry"
        )
    old = observations.get(current)
    state = control.states.get(current)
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
            if control.states[current].paused or old.maintenance:
                raise RetryObservation("Current Studio owner is paused")
            possible = [current]
        if not possible:
            raise RetryObservation("No eligible Studio worker with verified capacity")
        target = possible[0]
        if target != current and current:
            if not _park_former_owner(control, objects, items, current, old):
                return
        elif not current and (running or any(pods(objects, name) for name in NAMES)):
            raise RetryObservation("Studio replicas exist without an assigned owner")
        if not record or target != record["host"]:
            record.update(
                host=target,
                previous=record.get("generation", ""),
                generation=str(uuid4()),
            )
        record.update(
            uids=identities, activity=stamp, starting=True, deadline=time.time() + 1200
        )
        control.journal.write(JOURNAL, record)

    host = record["host"]
    obs = observations.get(host)
    target_state = control.states[host]
    if (
        not obs
        or not obs.identity_ok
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
    for name in NAMES:
        if name not in items:
            continue
        item = items[name]
        if not item["spec"].get("replicas", 1):
            _start(control, item, host, record)
            return
        if (
            item["spec"]["template"]["metadata"].get("annotations", {}).get(TOKEN)
            != record["generation"]
        ):
            raise RetryObservation("Studio template has a stale ownership generation")
        # Web must establish the durable fence before any optional role starts.
        if name == WEB and not _verified_ready(web):
            return
    if lease["metadata"]["annotations"].get(chat.DRAIN):
        chat.set_drain(control.kube, lease, "")
    record.update(starting=False, activity=max(stamp, record["activity"]))
    record.pop("deadline", None)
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
