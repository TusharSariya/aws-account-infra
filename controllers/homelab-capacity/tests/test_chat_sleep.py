"""Exercise the chart's ASGI adapter, Lease handshake and retained-host policy."""

import asyncio
import json
import runpy
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from homelab_capacity import chat, gateway
from homelab_capacity.lifecycle import Observation, State, complete, decide
from homelab_capacity.platform import ORDER
from homelab_capacity.policy import classify


def test_asgi_run_registry_and_file_processing(monkeypatch):
    async def exercise():
        runs = {}
        upload = asyncio.Event()
        release = asyncio.Event()

        async def upstream(scope, receive, send):
            if scope["path"] == "/api/chat/completions":
                runs["secret-id"] = asyncio.create_task(release.wait())
            if scope["path"] == "/api/v1/files/":
                upload.set()
                await release.wait()

        monkeypatch.setitem(
            sys.modules, "open_webui.main", SimpleNamespace(app=upstream)
        )
        monkeypatch.setitem(sys.modules, "open_webui.runs", SimpleNamespace(runs=runs))
        adapter = runpy.run_path(
            str(
                Path(__file__).resolve().parents[3]
                / "charts/homelab-llm-chat/chat_activity.py"
            )
        )

        async def request(path, method="POST", raw=None):
            messages = []

            async def send(message):
                messages.append(message)

            await adapter["app"](
                {
                    "type": "http",
                    "method": method,
                    "path": path,
                    "raw_path": raw or path.encode(),
                },
                None,
                send,
            )
            return messages

        async def sample():
            messages = await request("/_power/chat-activity", "GET")
            assert messages[0]["status"] == 200
            assert b"secret-id" not in messages[1]["body"]
            return json.loads(messages[1]["body"])

        await request("/api/v1/auths/sessions/refresh/browser")
        await request("/api/v1/auths/update/timezone")
        await request("/api/v1/auths/update/timezone/")
        await request("/ws/socket.io/")
        assert await sample() == {"runs": 0, "pending": 0, "completed": 0}
        assert (
            await request("/_power/chat-activity", "GET", b"/%5fpower/chat-activity")
        )[0]["status"] == 404
        await request("/api/chat/completions")
        file_task = asyncio.create_task(request("/api/v1/files/"))
        await upload.wait()
        status = await sample()
        assert (status["runs"], status["pending"]) == (1, 1)
        release.set()
        await asyncio.gather(file_task, *runs.values())
        runs.clear()
        final = await sample()
        assert final["runs"] == final["pending"] == 0
        assert final["completed"] > status["completed"]

    asyncio.run(exercise())


def objects():
    items = {
        k: []
        for k in (
            "jobs",
            "pods",
            "workloads",
            "backups",
            "applications",
            "deployments",
            "replicasets",
        )
    }
    for name in ("open-webui", "litellm"):
        meta = {"namespace": "homelab-services", "name": name, "uid": name}
        items["deployments"].append({"metadata": meta, "spec": {"replicas": 1}})
        parent = {"kind": "Deployment", "uid": name, "name": name, "controller": True}
        items["replicasets"].append({"metadata": dict(meta, ownerReferences=[parent])})
        items["pods"].append(
            {
                "metadata": dict(
                    meta, ownerReferences=[dict(parent, kind="ReplicaSet")]
                ),
                "spec": {"nodeName": "talos-worker-01"},
            }
        )
    return items


def test_only_registered_chat_deployments_can_sleep():
    data = objects()
    assert classify("primary", data) == (False, [])
    assert (
        ORDER.index("open-webui")
        < ORDER.index("litellm")
        < ORDER.index("local-path-provisioner")
    )
    data["pods"][0]["metadata"]["ownerReferences"][0]["uid"] = "unknown"
    assert classify("primary", data)[1]


