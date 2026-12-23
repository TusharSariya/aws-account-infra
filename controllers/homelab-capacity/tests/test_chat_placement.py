"""Placement cutover must fail closed without affecting legacy Chat or Gemini."""

import time
from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from homelab_capacity import chat, kueue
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
    def patch(resource, obj, changes, **_):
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


def grouped_fixture(control, objects, *, awake=()):
    web = objects["deployments"][0]
    labels = {p.QUEUE: p.INTERACTIVE}
    web["metadata"]["labels"] = labels
    template = web["spec"]["template"]
    template["metadata"] = {"labels": labels}
    template["spec"]["containers"] = [
        {
            "name": name,
            "resources": {
                "requests": {
                    "cpu": "500m",
                    "memory": "512Mi",
                    "ephemeral-storage": "1Gi",
                },
            },
        }
        for name in p.NAMES
    ]
    observations = {}
    for host in INVENTORY:
        if host in awake:
            online(objects, host)
            control.states[host].phase = "ready"
        observations[host] = Observation(
            power="on" if host in awake else "off",
            identity_ok=True,
            complete=True,
            ready=host in awake,
        )
        control.journal.write(
            host + "-capacity.json",
            {
                "observed_at": time.time(),
                "quotas": {
                    "cpu": "2",
                    "memory": "4Gi",
                    "ephemeral-storage": "8Gi",
                    "pods": "4",
                },
            },
        )
    return observations


@pytest.mark.parametrize("tolerates_reserved", [False, True])
def test_grouped_chat_chooses_by_available_flavor_before_pinning(
    tmp_path, monkeypatch, tolerates_reserved
):
    monkeypatch.setattr(kueue, "WAKE_ORDER", ("secondary", "primary"))
    objects = inventory()
    control = controller(tmp_path)
    observations = grouped_fixture(control, objects, awake=INVENTORY)
    reserved = {"cpu": "1", "memory": "1Gi", "ephemeral-storage": "2Gi", "pods": "1"}
    control.config["capacity"] = {
        "pool": {
            "interactiveHeadroom": {
                "flavorsEnabled": True,
                "byWorker": dict.fromkeys(INVENTORY, reserved),
            },
        }
    }
    objects["workloads"] = [
        {
            "metadata": {"namespace": "arc-runners"},
            "status": {
                "admission": {
                    "clusterQueue": "homelab-compute",
                    "podSetAssignments": [
                        {
                            "flavors": dict.fromkeys(reserved, "homelab-secondary"),
                            "resourceUsage": {
                                "cpu": "500m",
                                "memory": "1Gi",
                                "ephemeral-storage": "6Gi",
                                "pods": "1",
                            },
                        }
                    ],
                }
            },
        }
    ]
    template = objects["deployments"][0]["spec"]["template"]["spec"]
    if tolerates_reserved:
        template["tolerations"] = [
            {
                "key": kueue.PROTECTED_TAINT,
                "operator": "Equal",
                "value": "true",
                "effect": "NoSchedule",
            }
        ]
    expected = "secondary" if tolerates_reserved else "primary"
    p.reconcile(control, objects, {}, observations)
    assert p.owner(objects) == expected
    assert control.journal.read(p.INTENT)["target"] == expected
    assert not any(state.wake_requested for state in control.states.values())


@pytest.mark.parametrize("fault", ["scratch", "stale", "paused", "cordon", "hold"])
def test_grouped_chat_preserves_intent_without_pin_or_wake_until_fit(tmp_path, fault):
    objects = inventory()
    control = controller(tmp_path)
    observations = grouped_fixture(control, objects, awake=INVENTORY)
    workers, _ = p.registered(objects)
    for host in INVENTORY:
        sample = control.journal.read(host + "-capacity.json")
        if fault == "scratch":
            sample["quotas"]["ephemeral-storage"] = "1Gi"
        elif fault == "stale":
            sample["observed_at"] = 0
        elif fault == "paused":
            control.states[host].paused = True
        elif fault == "cordon":
            workers[host]["spec"]["unschedulable"] = True
        else:
            observations[host].maintenance = True
        control.journal.write(host + "-capacity.json", sample)

    with pytest.raises(
        RetryObservation, match="No eligible Chat worker with verified capacity"
    ):
        p.reconcile(control, objects, {}, observations)
    assert "target" not in control.journal.read(p.INTENT)
    assert p.owner(objects) is None
    assert all(state.wake_requested is False for state in control.states.values())

    # A later observation can satisfy the retained intent after the user request ends.
    workers["primary"]["spec"].pop("unschedulable", None)
    control.states["primary"].paused = False
    observations["primary"].maintenance = False
    control.journal.write(
        "primary-capacity.json",
        {
            "observed_at": time.time(),
            "quotas": {
                "cpu": "2",
                "memory": "4Gi",
                "ephemeral-storage": "8Gi",
                "pods": "4",
            },
        },
    )
    control.journal = Journal(tmp_path)
    seen = {chat.NAMESPACE + "/" + chat.GATEWAY: time.time()}
    p.reconcile(control, objects, seen, observations)
    assert p.owner(objects) == "primary"
    assert not control.states["primary"].wake_requested


