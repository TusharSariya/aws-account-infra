"""Single-writer Chat placement. The only assignment is a guarded Node label."""

import math
import time
from datetime import datetime

from . import chat
from .config import INVENTORY
from .errors import RetryObservation
from .roles import SERVICE_HOST

POOL = "homelab.tfdraw.dev/stateless-compute"
OWNER = "homelab.tfdraw.dev/llm-chat-owner"
SELECTOR = {POOL: "true", OWNER: "true"}
NAMES = chat.REGISTRY[chat.GATEWAY]
ACTIVITY = "homelab.tfdraw.dev/last-activity"
INTENT = "chat-placement.json"


def member(meta):
    return meta.get("namespace") == chat.NAMESPACE and meta["name"] in NAMES


def deployments(objects):
    items = {
        d["metadata"]["name"]: d
        for d in objects.get("deployments", [])
        if member(d["metadata"])
    }
    specs = [
        d.get("spec", {}).get("template", {}).get("spec", {}) for d in items.values()
    ]
    if not any(OWNER in p.get("nodeSelector", {}) for p in specs):
        return {}
    if (
        set(items) != set(NAMES)
        or any(
            p.get("nodeSelector") != SELECTOR
            or any("persistentVolumeClaim" in v for v in p.get("volumes", []))
            or p.get("nodeName")
            for p in specs
        )
        or any(
            d["spec"].get("replicas", 1) not in {0, 1}
            or d["spec"].get("strategy", {}).get("type") != "Recreate"
            for d in items.values()
        )
    ):
        raise RetryObservation("Incomplete or unsafe portable Chat rollout")
    return items


def registered(objects):
    nodes = {n["metadata"]["name"]: n for n in objects["nodes"]}
    selected = []
    for n in nodes.values():
        if n["metadata"].get("labels", {}).get(OWNER) == "true":
            selected.append(n["metadata"]["name"])
    if len(selected) > 1:
        raise RetryObservation("Conflicting Chat assignments")
    workers = {}
    for host, entry in INVENTORY.items():
        n = nodes.get(entry["node"])
        if (
            not n
            or n["metadata"]["uid"] != entry["node_uid"]
            or n["status"]["nodeInfo"]["systemUUID"] != entry["system_uuid"]
        ):
            raise RetryObservation("Worker identity unavailable")
        workers[host] = n
    current = next(
        (h for h, n in workers.items() if n["metadata"]["name"] in selected), None
    )
    if selected and current is None:
        raise RetryObservation("Unknown Chat owner")
    return workers, current


def owner(objects):
    if not deployments(objects):
        return SERVICE_HOST
    return registered(objects)[1]


def route(gateway, objects):
    if gateway["name"] == chat.GATEWAY and gateway["namespace"] == chat.NAMESPACE:
        return owner(objects)
    if chat.enabled(gateway):
        return SERVICE_HOST
    return gateway["host"]


def ready(node):
    return any(
        c["type"] == "Ready" and c["status"] == "True"
        for c in node.get("status", {}).get("conditions", [])
    )


def select(workers, current, isolated, states):
    if current and not isolated:
        return current
    candidates = []
    for host in ("secondary", "primary"):
        node = workers[host]
        state = states[host]
        meta = node["metadata"]
        if (
            state.paused
            or state.shutdown_requested
            or state.pending
            or state.phase in {"blocked", "stopping", "draining"}
            or meta.get("labels", {}).get(POOL) != "true"
            or meta.get("deletionTimestamp")
        ):
            continue
        if ready(node):
            if (
                not node["spec"].get("unschedulable")
                and not any(
                    t["effect"] in {"NoSchedule", "NoExecute"}
                    for t in node["spec"].get("taints", [])
                )
                and state.phase in {"ready", "idle"}
            ):
                return host
        elif state.phase == "off":
            candidates.append(host)
    if not candidates:
        raise RetryObservation("No eligible Chat worker")
    return candidates[0]


def activity(objects):
    lease = next(
        (
            l
            for l in objects["leases"]
            if l["metadata"]["namespace"] == chat.NAMESPACE
            and l["metadata"]["name"] == chat.GATEWAY
        ),
        None,
    )
    if not lease:
        raise RetryObservation("Missing Chat gateway")
    stamp = float(lease["metadata"]["annotations"][ACTIVITY])
    now = time.time()
    if (
        not math.isfinite(stamp)
        or not 0 <= stamp <= now + 5
        or not 0
        <= now - datetime.fromisoformat(lease["spec"]["renewTime"]).timestamp()
        <= 30
        or not any(
            p["metadata"]["namespace"] == chat.NAMESPACE
            and p["metadata"].get("labels", {}).get("app") == chat.GATEWAY
            and p["metadata"]["uid"] == lease["spec"]["holderIdentity"]
            and not p["metadata"].get("deletionTimestamp")
            and ready(p)
            for p in objects["pods"]
        )
    ):
        raise RetryObservation("Invalid Chat gateway lease")
    return stamp


