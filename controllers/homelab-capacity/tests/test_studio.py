import json
import time
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from homelab_capacity import chat, placement, studio
from homelab_capacity.config import INVENTORY
from homelab_capacity.errors import RetryObservation
from homelab_capacity.gateway import Server
from homelab_capacity.journal import Journal
from homelab_capacity.lifecycle import Observation, State
from test_chat_placement import inventory


def fixture(tmp_path, *, awake=(), paused=()):
    objects = inventory()
    lease = objects["leases"][0]
    lease["metadata"]["name"] = studio.GATEWAY
    objects["pods"][0]["metadata"]["labels"]["app"] = studio.GATEWAY
    for name in studio.NAMES:
        objects["deployments"].append(
            {
                "metadata": {
                    "name": name,
                    "namespace": chat.NAMESPACE,
                    "uid": name,
                    "generation": 1,
                },
                "spec": {
                    "replicas": 0,
                    "strategy": {"type": "Recreate"},
                    "template": {
                        "metadata": {"annotations": {}},
                        "spec": {
                            "nodeSelector": studio.SELECTOR.copy(),
                            "containers": [
                                {
                                    "env": [
                                        {
                                            "name": "STUDIO_REQUIRE_OWNER_FENCE",
                                            "value": "1",
                                        }
                                    ],
                                    "resources": {
                                        "requests": {"cpu": "2", "memory": "4Gi"}
                                    },
                                }
                            ],
                        },
                    },
                },
                "status": {"observedGeneration": 1},
            }
        )

    def patch(resource, item, operations, **_):
        assert resource in {"deployments", "nodes", chat.LEASE}
        for op in operations:
            path = [p.replace("~1", "/") for p in op["path"].strip("/").split("/")]
            target = item
            for key in path[:-1]:
                target = target[key]
            if op["op"] == "remove":
                del target[path[-1]]
            else:
                target[path[-1]] = op["value"]

    control = SimpleNamespace(
        config={"modes": dict.fromkeys(INVENTORY, "automatic")},
        states={
            h: State(phase="ready" if h in awake else "off", paused=h in paused)
            for h in INVENTORY
        },
        journal=Journal(tmp_path),
        interlocks={h: SimpleNamespace(guard=nullcontext) for h in INVENTORY},
        kube=SimpleNamespace(guarded=patch),
    )
    observations = {
        h: Observation(
            power="on" if h in awake else "off",
            identity_ok=True,
            ready=h in awake,
            complete=True,
        )
        for h in INVENTORY
    }
    for host in INVENTORY:
        control.journal.write(
            host + "-capacity.json",
            {
                "observed_at": time.time(),
                "quotas": {
                    "cpu": "8",
                    "memory": "16Gi",
                    "ephemeral-storage": "20Gi",
                    "pods": "10",
                },
            },
        )
    return control, objects, observations


@pytest.mark.parametrize(
    "awake,paused,target",
    [
        (("primary",), (), "primary"),
        (("secondary",), (), "secondary"),
        (tuple(INVENTORY), (), studio.WAKE_ORDER[0]),
        ((), (), studio.WAKE_ORDER[0]),
        (("primary",), ("primary",), "secondary"),
    ],
)
def test_owner_selection_and_restart_are_independent_of_chat(
    tmp_path, awake, paused, target
):
    control, objects, obs = fixture(tmp_path, awake=awake, paused=paused)
    objects["nodes"][0]["metadata"]["labels"][placement.OWNER] = "true"
    studio.reconcile(control, objects, obs)
    assert studio.owner(objects) == target
    assert placement.owner(objects) == "primary"
    record = control.journal.read(studio.JOURNAL)
    assert record["previous"] == ""
    control.journal = Journal(tmp_path)  # Reloading must preserve the staged owner.
    studio.reconcile(control, objects, obs)
    assert obs[target].demand
    assert not obs[next(h for h in INVENTORY if h != target)].demand
    if target in awake:
        web = studio.deployments(objects)[studio.WEB]
        assert (
            web["spec"]["template"]["metadata"]["annotations"][studio.TOKEN]
            == record["generation"]
        )
        assert (
            web["spec"]["template"]["spec"]["nodeSelector"]["kubernetes.io/hostname"]
            == INVENTORY[target]["node"]
        )
        assert studio.deployments(objects)[studio.GENERATION]["spec"]["replicas"] == 0
    assert control.journal.read(studio.JOURNAL)["generation"] == record["generation"]