def test_grouped_capacity_wait_expires_and_clears_only_its_fence(tmp_path):
    objects = inventory()
    control = controller(tmp_path)
    observations = grouped_fixture(control, objects, awake=("secondary",))
    control.states["primary"].paused = True
    key = chat.NAMESPACE + "/" + chat.GATEWAY
    annotations = objects["leases"][0]["metadata"]["annotations"]
    seen = {}

    p.reconcile(control, objects, seen, observations)
    p.reconcile(control, objects, seen, observations)
    token = annotations[chat.DRAIN]
    assert token.startswith(chat.STARTUP_PREFIX)
    sample = control.journal.read("secondary-capacity.json")
    sample["quotas"]["ephemeral-storage"] = "1Gi"
    control.journal.write("secondary-capacity.json", sample)

    record = control.journal.read(p.INTENT)
    record["capacity_deadline"] = time.time() - 1
    control.journal.write(p.INTENT, record)
    p.reconcile(control, objects, seen, observations)
    assert annotations[chat.DRAIN] == ""
    assert not control.journal.read(p.INTENT)
    assert p.owner(objects) == "secondary"
    assert seen[key] == float(annotations[p.ACTIVITY])

    control.journal = Journal(tmp_path)
    sample["quotas"]["ephemeral-storage"] = "8Gi"
    control.journal.write("secondary-capacity.json", sample)
    seen = control.journal.read(p.ACTIVITY_JOURNAL)
    p.reconcile(control, objects, seen, observations)
    assert not control.journal.read(p.INTENT)
    assert objects["deployments"][0]["spec"]["replicas"] == 0
    assert not any(state.wake_requested for state in control.states.values())


def test_grouped_chat_keeps_owner_until_isolated_when_only_peer_fits(tmp_path):
    objects = inventory()
    control = controller(tmp_path)
    observations = grouped_fixture(control, objects, awake=INVENTORY)
    workers, _ = p.registered(objects)
    old = workers["secondary"]
    old["metadata"]["labels"][p.OWNER] = "true"
    sample = control.journal.read("secondary-capacity.json")
    sample["quotas"]["ephemeral-storage"] = "1Gi"
    control.journal.write("secondary-capacity.json", sample)

    with pytest.raises(
        RetryObservation, match="No eligible Chat worker with verified capacity"
    ):
        p.reconcile(control, objects, {}, observations)
    assert p.owner(objects) == "secondary"
    assert not any(state.wake_requested for state in control.states.values())

    old["status"]["conditions"] = []
    control.states["secondary"].phase = "off"
    observations["secondary"].ready = False
    observations["secondary"].power = "unknown"
    p.reconcile(control, objects, {}, observations)
    assert p.owner(objects) == "secondary"

    observations["secondary"].power = "off"
    p.reconcile(control, objects, {}, observations)
    assert p.owner(objects) is None
    p.reconcile(control, objects, {}, observations)
    assert p.owner(objects) == "primary"
    assert not any(state.wake_requested for state in control.states.values())


