"""Single-writer Chat placement under a guarded Node ownership label."""

import math
import time
import uuid
from datetime import datetime

from . import chat
from .config import INVENTORY
from .errors import RetryObservation
from .kueue import STATELESS_POOL as POOL
from .kueue import (
    assigned_hosts,
    finished,
    interactive_fits,
    interactive_headroom,
    owned,
    reservation_usage,
    startup_budgets,
)
from .roles import SERVICE_HOST

OWNER = "homelab.tfdraw.dev/llm-chat-owner"
SELECTOR = {POOL: "true", OWNER: "true"}
NAMES = chat.REGISTRY[chat.GATEWAY]
ACTIVITY = "homelab.tfdraw.dev/last-activity"
INTENT = "chat-placement.json"
ACTIVITY_JOURNAL = "gateway-activity.json"
QUEUE = "kueue.x-k8s.io/queue-name"
INTERACTIVE = "homelab-interactive"
STARTUP_SECONDS = 300
# Matches the lifecycle recovery bound for a host that never finishes booting.
BOOT_SECONDS = 1200
HOSTNAME = "kubernetes.io/hostname"


def grouped(items):
    return (
        items.get("open-webui", {}).get("metadata", {}).get("labels", {}).get(QUEUE)
        == INTERACTIVE
    )


def member(meta):
    return meta.get("namespace") == chat.NAMESPACE and meta["name"] in NAMES


def valid_selector(name, spec, is_grouped):
    selector = spec.get("nodeSelector", {}).copy()
    hostname = selector.pop(HOSTNAME, None)
    return selector == SELECTOR and (
        hostname is None
        or (
            is_grouped
            and name == "open-webui"
            and hostname in {entry["node"] for entry in INVENTORY.values()}
        )
    )


def deployments(objects):
    items = {
        d["metadata"]["name"]: d
        for d in objects.get("deployments", [])
        if member(d["metadata"])
    }
    specs = {
        name: d.get("spec", {}).get("template", {}).get("spec", {})
        for name, d in items.items()
    }
    if not any(OWNER in p.get("nodeSelector", {}) for p in specs.values()):
        return {}
    is_grouped = grouped(items)
    if (
        set(items) != set(NAMES)
        or any(
            not valid_selector(name, spec, is_grouped)
            or any("persistentVolumeClaim" in v for v in spec.get("volumes", []))
            or spec.get("nodeName")
            for name, spec in specs.items()
        )
        or any(
            d["spec"].get("replicas", 1) not in {0, 1}
            or d["spec"].get("strategy", {}).get("type") != "Recreate"
            for d in items.values()
        )
    ):
        raise RetryObservation("Incomplete or unsafe portable Chat rollout")
    if is_grouped:
        web, legacy = (items[name]["spec"] for name in NAMES)
        template = web["template"]
        if (
            legacy.get("replicas") != 0
            or (
                web.get("replicas", 1)
                and HOSTNAME not in template["spec"]["nodeSelector"]
            )
            or template.get("metadata", {}).get("labels", {}).get(QUEUE) != INTERACTIVE
            or {c["name"] for c in template["spec"].get("containers", [])} != set(NAMES)
        ):
            raise RetryObservation("Incomplete grouped Chat rollout")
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


def gateway_lease(objects):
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
    return lease


def chat_pods(objects):
    return [
        p
        for p in objects["pods"]
        if p["metadata"].get("namespace") == chat.NAMESPACE
        and p["metadata"].get("labels", {}).get("app") in NAMES
    ]