@pytest.mark.parametrize(
    "fault", ["stale lease", "stale quota", "two owners", "no capacity", "pause"]
)
def test_never_assign_or_wake_unverified_worker(tmp_path, fault):
    control, objects, obs = fixture(tmp_path, awake=tuple(INVENTORY))
    if fault == "stale lease":
        objects["leases"][0]["spec"]["renewTime"] = "2000-01-01T00:00:00+00:00"
    elif fault == "two owners":
        for node in objects["nodes"]:
            node["metadata"]["labels"][studio.OWNER] = "true"
    else:
        for host, state in control.states.items():
            if fault == "pause":
                state.paused = True
            else:
                sample = control.journal.read(host + "-capacity.json")
                if fault == "stale quota":
                    sample["observed_at"] = 0
                else:
                    sample["quotas"]["cpu"] = "1"
                control.journal.write(host + "-capacity.json", sample)
    with pytest.raises(RetryObservation):
        studio.reconcile(control, objects, obs)
    assert not any(o.demand for o in obs.values())
    assert not control.journal.read(studio.JOURNAL, {})


def test_possible_owner_loss_requires_isolation_then_rotates_fence(tmp_path):
    control, objects, obs = fixture(tmp_path, awake=("primary",))
    studio.reconcile(control, objects, obs)
    record = control.journal.read(studio.JOURNAL)
    record["starting"] = False
    control.journal.write(studio.JOURNAL, record)
    # Publish fresh demand regardless of how long the first journal write took.
    publish_request(objects["leases"][0]["metadata"]["annotations"], record)
    obs["primary"].ready = False
    obs["secondary"].power = "on"
    obs["secondary"].ready = True
    with pytest.raises(RetryObservation, match="isolation"):
        studio.reconcile(control, objects, obs)
    obs["primary"].power = "off"
    studio.reconcile(control, objects, obs)
    assert studio.owner(objects) is None
    studio.reconcile(control, objects, obs)
    assert studio.owner(objects) == "secondary"
    next_record = control.journal.read(studio.JOURNAL)
    assert next_record["generation"] != record["generation"]
    assert next_record["previous"] == record["generation"]


def test_drain_requires_latest_generation_and_running_role_acks(tmp_path):
    control, objects, obs = fixture(tmp_path, awake=("primary",))
    studio.reconcile(control, objects, obs)
    studio.reconcile(control, objects, obs)
    lease = objects["leases"][0]
    ann = lease["metadata"]["annotations"]
    stamp = float(ann[placement.ACTIVITY])
    assert not studio.drained(control, objects, stamp)
    token = ann[chat.DRAIN]
    sample = {
        "at": time.time(),
        "drained": token,
        "runs": 0,
        "pending": 0,
        "background": 0,
        "generation": "stale",
    }
    ann[chat.STATUS] = json.dumps(sample)
    ann["homelab.tfdraw.dev/active"] = "0"
    assert not studio.drained(control, objects, stamp)
    sample["generation"] = control.journal.read(studio.JOURNAL)["generation"]
    ann[chat.STATUS] = json.dumps(sample)
    # No scheduled generation Pod is distinct from missing telemetry on a running role.
    assert studio.drained(control, objects, stamp)
    objects["pods"].append(
        {
            "metadata": {
                "namespace": chat.NAMESPACE,
                "labels": {"app": studio.GENERATION},
            },
            "spec": {"nodeName": "talos-worker-01"},
        }
    )
    assert not studio.drained(control, objects, stamp)
    sample["foregroundGeneration"] = {"pending": 0, "drained": token}
    ann[chat.STATUS] = json.dumps(sample)
    assert studio.drained(control, objects, stamp)
    ann["homelab.tfdraw.dev/active"] = "1"
    assert not studio.drained(control, objects, stamp)


@pytest.mark.parametrize(
    "method,path,action,expected",
    [
        ("POST", "/api/chat/stream", "", True),
        ("POST", "/api/images/save", "", True),
        ("POST", "/api/images/generate", "", True),
        ("GET", "/api/images/library", "1", True),
        ("GET", "/api/images/library/test.png?download", "", True),
        ("GET", "/api/images/library/stars", "1", False),
        ("GET", "/api/chats", "1", False),
        ("GET", "/health", "1", False),
        ("GET", "/activity", "1", False),
        ("POST", "/api/videos/generate", "1", False),
    ],
)
def test_only_implemented_foreground_operations_may_wake(
    method, path, action, expected
):
    assert (
        Server.portable_studio_work(method, path, [("x-studio-action", action)])
        is expected
    )


