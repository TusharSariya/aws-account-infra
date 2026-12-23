"""Placement cutover must fail closed without affecting legacy Chat or Gemini."""

import time
from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from homelab_capacity import chat
from homelab_capacity import placement as p
from homelab_capacity.config import INVENTORY
from homelab_capacity.errors import RetryObservation
from homelab_capacity.journal import Journal
from homelab_capacity.lifecycle import Observation, State
from homelab_capacity.policy import classify


def inventory():
    nodes = [
        {
            "metadata": {
                "name": v["node"],
                "uid": v["node_uid"],
                "labels": {p.POOL: "true"},
            },
            "spec": {},
            "status": {"nodeInfo": {"systemUUID": v["system_uuid"]}, "conditions": []},
        }
        for v in INVENTORY.values()
    ]
    deployments = [
        {
            "metadata": {"namespace": chat.NAMESPACE, "name": name, "uid": name},
            "spec": {
                "replicas": 0,
                "strategy": {"type": "Recreate"},
                "template": {"spec": {"nodeSelector": p.SELECTOR.copy()}},
            },
        }
        for name in p.NAMES
    ]
    gateway = {
        "metadata": {
            "namespace": chat.NAMESPACE,
            "name": "gateway-pod",
            "uid": "pod",
            "labels": {"app": chat.GATEWAY},
        },
        "status": {"conditions": [{"type": "Ready", "status": "True"}]},
        "spec": {"nodeName": "talos-cp-01"},
    }
    lease = {
        "metadata": {
            "namespace": chat.NAMESPACE,
            "name": chat.GATEWAY,
            "annotations": {p.ACTIVITY: str(time.time())},
        },
        "spec": {"holderIdentity": "pod", "renewTime": datetime.now(UTC).isoformat()},
    }
    return {
        "nodes": nodes,
        "deployments": deployments,
        "pods": [gateway],
        "leases": [lease],
        "applications": [],
        "replicasets": [],
        "jobs": [],
        "workloads": [],
        "backups": [],
    }


def online(objects, host):
    workers, _ = p.registered(objects)
    workers[host]["status"]["conditions"] = [{"type": "Ready", "status": "True"}]


def controller(tmp_path):
    def patch(resource, obj, changes):
        change, *additional = changes
        if resource == "nodes":
            labels = obj["metadata"]["labels"]
            if change["op"] == "remove":
                del labels[p.OWNER]
            else:
                assert change["value"] == "true"
                labels[p.OWNER] = "true"
        elif resource == chat.LEASE:
            key = change["path"].rsplit("/", 1)[1].replace("~1", "/")
            assert key in {chat.DRAIN, chat.PARKED_ACK}
            obj["metadata"]["annotations"][key] = change["value"]
        else:
            assert resource == "deployments"
            assert change["path"] == "/spec/replicas"
            obj["spec"]["replicas"] = change["value"]
            for pin in additional:
                assert pin["path"].endswith("kubernetes.io~1hostname")
                obj["spec"]["template"]["spec"]["nodeSelector"][p.HOSTNAME] = pin[
                    "value"
                ]

    return SimpleNamespace(
        states={k: State(phase="off") for k in INVENTORY},
        config={"modes": dict.fromkeys(INVENTORY, "automatic")},
        journal=Journal(tmp_path),
        persist=lambda h: None,
        interlocks={k: SimpleNamespace(guard=nullcontext) for k in INVENTORY},
        kube=SimpleNamespace(guarded=patch),
        observation=lambda host, objects: Observation(power="off", identity_ok=True),
    )


def test_legacy_and_gemini_never_follow_new_assignment():
    o = inventory()
    o["nodes"][1]["metadata"]["labels"][p.OWNER] = "true"
    assert (
        p.route(
            {"namespace": chat.NAMESPACE, "name": "gemini-gateway", "host": "primary"},
            o,
        )
        == "primary"
    )
    for d in o["deployments"]:
        d["spec"]["template"]["spec"] = {"nodeSelector": {"role": "primary"}}
    assert p.owner(o) == "primary"
    p.reconcile(None, o, {})