def reconcile_group_start(
    control, objects, record, deployment, *, can_start, booted=True
):
    # The gateway confirms that it installed the fence before any Pod can serve.
    # Keep it closed on denial, timeout or an ambiguous write until Pods exit.
    replicas = deployment["spec"].get("replicas", 1)
    pods = chat_pods(objects)
    token = record.get("startup_token")
    if not token:
        if replicas or pods or not can_start:
            return
        token = chat.STARTUP_PREFIX + str(uuid.uuid4())
        record["startup_token"] = token
        control.journal.write(INTENT, record)
    lease = gateway_lease(objects)
    annotations = lease["metadata"]["annotations"]
    if annotations.get(chat.DRAIN) != token:
        chat.set_drain(control.kube, lease, token)
        return
    if annotations.get(chat.STARTUP_ACK) != token:
        return

    if "startup_deadline" not in record:
        if not can_start or pods:
            return
        record["startup_deadline"] = time.time() + STARTUP_SECONDS
        if not booted:
            record["startup_deadline"] += BOOT_SECONDS
            record["startup_booting"] = True
        control.journal.write(INTENT, record)
    elif booted and record.get("startup_booting"):
        # A cold worker takes longer to boot than Chat takes to start. Begin the
        # ordinary limit once the worker is usable, never extending the total.
        del record["startup_booting"]
        record["startup_deadline"] = min(
            record["startup_deadline"], time.time() + STARTUP_SECONDS
        )
        control.journal.write(INTENT, record)

    pod_uids = sorted(
        {p["metadata"]["uid"] for p in pods} | set(record.get("startup_pods", []))
    )
    if pod_uids != record.get("startup_pods", []):
        record["startup_pods"] = pod_uids
        control.journal.write(INTENT, record)
    status = deployment.get("status", {})
    if not record.get("startup_stopping") and time.time() < record["startup_deadline"]:
        if not replicas and can_start and not pods:
            scale(control, deployment, 1, host=record["target"])
        elif replicas and rollout_ready(deployment) and len(pods) == 1:
            pod = pods[0]
            expected_node = INVENTORY[record["target"]]["node"]
            if (
                pod["spec"].get("nodeName") == expected_node
                and not pod["metadata"].get("deletionTimestamp")
                and ready(pod)
                and group_admitted(objects, pod, record["target"])
            ):
                control.journal.write(INTENT, {})
        return
    if not record.get("startup_stopping"):
        record["startup_stopping"] = True
        control.journal.write(INTENT, record)
    if replicas:
        scale(control, deployment, 0)
    elif (
        not pods
        and status.get("observedGeneration", 0)
        >= deployment["metadata"].get("generation", 0)
        and not any(
            owned(w) and not finished(w) and matches_pods(w, pod_uids)
            for w in objects["workloads"]
        )
    ):
        print(
            "Chat grouped startup timed out. Startup Pod and quota retired.", flush=True
        )
        control.journal.write(INTENT, {})


def matches_pods(workload, uids):
    return any(
        owner.get("kind") == "Pod" and owner.get("uid") in uids
        for owner in workload["metadata"].get("ownerReferences", [])
    )


def group_admitted(objects, pod, host):
    return any(
        matches_pods(workload, {pod["metadata"]["uid"]})
        and any(
            c["type"] == "Admitted" and c["status"] == "True"
            for c in workload.get("status", {}).get("conditions", [])
        )
        and assigned_hosts(workload) == {host}
        for workload in objects["workloads"]
    )


def scale(control, deployment, replicas, *, host=None):
    patch = [{"op": "add", "path": "/spec/replicas", "value": replicas}]
    if host is not None:
        # ResourceFlavor matches hostname. The ownership label is an additional
        # scheduler fence and deliberately absent from the static flavors.
        patch.append(
            {
                "op": "add",
                "path": "/spec/template/spec/nodeSelector/kubernetes.io~1hostname",
                "value": INVENTORY[host]["node"],
            }
        )
    control.kube.guarded("deployments", deployment, patch)


def rollout_ready(obj):
    status = obj.get("status", {})
    return (
        status.get("readyReplicas", 0) == 1
        and status.get("observedGeneration", 0) >= obj["metadata"].get("generation", 0)
        and status.get("updatedReplicas", 1) == 1
    )


def startup_fenced(control):
    return bool(control.journal.read(INTENT, {}).get("startup_token"))