def test_sleep_cordon_requires_matching_coordinator_journal(tmp_path):
    control, objects, obs = fixture(tmp_path)
    host = studio.WAKE_ORDER[0]
    workers, _ = studio.registered(objects)
    node = workers[host]
    node["spec"]["unschedulable"] = True
    node["metadata"]["annotations"] = {
        "homelab.tfdraw.dev/power-operation": "original",
        "homelab.tfdraw.dev/power-intent": "sleep",
    }
    roles = studio.deployments(objects)
    assert host not in studio.candidates(control, objects, roles, workers, obs)
    control.journal.write(
        host + "-platform.json",
        {
            "id": "original",
            "phase": "quiesced",
            "node": node,
        },
    )
    assert studio.candidates(control, objects, roles, workers, obs)[0] == host
    node["metadata"]["annotations"]["homelab.tfdraw.dev/power-operation"] = "different"
    assert host not in studio.candidates(control, objects, roles, workers, obs)


def test_owner_request_cancels_partial_drain_before_restarting_roles(tmp_path):
    control, objects, obs = fixture(tmp_path, awake=("primary",))
    studio.reconcile(control, objects, obs)
    record = control.journal.read(studio.JOURNAL)
    record.update(starting=False)
    control.journal.write(studio.JOURNAL, record)
    publish_request(objects["leases"][0]["metadata"]["annotations"], record)
    control.states["primary"].phase = "draining"
    obs["primary"].ready = False
    studio.reconcile(control, objects, obs)
    assert obs["primary"].demand
    assert not studio.deployments(objects)[studio.WEB]["spec"]["replicas"]
    assert control.journal.read(studio.JOURNAL)["generation"] == record["generation"]


def test_web_must_fit_one_allowed_flavor_on_the_owner(tmp_path):
    from homelab_capacity.kueue import PROTECTED_TAINT

    control, objects, observations = fixture(tmp_path, awake=("primary",))
    control.states["secondary"].paused = True
    control.config["capacity"] = {
        "pool": {
            "interactiveHeadroom": {
                "flavorsEnabled": True,
                "byWorker": {
                    "primary": {
                        "cpu": "7",
                        "memory": "12Gi",
                        "ephemeral-storage": "10Gi",
                        "pods": "5",
                    }
                },
            }
        }
    }
    with pytest.raises(RetryObservation, match="No eligible Studio worker"):
        studio.reconcile(control, objects, observations)
    web = studio.deployments(objects)[studio.WEB]
    web["spec"]["template"]["spec"]["tolerations"] = [
        {
            "key": PROTECTED_TAINT,
            "operator": "Equal",
            "value": "true",
            "effect": "NoSchedule",
        }
    ]
    studio.reconcile(control, objects, observations)
    assert studio.owner(objects) == "primary"


def expire_startup(control, objects, observations):
    record = control.journal.read(studio.JOURNAL)
    record["deadline"] = time.time() - 1
    control.journal.write(studio.JOURNAL, record)
    for observation in observations.values():
        observation.demand = False
    with pytest.raises(RetryObservation, match="Studio startup timed out"):
        studio.reconcile(control, objects, observations)
    return control.journal.read(studio.JOURNAL)


def publish_request(annotations, record):
    stamp = str(max(time.time(), record["activity"] + 0.001))
    annotations.update({placement.ACTIVITY: stamp, studio.STUDIO_REQUEST: stamp})