def test_chat_drain_requires_new_ack_and_no_background_tasks(monkeypatch):
    data = objects()
    a = {"homelab.tfdraw.dev/active": "0", "homelab.tfdraw.dev/last-activity": "1"}
    lease = {"metadata": {"annotations": a}}

    def patch(resource, item, ops, **_):
        assert resource == chat.LEASE and item is lease
        a[chat.DRAIN] = ops[0]["value"]

    kube = SimpleNamespace(get=lambda *_: lease, guarded=patch)
    assert not chat.drained(kube, data, 1)
    activity = gateway.Activity.__new__(gateway.Activity)
    activity._cond = threading.Condition()
    activity.active = 0
    activity.last_activity = 1
    activity.chat_backend = ("localhost", 1)
    sample = {"runs": 0, "pending": 0, "completed": 15}
    monkeypatch.setattr(gateway, "chat_sample", lambda _: dict(sample))

    def publish():
        activity.sample_chat()
        a[chat.STATUS] = activity.chat_status

    publish()
    assert not chat.drained(kube, data, 1)
    activity.chat_drain = a[chat.DRAIN]
    sample["runs"] = 2
    publish()
    assert not chat.drained(kube, data, 1)
    assert chat.observe(data, a, 0)["runs"] == 2
    sample.update(runs=0, completed=25)
    publish()
    assert activity.last_activity == 25
    assert chat.drained(kube, data, 1)
    a["homelab.tfdraw.dev/last-activity"] = "2"
    assert not chat.drained(kube, data, 1)
    a[chat.STATUS] = json.dumps(
        dict(sample, at=time.time() - 60, drained=a[chat.DRAIN])
    )
    assert not chat.drained(kube, data, 1)
    with pytest.raises(ValueError):
        chat.observe(data, a, 0)
    data["deployments"][0]["spec"]["replicas"] = 0
    assert chat.observe(data, a, 0)["runs"] is None


def test_thirty_minutes_after_last_reply_including_concurrent_runs():
    state = State()

    def step(now, busy):
        return decide(
            state,
            Observation(
                power="on", identity_ok=True, ready=True, complete=True, demand=busy
            ),
            now,
            mode="automatic",
            idle_seconds=1800,
        )

    for t in range(0, 2100, 15):
        assert step(t, True) is None
    for t in range(2100, 3840, 15):
        assert step(t, False) is None
    assert step(3840, True) is None
    for t in range(3855, 5655, 15):
        assert step(t, False) is None
    assert step(5655, False) == "quiesce"


def test_coordinator_accepts_only_fresh_chat_observations(tmp_path):
    from datetime import UTC, datetime

    from homelab_capacity.config import INVENTORY
    from homelab_capacity.coordinator import Coordinator
    from homelab_capacity.journal import Journal

    data = objects()
    primary = INVENTORY["primary"]
    ready = {"conditions": [{"type": "Ready", "status": "True"}]}
    data["nodes"] = [
        {
            "metadata": {"name": primary["node"], "uid": primary["node_uid"]},
            "spec": {},
            "status": dict(ready, nodeInfo={"systemUUID": primary["system_uuid"]}),
        }
    ]
    for name in ("kube-proxy", "cilium"):
        data["pods"].append(
            {
                "metadata": {
                    "namespace": "kube-system",
                    "name": name,
                    "ownerReferences": [
                        {"kind": "DaemonSet", "name": name, "controller": True}
                    ],
                },
                "spec": {"nodeName": primary["node"]},
                "status": ready,
            }
        )
    data["pods"].append(
        {
            "metadata": {
                "namespace": chat.NAMESPACE,
                "name": "gateway",
                "uid": "gw",
                "labels": {"app": chat.GATEWAY},
            },
            "spec": {"nodeName": "talos-cp-01"},
            "status": ready,
        }
    )
    a = {"homelab.tfdraw.dev/active": "0", "homelab.tfdraw.dev/last-activity": "1"}
    data["leases"] = [
        {
            "metadata": {
                "namespace": chat.NAMESPACE,
                "name": chat.GATEWAY,
                "annotations": a,
            },
            "spec": {
                "holderIdentity": "gw",
                "renewTime": datetime.now(UTC).isoformat(),
            },
        }
    ]
    cfg = {
        "gateways": [
            {
                "host": "primary",
                "activityPolicy": "open-webui",
                "namespace": chat.NAMESPACE,
                "name": chat.GATEWAY,
            }
        ]
    }
    management = SimpleNamespace(
        power=lambda _: SimpleNamespace(get_power=lambda: SimpleNamespace(power="on")),
        pve=lambda _: {
            "status": "running",
            "other_running": [],
            "users": [],
            "active_tasks": [],
        },
        storage=lambda _: {},
    )
    controller = Coordinator(
        cfg, kube=SimpleNamespace(), management=management, journal=Journal(tmp_path)
    )
    assert controller.observation("primary", data).blockers == [
        "Gateway activity unavailable: llm-chat-gateway"
    ]
    for runs, pending in [(2, 0), (0, 1), (0, 0)]:
        a[chat.STATUS] = json.dumps(
            dict(at=time.time(), runs=runs, pending=pending, drained="")
        )
        obs = controller.observation("primary", data)
        assert obs.ready and not obs.blockers
        assert obs.chat["runs"] == runs and obs.demand == bool(runs or pending)
    data["leases"][0]["spec"]["holderIdentity"] = "replaced"
    assert controller.observation("primary", data).blockers