def wait_for_group_capacity(control, lease, record, seen, key, last, requested):
    now = time.time()
    if "capacity_deadline" not in record or (
        requested and last > record["capacity_activity"]
    ):
        record.update(capacity_deadline=now + STARTUP_SECONDS, capacity_activity=last)
        control.journal.write(INTENT, record)
    if now < record["capacity_deadline"]:
        return True
    # Persist the consumed activity before clearing a fence or removing the
    # intent. A process restart must not requeue the same timed-out request.
    seen[key] = max(seen.get(key, 0), record["capacity_activity"])
    control.journal.write(ACTIVITY_JOURNAL, seen)
    token = record.get("startup_token")
    if token and lease["metadata"]["annotations"].get(chat.DRAIN) == token:
        chat.set_drain(control.kube, lease, "")
    control.journal.write(INTENT, {})
    return False


def reconcile(control, objects, seen, observations=None):
    """Advance one guarded effect, retaining wake intent across crashes and label handoff."""
    items = deployments(objects)
    if not items:
        return
    if any(m != "automatic" for m in control.config["modes"].values()):
        raise RetryObservation("Portable Chat requires commissioned workers")
    workers, current = registered(objects)
    lease = gateway_lease(objects)
    annotations = lease["metadata"]["annotations"]
    if chat.parked(lease):
        token = annotations[chat.DRAIN]
        if (
            annotations.get(chat.PARKED_ACK) != token
            and not any(d["spec"].get("replicas", 1) for d in items.values())
            and not chat_pods(objects)
        ):
            control.journal.write(INTENT, {})
            control.kube.guarded(
                chat.LEASE,
                lease,
                [
                    {
                        "op": "add",
                        "path": "/metadata/annotations/"
                        + chat.PARKED_ACK.replace("/", "~1"),
                        "value": token,
                    }
                ],
            )
        return
    last = float(annotations[ACTIVITY])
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

    if (
        grouped(items)
        and record.get("startup_token")
        and (
            record.get("startup_stopping")
            or time.time() >= record.get("startup_deadline", math.inf)
        )
    ):
        reconcile_group_start(
            control, objects, record, items["open-webui"], can_start=False
        )
        return
    web = items["open-webui"]
    needs_group_capacity = (
        grouped(items) and not web["spec"].get("replicas", 1) and not chat_pods(objects)
    )
    if (
        needs_group_capacity
        and "startup_deadline" not in record
        and not wait_for_group_capacity(
            control, lease, record, seen, key, last, requested
        )
    ):
        return

    isolated = False
    if current and not ready(workers[current]):
        observation = (
            control.observation(current, objects)
            if observations is None
            else observations.get(current)
        )
        if observation is None:
            raise RetryObservation("Chat owner observation unavailable")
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
    if needs_group_capacity:
        template = web["spec"]["template"]
        usage = reservation_usage(objects["workloads"])
        headroom = interactive_headroom(
            control.config.get("capacity", {}).get("pool", {})
        )
        candidates = [
            host
            for host, budget in startup_budgets(control, workers, observations or {})
            if (not current or isolated or host == current)
            and interactive_fits(host, template, budget, headroom.get(host, {}), usage)
        ]
        if not candidates:
            raise RetryObservation("No eligible Chat worker with verified capacity")
        target = record.get("target")
        if target not in candidates:
            target = candidates[0]
            record["target"] = target
            control.journal.write(INTENT, record)
    else:
        target = record.get("target") or select(
            workers, current, isolated, control.states
        )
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
    for pod in chat_pods(objects):
        bound = pod["spec"].get("nodeName")
        if bound and bound != INVENTORY[target]["node"]:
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
        if grouped(items):
            if not record.get("startup_token") and rollout_ready(web):
                if requested and ready(node):
                    state.wake_requested = True
                    control.persist(target)
                control.journal.write(INTENT, {})
            else:
                # Submit an owner-constrained Pod even on a sleeping worker.
                # Only feasible Kueue demand can request a cold wake.
                booted = (
                    state.phase in {"ready", "idle"}
                    and ready(node)
                    and not node["spec"].get("unschedulable")
                )
                reconcile_group_start(
                    control,
                    objects,
                    record,
                    web,
                    can_start=state.phase == "off" or booted,
                    booted=booted,
                )
            return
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
                scale(control, obj, 1)
                return
            if not rollout_ready(obj):
                return
        control.journal.write(INTENT, {})