@pytest.mark.parametrize("committed", [False, True])
def test_timed_out_handoff_replays_same_durable_cas_after_restart(tmp_path, committed):
    control, objects, obs = fixture(tmp_path, awake=("primary",))
    predecessor = "4ae7d74d-b9a0-4d49-b7bf-e31c4caa1f4e"
    control.journal.write(
        studio.JOURNAL,
        {
            "host": "secondary",
            "starting": False,
            "activity": 0,
            "generation": predecessor,
            "uids": {name: name for name in studio.NAMES},
        },
    )
    studio.reconcile(control, objects, obs)
    studio.reconcile(control, objects, obs)
    attempt = control.journal.read(studio.JOURNAL)
    assert attempt["previous"] == predecessor
    # The web scale can commit before its CAS reply.
    durable_generation = attempt["generation"] if committed else attempt["previous"]
    record = expire_startup(control, objects, obs)
    assert record["cancelled"]
    assert "deadline" not in record
    assert not any(o.demand for o in obs.values())

    # Prove the former worker isolated before changing the owner label.
    control.journal = Journal(tmp_path)
    obs["primary"].ready = False
    obs["secondary"].power = "on"
    obs["secondary"].ready = True
    ann = objects["leases"][0]["metadata"]["annotations"]
    publish_request(ann, record)
    with pytest.raises(RetryObservation, match="isolation"):
        studio.reconcile(control, objects, obs)
    assert studio.owner(objects) == "primary"
    objects["pods"].append(
        {
            "metadata": {
                "uid": "former-web",
                "namespace": chat.NAMESPACE,
                "labels": {"app": studio.WEB},
            },
            "spec": {"nodeName": INVENTORY["primary"]["node"]},
        }
    )
    obs["primary"].power = "off"
    studio.reconcile(control, objects, obs)
    with pytest.raises(RetryObservation, match="former Studio Pods"):
        studio.reconcile(control, objects, obs)
    assert studio.owner(objects) == "primary"
    objects["pods"].pop()
    for _ in range(3):
        studio.reconcile(control, objects, obs)
    web = studio.deployments(objects)[studio.WEB]
    assert studio.owner(objects) == "secondary"
    new_lease = web["spec"]["template"]["metadata"]["annotations"]
    assert new_lease[studio.TOKEN] == attempt["generation"]
    assert new_lease[studio.PREVIOUS] == attempt["previous"]
    # The app accepts an exact replay if the commit was acknowledged or if
    # the durable row still contains the attempt's expected predecessor.
    if durable_generation == new_lease[studio.TOKEN]:
        assert new_lease[studio.PREVIOUS] == attempt["previous"]
    else:
        assert durable_generation == new_lease[studio.PREVIOUS]
    assert control.journal.read(studio.JOURNAL)["deadline"] > time.time()


def test_idle_timeout_restart_does_not_reuse_request_or_clear_foreign_hold(tmp_path):
    control, objects, obs = fixture(tmp_path)
    studio.reconcile(control, objects, obs)
    record = expire_startup(control, objects, obs)
    assert record["retiring"]
    control.journal = Journal(tmp_path)
    ann = objects["leases"][0]["metadata"]["annotations"]
    # An upgraded gateway can report a previous run finishing while the
    # last request cursor stays unchanged.
    ann[studio.STUDIO_REQUEST] = str(record["request"])
    ann[placement.ACTIVITY] = str(max(time.time(), record["activity"] + 0.001))
    ann[chat.DRAIN] = "another-drain"
    for _ in range(2):
        studio.reconcile(control, objects, obs)
    retired = control.journal.read(studio.JOURNAL)
    assert not retired["retiring"]
    assert not retired["starting"]
    assert retired["activity"] == record["activity"]
    assert not any(o.demand for o in obs.values())
    assert ann[chat.DRAIN] == "another-drain"

    publish_request(ann, retired)
    studio.reconcile(control, objects, obs)
    retry = control.journal.read(studio.JOURNAL)
    assert retry["starting"]
    assert retry["generation"] == record["generation"]
    studio.reconcile(control, objects, obs)
    assert control.journal.read(studio.JOURNAL)["deadline"] == retry["deadline"]


def test_requested_worker_shutdown_cancels_a_pending_start(tmp_path):
    control, objects, obs = fixture(tmp_path)
    studio.reconcile(control, objects, obs)
    record = control.journal.read(studio.JOURNAL)
    control.states[record["host"]].shutdown_requested = True
    with pytest.raises(RetryObservation, match="cancelled by worker shutdown"):
        studio.reconcile(control, objects, obs)
    assert not any(o.demand for o in obs.values())
    control.journal = Journal(tmp_path)
    studio.reconcile(control, objects, obs)
    assert not control.journal.read(studio.JOURNAL)["starting"]
    assert studio.owner(objects) == record["host"]


def test_portable_reconcile_leaves_parked_release_and_pending_start_untouched(tmp_path):
    control, objects, obs = fixture(tmp_path, awake=("primary",))
    studio.reconcile(control, objects, obs)
    studio.reconcile(control, objects, obs)
    ann = objects["leases"][0]["metadata"]["annotations"]
    token = "parked:gemini-release:123:fixture"
    before = control.journal.read(studio.JOURNAL)
    before["deadline"] = time.time() - 1
    control.journal.write(studio.JOURNAL, before)
    ann[chat.DRAIN] = token
    ann["homelab.tfdraw.dev/active"] = "0"
    ann[chat.STATUS] = json.dumps(
        {
            "at": time.time(),
            "drained": token,
            "runs": 0,
            "pending": 0,
            "background": 0,
            "generation": before["generation"],
        }
    )

    studio.reconcile(control, objects, obs)
    assert not studio.drained(control, objects, before["activity"])
    assert ann[chat.DRAIN] == token
    assert control.journal.read(studio.JOURNAL) == before