@pytest.mark.parametrize(
    "fault",
    ["uid", "uuid", "split", "volume", "partial", "replicas", "strategy", "lease"],
)
def test_invalid_inventory_never_selects(tmp_path, fault):
    o = inventory()
    node = o["nodes"][0]
    spec = o["deployments"][0]["spec"]
    if fault == "uid":
        node["metadata"]["uid"] = "unknown"
    if fault == "uuid":
        node["status"]["nodeInfo"]["systemUUID"] = "unknown"
    if fault == "split":
        for n in o["nodes"]:
            n["metadata"]["labels"][p.OWNER] = "true"
    if fault == "volume":
        spec["template"]["spec"]["volumes"] = [{"persistentVolumeClaim": {}}]
    if fault == "partial":
        o["deployments"].pop()
    if fault == "replicas":
        spec["replicas"] = 2
    if fault == "strategy":
        spec["strategy"]["type"] = "RollingUpdate"
    if fault == "lease":
        o["leases"][0]["spec"]["holderIdentity"] = "old"
    with pytest.raises(RetryObservation):
        p.reconcile(controller(tmp_path), o, {})


def test_cold_wake_and_restore_order(tmp_path):
    o = inventory()
    ctrl = controller(tmp_path)
    p.reconcile(ctrl, o, {})
    assert p.owner(o) == "secondary"
    seen = {chat.NAMESPACE + "/" + chat.GATEWAY: time.time()}
    p.reconcile(ctrl, o, seen)
    assert ctrl.states["secondary"].wake_requested
    assert not ctrl.states["primary"].wake_requested
    online(o, "secondary")
    ctrl.states["secondary"].phase = "ready"
    p.reconcile(ctrl, o, seen)
    web, llm = o["deployments"]
    assert llm["spec"]["replicas"] == 1 and web["spec"]["replicas"] == 0
    p.reconcile(ctrl, o, seen)
    assert web["spec"]["replicas"] == 0
    llm["status"] = {"readyReplicas": 1}
    p.reconcile(ctrl, o, seen)
    assert web["spec"]["replicas"] == 1
    web["status"] = {"readyReplicas": 1}
    p.reconcile(ctrl, o, seen)
    assert not ctrl.journal.read(p.INTENT)


def test_running_worker_wins_but_only_after_isolation(tmp_path):
    o = inventory()
    ctrl = controller(tmp_path)
    o["nodes"][1]["metadata"]["labels"][p.OWNER] = "true"
    online(o, "primary")
    ctrl.states["primary"].phase = "idle"
    o["deployments"][0]["spec"]["replicas"] = 1
    seen = {chat.NAMESPACE + "/" + chat.GATEWAY: time.time()}
    ctrl.observation = lambda *_: Observation(power="unknown", identity_ok=True)
    p.reconcile(ctrl, o, seen)
    assert p.owner(o) == "secondary"
    ctrl.observation = lambda *_: Observation(power="off", identity_ok=True)
    o["pods"].append(
        {
            "metadata": {"namespace": chat.NAMESPACE, "labels": {"app": "open-webui"}},
            "spec": {"nodeName": INVENTORY["secondary"]["node"]},
        }
    )
    with pytest.raises(RetryObservation):
        p.reconcile(ctrl, o, seen)
    assert p.owner(o) == "secondary"
    o["pods"].pop()
    p.reconcile(ctrl, o, seen)
    assert p.owner(o) is None
    p.reconcile(ctrl, o, seen)
    assert p.owner(o) == "primary"


def test_no_demand_no_wake_and_no_placement_on_ineligible_worker(tmp_path):
    o = inventory()
    c = controller(tmp_path)
    p.reconcile(c, o, {chat.NAMESPACE + "/" + chat.GATEWAY: time.time()})
    assert p.owner(o) is None
    c.states["secondary"].paused = True
    p.reconcile(c, o, {})
    assert p.owner(o) == "primary"