def reconcile(control, objects, seen):
    """Advance one guarded effect, retaining wake intent across crashes and label handoff."""
    items = deployments(objects)
    if not items:
        return
    if any(m != "automatic" for m in control.config["modes"].values()):
        raise RetryObservation("Portable Chat requires commissioned workers")
    workers, current = registered(objects)
    last = activity(objects)
    key = chat.NAMESPACE + "/" + chat.GATEWAY
    record = control.journal.read(INTENT, {})
    running = any(d["spec"].get("replicas", 1) for d in items.values())
    requested = last > seen.get(key, 0) and (key in seen or time.time() - last <= 30)
    if (
        not requested
        and not record
        and (not running or (current and ready(workers[current])))
    ):
        return
    if not record:
        record = {"uids": {k: v["metadata"]["uid"] for k, v in items.items()}}
        control.journal.write(INTENT, record)
    if record["uids"] != {k: v["metadata"]["uid"] for k, v in items.items()}:
        raise RetryObservation("Chat deployments changed during handoff")
    if any(
        a.get("operation")
        or a.get("status", {}).get("operationState", {}).get("phase")
        in {"Running", "Terminating"}
        for a in objects["applications"]
        if a["metadata"]["name"] == "homelab-llm-chat"
    ):
        raise RetryObservation("Chat sync in progress")

    isolated = False
    if current and not ready(workers[current]):
        observation = control.observation(current, objects)
        isolated = (
            observation.identity_ok
            and observation.power == "off"
            and not observation.maintenance
            and not observation.mains_transition
        )
        if not isolated and not observation.identity_ok:
            raise RetryObservation("Chat owner identity unverified")
    if (
        current
        and not isolated
        and not ready(workers[current])
        and "target" not in record
    ):
        # A temporary API or kubelet outage is not proof of isolation.
        return
    target = record.get("target") or select(workers, current, isolated, control.states)
    if (
        current
        and isolated
        and target == current
        and running
        and not requested
        and "target" in record
        and control.states[current].phase == "off"
    ):
        # A worker can fail while its deployment is still starting.
        target = select(workers, current, True, control.states)
        record.pop("target")
    if "target" not in record:
        record["target"] = target
        control.journal.write(INTENT, record)
    if control.states[target].paused or control.states[target].phase == "blocked":
        raise RetryObservation("Selected Chat worker unavailable")
    for p in objects["pods"]:
        meta = p["metadata"]
        bound = p["spec"].get("nodeName")
        if (
            meta.get("namespace") == chat.NAMESPACE
            and meta.get("labels", {}).get("app") in NAMES
            and bound
            and bound != INVENTORY[target]["node"]
        ):
            raise RetryObservation("Wait for old Chat pods to disappear before handoff")
    path = "/metadata/labels/" + OWNER.replace("/", "~1")
    if current and current != target:
        if not isolated:
            raise RetryObservation("Cannot transfer without confirmed isolation")
        with control.interlocks[current].guard():
            control.kube.guarded(
                "nodes", workers[current], [{"op": "remove", "path": path}]
            )
        return
    with control.interlocks[target].guard():
        node = workers[target]
        if node["metadata"].get("labels", {}).get(POOL) != "true":
            raise RetryObservation("Selected worker left the stateless pool")
        if not current:
            control.kube.guarded(
                "nodes", node, [{"op": "add", "path": path, "value": "true"}]
            )
            return
        state = control.states[target]
        if requested and ready(node):
            # Even short requests reset the same idle clock used by the old gateway.
            state.wake_requested = True
            control.persist(target)
        if not ready(node) or state.phase not in {"ready", "idle"}:
            state.wake_requested = True
            control.persist(target)
            return
        if node["spec"].get("unschedulable"):
            raise RetryObservation("Chat worker cordoned")
        for name in reversed(NAMES):
            obj = items[name]
            if obj["spec"].get("replicas", 1) == 0:
                control.kube.guarded(
                    "deployments",
                    obj,
                    [{"op": "add", "path": "/spec/replicas", "value": 1}],
                )
                return
            if (
                obj.get("status", {}).get("readyReplicas", 0) != 1
                or obj["status"].get("observedGeneration", 0)
                < obj["metadata"].get("generation", 0)
                or obj["status"].get("updatedReplicas", 1) != 1
            ):
                return
        control.journal.write(INTENT, {})