@pytest.mark.parametrize("host", ["primary", "secondary"])
@pytest.mark.parametrize("times_out", [True, False])
def test_grouped_start_is_fenced_and_retires_failed_pod(tmp_path, host, times_out):
    objects = inventory()
    control = controller(tmp_path)
    observations = grouped_fixture(control, objects)
    web, legacy = objects["deployments"]
    template = web["spec"]["template"]
    workers, _ = p.registered(objects)
    workers[host]["metadata"]["labels"][p.OWNER] = "true"
    for other in set(workers) - {host}:
        control.states[other].paused = True
    seen = {chat.NAMESPACE + "/" + chat.GATEWAY: time.time() - 1}
    annotations = objects["leases"][0]["metadata"]["annotations"]

    p.reconcile(control, objects, seen, observations)
    token = annotations[chat.DRAIN]
    assert token.startswith(chat.STARTUP_PREFIX)
    p.reconcile(control, objects, seen, observations)
    assert web["spec"]["replicas"] == 0
    annotations[chat.STARTUP_ACK] = token
    p.reconcile(control, objects, seen, observations)
    assert web["spec"]["replicas"] == 1
    assert legacy["spec"]["replicas"] == 0
    assert template["spec"]["nodeSelector"][p.HOSTNAME] == INVENTORY[host]["node"]
    assert not any(state.wake_requested for state in control.states.values())
    assert p.startup_fenced(control)
    pending = {
        "metadata": {"namespace": chat.NAMESPACE, "uid": "group"},
        "spec": {
            "queueName": p.INTERACTIVE,
            "priority": 1000,
            "priorityClassRef": {
                "name": p.INTERACTIVE,
                "kind": "WorkloadPriorityClass",
                "group": "kueue.x-k8s.io",
            },
            "podSets": [{"count": 1, "template": template}],
        },
    }
    sample = control.journal.read(host + "-capacity.json")["quotas"]
    assert kueue.unreserved_demand(
        objects | {"workloads": [pending]}, {host: sample}
    ) == {host}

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
        p.reconcile(control, objects, seen, observations)
        assert web["spec"]["replicas"] == 0
        p.reconcile(control, objects, seen, observations)
        assert p.startup_fenced(control)
        objects["pods"].pop()
        objects["workloads"] = [
            {
                "metadata": {"ownerReferences": [{"kind": "Pod", "uid": "web-pod"}]},
                "status": {"admission": {"clusterQueue": "homelab-compute"}},
            }
        ]
        p.reconcile(control, objects, seen, observations)
        assert p.startup_fenced(control)
        objects["workloads"].clear()
        p.reconcile(control, objects, seen, observations)
        assert web["spec"]["replicas"] == 0
    else:
        web["status"] = {"readyReplicas": 1}
        p.reconcile(control, objects, seen, observations)
        assert p.startup_fenced(control)
        pod["status"] = {"conditions": [{"type": "Ready", "status": "True"}]}
        p.reconcile(control, objects, seen, observations)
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
        p.reconcile(control, objects, seen, observations)
        assert p.startup_fenced(control)
        assignment["flavors"]["cpu"] = flavors[host]
        p.reconcile(control, objects, seen, observations)
        assert web["spec"]["replicas"] == 1
    assert not p.startup_fenced(control)
    assert legacy["spec"]["replicas"] == 0


def cold_grouped_start(control, objects, monkeypatch):
    """Submit the grouped Pod for a sleeping worker and return a movable clock."""
    clock = [time.time()]
    observations = grouped_fixture(control, objects)
    workers, _ = p.registered(objects)
    workers["secondary"]["metadata"]["labels"][p.OWNER] = "true"
    control.states["primary"].paused = True
    seen = {chat.NAMESPACE + "/" + chat.GATEWAY: clock[0] - 1}
    annotations = objects["leases"][0]["metadata"]["annotations"]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    def step(seconds=0):
        clock[0] += seconds
        # The gateway keeps renewing its Lease while the worker boots.
        objects["leases"][0]["spec"]["renewTime"] = datetime.fromtimestamp(
            clock[0] - 1, UTC
        ).isoformat()
        p.reconcile(control, objects, seen, observations)

    step()
    step()
    annotations[chat.STARTUP_ACK] = annotations[chat.DRAIN]
    step()
    assert objects["deployments"][0]["spec"]["replicas"] == 1
    control.states["secondary"].phase = "waking"
    return step


def test_grouped_startup_limit_begins_after_a_slow_cold_boot(tmp_path, monkeypatch):
    objects = inventory()
    control = controller(tmp_path)
    step = cold_grouped_start(control, objects, monkeypatch)
    web = objects["deployments"][0]

    step(490)
    assert web["spec"]["replicas"] == 1 and p.startup_fenced(control)

    online(objects, "secondary")
    # Kubelet readiness alone does not end the boot while platform restore runs.
    control.states["secondary"].phase = "restoring"
    step(60)
    step(p.STARTUP_SECONDS)
    assert web["spec"]["replicas"] == 1

    control.states["secondary"].phase = "ready"
    step()
    step(p.STARTUP_SECONDS - 1)
    assert web["spec"]["replicas"] == 1
    step(2)
    assert web["spec"]["replicas"] == 0


def test_grouped_startup_gives_up_when_the_worker_never_boots(tmp_path, monkeypatch):
    objects = inventory()
    control = controller(tmp_path)
    step = cold_grouped_start(control, objects, monkeypatch)
    web = objects["deployments"][0]
    step(p.BOOT_SECONDS + p.STARTUP_SECONDS - 1)
    assert web["spec"]["replicas"] == 1
    step(2)
    assert web["spec"]["replicas"] == 0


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