def test_secondary_quiesces_only_assigned_chat():
    o = inventory()
    o["nodes"][1]["metadata"]["labels"][p.OWNER] = "true"
    parent = {"kind": "ReplicaSet", "name": "web", "uid": "rs", "controller": True}
    o["replicasets"] = [
        {
            "metadata": {
                "namespace": chat.NAMESPACE,
                "name": "web",
                "uid": "rs",
                "ownerReferences": [
                    {"controller": True, "kind": "Deployment", "name": "open-webui"}
                ],
            }
        }
    ]
    o["pods"].append(
        {
            "metadata": {
                "namespace": chat.NAMESPACE,
                "name": "web",
                "ownerReferences": [parent],
            },
            "spec": {"nodeName": INVENTORY["secondary"]["node"]},
        }
    )
    assert classify("secondary", o) == (False, [])
    del o["nodes"][1]["metadata"]["labels"][p.OWNER]
    assert classify("secondary", o)[1]


def test_short_request_resets_idle_and_no_owner_change(tmp_path):
    o = inventory()
    ctrl = controller(tmp_path)
    o["nodes"][0]["metadata"]["labels"][p.OWNER] = "true"
    for host in INVENTORY:
        online(o, host)
        ctrl.states[host].phase = "idle"
    for d in o["deployments"]:
        d["spec"]["replicas"] = 1
        d["status"] = {"readyReplicas": 1}
    p.reconcile(ctrl, o, {})
    assert ctrl.states["primary"].wake_requested
    assert p.owner(o) == "primary"


def test_request_during_unknown_power_waits_for_positive_isolation(tmp_path):
    o = inventory()
    ctrl = controller(tmp_path)
    o["nodes"][0]["metadata"]["labels"][p.OWNER] = "true"
    online(o, "secondary")
    ctrl.states["secondary"].phase = "idle"
    ctrl.observation = lambda *_: Observation(power="unknown", identity_ok=True)
    p.reconcile(ctrl, o, {})
    assert p.owner(o) == "primary"
    assert not any(state.wake_requested for state in ctrl.states.values())
    ctrl.observation = lambda *_: Observation(power="off", identity_ok=True)
    p.reconcile(ctrl, o, {})
    assert p.owner(o) is None
    p.reconcile(ctrl, o, {})
    assert p.owner(o) == "secondary"


def test_capture_moves_only_the_chat_pair(tmp_path):
    from homelab_capacity.platform import Platform

    o = inventory()
    o["nodes"][1]["metadata"]["labels"][p.OWNER] = "true"
    o.update(
        pv=[],
        pvc=[],
        statefulsets=[],
        cronjobs=[],
        clusters=[{"metadata": {"namespace": "homelab-data", "name": "apps-db"}}],
    )
    o["deployments"].append(
        {"metadata": {"namespace": chat.NAMESPACE, "name": "gemini-studio"}}
    )
    manager = Platform(None, SimpleNamespace(storage=lambda h: h), Journal(tmp_path))

    def captured(host):
        return {
            e["object"]["metadata"]["name"] for e in manager.capture(host, o)["objects"]
        }

    assert captured("primary") == {"gemini-studio"}
    assert captured("secondary") == set(p.NAMES)


