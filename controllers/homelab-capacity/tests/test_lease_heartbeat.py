"""Fence writes must survive a gateway heartbeat, and nothing else changing."""

import copy
import json
import time
from datetime import UTC, datetime

import pytest
from test_chat_placement import controller, inventory

from homelab_capacity import chat, gateway
from homelab_capacity import placement as p
from homelab_capacity.errors import RetryObservation
from homelab_capacity.kube import InvalidPatch, Kube


class Api(Kube):
    """Real guarded() over an API whose Lease changes before every coordinator write."""

    def __init__(self, lease, interfere=None, times=1):
        self.live = copy.deepcopy(lease)
        self.live["metadata"].update(uid="lease", resourceVersion="1")
        self.interfere, self.times, self.writes = interfere, times, 0

    def snapshot(self):
        return copy.deepcopy(self.live)

    def change(self, edit):
        edit(self.live)
        meta = self.live["metadata"]
        meta["resourceVersion"] = str(int(meta["resourceVersion"]) + 1)

    def get(self, resource, name=None, namespace=None):
        assert (resource, name, namespace) == (chat.LEASE, chat.GATEWAY, chat.NAMESPACE)
        return self.snapshot()

    def patch(self, resource, obj, operations, status=False):
        if self.times:
            self.times -= 1
            self.change(self.interfere)
        assert [o["op"] for o in operations] == ["test", "test", "add"]
        meta = self.live["metadata"]
        if [o["value"] for o in operations[:2]] != [
            meta["uid"],
            meta["resourceVersion"],
        ]:
            raise InvalidPatch("Kubernetes patch: rejected (exit 1)")
        key = operations[2]["path"].rsplit("/", 1)[1].replace("~1", "/")
        self.change(
            lambda live: live["metadata"]["annotations"].update(
                {key: operations[2]["value"]}
            )
        )
        self.writes += 1


def heartbeat(lease):
    lease["spec"]["renewTime"] = datetime.now(UTC).isoformat()
    lease["metadata"]["annotations"].update(
        {
            chat.STATUS: json.dumps({"at": time.time()}),
            chat.STARTUP_ACK: "changed",
            "homelab.tfdraw.dev/active": "0",
            p.ACTIVITY: str(time.time()),
        }
    )


def test_heartbeat_fields_match_the_gateway():
    assert {gateway.STARTUP_ACK, gateway.STUDIO_REQUEST} <= chat.HEARTBEAT
    assert chat.DRAIN not in chat.HEARTBEAT and chat.PARKED_ACK not in chat.HEARTBEAT


def test_parked_acknowledgement_survives_the_heartbeat(tmp_path):
    o = inventory()
    ctrl = controller(tmp_path)
    o["leases"][0]["metadata"]["annotations"][chat.DRAIN] = "parked:reviewed"
    ctrl.kube = Api(o["leases"][0], heartbeat)
    o["leases"] = [ctrl.kube.snapshot()]
    p.reconcile(ctrl, o, {})
    assert ctrl.kube.live["metadata"]["annotations"][chat.PARKED_ACK] == (
        "parked:reviewed"
    )


@pytest.mark.parametrize("value", ["startup:new", ""])
def test_fence_can_close_and_open_during_heartbeats(value):
    api = Api(inventory()["leases"][0], heartbeat, times=3)
    chat.set_drain(api, api.snapshot(), value)
    assert api.live["metadata"]["annotations"][chat.DRAIN] == value


def edit(section, key, value):
    def change(lease):
        heartbeat(lease)
        target = lease[section]
        (target["annotations"] if section == "metadata" else target)[key] = value

    return change


@pytest.mark.parametrize(
    "change",
    [
        edit("metadata", chat.DRAIN, "parked:operator"),
        edit("metadata", chat.PARKED_ACK, "parked:other"),
        edit("spec", "holderIdentity", "another-pod"),
        lambda lease: lease["metadata"].update(deletionTimestamp="now"),
    ],
)
def test_changed_fence_or_owner_is_never_overwritten(change):
    api = Api(inventory()["leases"][0], change)
    with pytest.raises(RetryObservation, match="resource version changed"):
        chat.set_drain(api, api.snapshot(), "startup:new")
    assert not api.writes


def test_replaced_lease_is_an_identity_failure():
    api = Api(
        inventory()["leases"][0], lambda lease: lease["metadata"].update(uid="new")
    )
    with pytest.raises(RuntimeError, match="identity changed"):
        chat.set_drain(api, api.snapshot(), "startup:new")
    assert not api.writes


def test_retries_are_bounded_and_other_objects_keep_the_strict_guard():
    api = Api(inventory()["leases"][0], heartbeat, times=99)
    with pytest.raises(RetryObservation):
        chat.set_drain(api, api.snapshot(), "startup:new")
    assert api.times == 95 and not api.writes
    api = Api(inventory()["leases"][0], heartbeat)
    with pytest.raises(RetryObservation):
        api.guarded(
            chat.LEASE,
            api.snapshot(),
            [{"op": "add", "path": "/metadata/annotations/x", "value": "y"}],
        )
    assert not api.writes