def test_studio_batch_extends_idle_without_resetting_foreground_clock():
    state = State()
    obs = Observation(
        power="on",
        ready=True,
        identity_ok=True,
        complete=True,
        applications={"studio": {"background": 2}},
    )
    for t in range(0, 1905, 15):
        assert decide(state, obs, t, mode="automatic", idle_seconds=1800) is None
    assert state.idle_since == 0
    obs.applications["studio"]["background"] = 0
    assert decide(state, obs, 1905, mode="automatic", idle_seconds=1800) == "quiesce"
    complete(state, "quiesce")
    obs.demand = True
    assert decide(state, obs, 1920, mode="automatic") == "cancel"


def test_studio_drain_token_is_specific_to_its_own_gateway():
    data = objects()
    data["deployments"].append(
        {
            "metadata": {"namespace": chat.NAMESPACE, "name": "gemini-studio"},
            "spec": {"replicas": 1},
        }
    )
    annotations = {
        "homelab.tfdraw.dev/last-activity": "3",
        "homelab.tfdraw.dev/active": "0",
        chat.DRAIN: "studio",
    }

    def get(resource, name, namespace):
        assert (resource, name, namespace) == (
            chat.LEASE,
            "gemini-gateway",
            chat.NAMESPACE,
        )
        return {"metadata": {"annotations": annotations}}

    kube = SimpleNamespace(get=get)
    for token, busy, expected in [
        ("chat", 0, False),
        ("studio", 1, False),
        ("studio", 0, True),
    ]:
        annotations[chat.STATUS] = json.dumps(
            dict(at=time.time(), pending=0, runs=0, background=busy, drained=token)
        )
        assert chat.drained(kube, data, 3, "gemini-gateway") is expected
    assert (
        ORDER.index("gemini-sync")
        < ORDER.index("gemini-studio")
        < ORDER.index("local-path-provisioner")
    )
    assert ORDER.index("gemini-compression") < ORDER.index("gemini-studio")


def test_studio_backup_is_visible_while_waiting_for_drain_ack(monkeypatch):
    """A pending catalog backup must neither cancel the drain nor authorize it."""
    data = objects()
    data["deployments"].append(
        {
            "metadata": {"namespace": chat.NAMESPACE, "name": "gemini-studio"},
            "spec": {"replicas": 1},
        }
    )
    annotations = {
        "homelab.tfdraw.dev/last-activity": "3",
        "homelab.tfdraw.dev/active": "0",
        chat.DRAIN: "studio",
    }
    kube = SimpleNamespace(get=lambda *_: {"metadata": {"annotations": annotations}})
    sample = dict(runs=0, pending=0, completed=3, background=1, drained="")
    response = SimpleNamespace(status=200, read=lambda _: json.dumps(sample).encode())
    conn = SimpleNamespace(
        request=lambda *a, **kw: None, getresponse=lambda: response, close=lambda: None
    )
    monkeypatch.setattr(gateway.http.client, "HTTPConnection", lambda *a, **kw: conn)
    activity = gateway.Activity.__new__(gateway.Activity)
    activity._cond = threading.Condition()
    activity.studio = True
    activity.chat_backend = ("localhost", 3001)
    activity.active = 0
    activity.last_activity = 3
    activity.chat_drain = "studio"

    def publish():
        activity.sample_chat()
        annotations[chat.STATUS] = activity.chat_status
        return chat.drained(kube, data, 3, "gemini-gateway")

    assert not publish()
    assert activity.chat_status, "gateway lost a valid pending backup"
    assert chat.observe(data, annotations, 0, "gemini-gateway")["background"] == 1
    assert json.loads(activity.chat_status)["drained"] == ""
    for fields in (
        dict(drained="wrong"),
        dict(background=0, drained=""),
        dict(background=-1, drained="studio"),
    ):
        sample.update(fields)
        assert not publish() and not activity.chat_status
    sample.update(background=0, drained="studio")
    assert publish()