def test_restart_reuses_timeout_hold_after_ambiguous_lease_write(tmp_path):
    control, objects, obs = fixture(tmp_path, awake=("primary",))
    studio.reconcile(control, objects, obs)
    studio.reconcile(control, objects, obs)
    expire_startup(control, objects, obs)
    guarded = control.kube.guarded

    def interrupt(resource, item, operations, **_):
        assert resource == chat.LEASE
        raise RetryObservation("Lost Lease write")

    control.kube.guarded = interrupt
    with pytest.raises(RetryObservation, match="Lost Lease write"):
        studio.reconcile(control, objects, obs)
    token = control.journal.read(studio.JOURNAL)["timeout_drain"]
    ann = objects["leases"][0]["metadata"]["annotations"]
    assert not ann.get(chat.DRAIN)
    control.journal = Journal(tmp_path)
    control.kube.guarded = guarded
    studio.reconcile(control, objects, obs)
    assert ann[chat.DRAIN] == token
    assert studio.deployments(objects)[studio.WEB]["spec"]["replicas"] == 1


@pytest.mark.parametrize("superseded", [False, True])
def test_timeout_waits_for_drain_and_quota_before_releasing_its_hold(
    tmp_path, superseded
):
    control, objects, obs = fixture(tmp_path, awake=("primary",))
    studio.reconcile(control, objects, obs)
    studio.reconcile(control, objects, obs)
    items = studio.deployments(objects)
    items[studio.WEB]["status"]["readyReplicas"] = 1
    studio.reconcile(control, objects, obs)
    studio.reconcile(control, objects, obs)
    for name in studio.NAMES:
        objects["pods"].append(
            {
                "metadata": {
                    "uid": f"{name}-pod",
                    "namespace": chat.NAMESPACE,
                    "labels": {"app": name},
                },
                "spec": {"nodeName": INVENTORY["primary"]["node"]},
            }
        )
    record = expire_startup(control, objects, obs)
    ann = objects["leases"][0]["metadata"]["annotations"]
    obs["primary"].maintenance = True
    with pytest.raises(RetryObservation, match="owner is unavailable"):
        studio.reconcile(control, objects, obs)
    assert not ann.get(chat.DRAIN)
    assert all(item["spec"]["replicas"] for item in items.values())
    obs["primary"].maintenance = False

    ann[chat.DRAIN] = "separate-drain"
    with pytest.raises(RetryObservation, match="separate drain"):
        studio.reconcile(control, objects, obs)
    assert ann[chat.DRAIN] == "separate-drain"
    assert all(item["spec"]["replicas"] for item in items.values())
    ann[chat.DRAIN] = ""
    studio.reconcile(control, objects, obs)
    token = ann[chat.DRAIN]
    assert token == control.journal.read(studio.JOURNAL)["timeout_drain"]
    control.journal = Journal(tmp_path)
    ann["homelab.tfdraw.dev/active"] = "0"
    sample = {
        "at": time.time(),
        "drained": token,
        "runs": 0,
        "pending": 0,
        "background": 0,
        "generation": record["generation"],
        "foregroundGeneration": {"pending": 1, "drained": token},
        "foregroundSync": {"pending": 0, "drained": token},
    }
    ann[chat.STATUS] = json.dumps(sample)
    with pytest.raises(RetryObservation, match="awaiting drain"):
        studio.reconcile(control, objects, obs)
    assert all(item["spec"]["replicas"] for item in items.values())
    sample["foregroundGeneration"]["pending"] = 0
    ann[chat.STATUS] = json.dumps(sample)
    for name in reversed(studio.NAMES):
        studio.reconcile(control, objects, obs)
        assert items[name]["spec"]["replicas"] == 0
        objects["pods"] = [
            pod
            for pod in objects["pods"]
            if pod["metadata"].get("uid") != f"{name}-pod"
        ]
    objects["workloads"] = [
        {
            "metadata": {
                "ownerReferences": [{"kind": "Pod", "uid": f"{studio.WEB}-pod"}],
            },
        }
    ]
    with pytest.raises(RetryObservation, match="quota is still retiring"):
        studio.reconcile(control, objects, obs)
    assert ann[chat.DRAIN] == token

    if superseded:
        ann[chat.DRAIN] = "newer-drain"
    objects["workloads"].clear()
    control.journal = Journal(tmp_path)
    studio.reconcile(control, objects, obs)
    retired = control.journal.read(studio.JOURNAL)
    assert not retired["retiring"] and retired["generation"] == record["generation"]
    assert retired.get("timeout_drain") is None
    assert ann[chat.DRAIN] == ("newer-drain" if superseded else "")