@pytest.mark.parametrize("host", ["primary", "secondary"])
@pytest.mark.parametrize("times_out", [True, False])
def test_grouped_start_is_fenced_and_retires_failed_pod(tmp_path, host, times_out):
    objects = inventory()
    control = controller(tmp_path)
    web, legacy = objects["deployments"]
    labels = {p.QUEUE: p.INTERACTIVE}
    web["metadata"]["labels"] = labels
    template = web["spec"]["template"]
    template["metadata"] = {"labels": labels}
    template["spec"]["containers"] = [{"name": name} for name in p.NAMES]
    workers, _ = p.registered(objects)
    workers[host]["metadata"]["labels"][p.OWNER] = "true"
    for other in set(workers) - {host}:
        control.states[other].paused = True
    seen = {chat.NAMESPACE + "/" + chat.GATEWAY: time.time() - 1}
    annotations = objects["leases"][0]["metadata"]["annotations"]

    p.reconcile(control, objects, seen)
    token = annotations[chat.DRAIN]
    assert token.startswith(chat.STARTUP_PREFIX)
    p.reconcile(control, objects, seen)
    assert web["spec"]["replicas"] == 0
    annotations[chat.STARTUP_ACK] = token
    p.reconcile(control, objects, seen)
    assert web["spec"]["replicas"] == 1
    assert legacy["spec"]["replicas"] == 0
    assert template["spec"]["nodeSelector"][p.HOSTNAME] == INVENTORY[host]["node"]
    assert not any(state.wake_requested for state in control.states.values())
    assert p.startup_fenced(control)

    pod = {
        "metadata": {
            "namespace": chat.NAMESPACE,
            "uid": "web-pod",
            "labels": {"app": "open-webui"},
        },
        "spec": {"nodeName": INVENTORY[host]["node"]},
    }
    objects["pods"].append(pod)
    online(objects, host)
    control.states[host].phase = "ready"

    if times_out:
        record = control.journal.read(p.INTENT)
        record["startup_deadline"] = time.time() - 1
        control.journal.write(p.INTENT, record)
        p.reconcile(control, objects, seen)
        assert web["spec"]["replicas"] == 0
        p.reconcile(control, objects, seen)
        assert p.startup_fenced(control)
        objects["pods"].pop()
        objects["workloads"] = [
            {
                "metadata": {"ownerReferences": [{"kind": "Pod", "uid": "web-pod"}]},
                "status": {"admission": {"clusterQueue": "homelab-compute"}},
            }
        ]
        p.reconcile(control, objects, seen)
        assert p.startup_fenced(control)
        objects["workloads"].clear()
        p.reconcile(control, objects, seen)
        assert web["spec"]["replicas"] == 0
    else:
        web["status"] = {"readyReplicas": 1}
        p.reconcile(control, objects, seen)
        assert p.startup_fenced(control)
        pod["status"] = {"conditions": [{"type": "Ready", "status": "True"}]}
        p.reconcile(control, objects, seen)
        assert p.startup_fenced(control)
        flavors = {"primary": "homelab-worker", "secondary": "homelab-secondary"}
        other = next(h for h in flavors if h != host)
        assignment = {"flavors": {"cpu": flavors[other]}}
        objects["workloads"] = [
            {
                "metadata": {"ownerReferences": [{"kind": "Pod", "uid": "web-pod"}]},
                "status": {
                    "admission": {
                        "clusterQueue": "homelab-compute",
                        "podSetAssignments": [assignment],
                    },
                    "conditions": [{"type": "Admitted", "status": "True"}],
                },
            }
        ]
        p.reconcile(control, objects, seen)
        assert p.startup_fenced(control)
        assignment["flavors"]["cpu"] = flavors[host]
        p.reconcile(control, objects, seen)
        assert web["spec"]["replicas"] == 1
    assert not p.startup_fenced(control)
    assert legacy["spec"]["replicas"] == 0


def test_grouped_mode_rejects_running_legacy_proxy():
    objects = inventory()
    web, legacy = objects["deployments"]
    web["metadata"]["labels"] = {p.QUEUE: p.INTERACTIVE}
    legacy["spec"]["replicas"] = 1
    with pytest.raises(RetryObservation, match="Incomplete grouped Chat rollout"):
        p.deployments(objects)


def test_parked_release_suppresses_wake_and_acknowledges_zero_replicas(tmp_path):
    o = inventory()
    ctrl = controller(tmp_path)
    ctrl.journal.write(p.INTENT, {"startup_token": "earlier"})
    annotations = o["leases"][0]["metadata"]["annotations"]
    annotations[chat.DRAIN] = chat.PARKED_PREFIX + "reviewed"
    web = o["deployments"][0]
    web["spec"]["replicas"] = 1
    p.reconcile(ctrl, o, {})
    assert chat.PARKED_ACK not in annotations
    web["spec"]["replicas"] = 0
    p.reconcile(ctrl, o, {})
    assert annotations[chat.PARKED_ACK] == annotations[chat.DRAIN]
    assert not any(state.wake_requested for state in ctrl.states.values())
    assert not ctrl.journal.read(p.INTENT)
