"""Local-LAN TinyTuya contract tests; no network sockets or real keys are used."""

import json
import time

import pytest
from homelab_capacity.interlock import Interlock, PowerBlocked
from homelab_capacity.journal import Journal
from homelab_capacity.mains import Mains, validate
from homelab_capacity.tinytuya_plugs import TinyTuyaPlugs

# Obviously fake 16-character AES keys for fixtures only.
FAKE_KEY_A = "a" * 16
FAKE_KEY_B = "b" * 16


class FakeTuyaDevice:
    def __init__(self, state_map, calls, dev_id, address, local_key, version):
        self.state_map = state_map
        self.calls = calls
        self.dev_id = dev_id
        self.address = address
        self.local_key = local_key
        self.version = version
        self.retry_enabled = True
        self.closed = False

    def set_retry(self, retry):
        self.retry_enabled = retry

    def status(self, nowait=False):
        assert nowait is False
        self.calls.append(("status", self.dev_id, self.address, self.version))
        reply = self.state_map[self.dev_id]
        if isinstance(reply, Exception):
            raise reply
        return reply

    def set_status(self, on, switch=1, nowait=False):
        assert nowait is False
        assert self.retry_enabled is False
        self.calls.append(("switch", self.dev_id, switch, on))
        reply = self.state_map.get("write_reply", {"dps": {str(switch): on}})
        if isinstance(reply, Exception):
            raise reply
        return reply

    def close(self):
        self.closed = True


def build_adapter(tmp_path, state_map=None, *, devices=None, clock=None):
    path = tmp_path / "plugs.json"
    payload = {
        "devices": devices
        or {
            "eb-primary-plug": {
                "address": "10.0.0.71",
                "local_key": FAKE_KEY_A,
                "version": "3.3",
                "dps": "1",
                "label": "Primary Server Plug",
            },
            "eb-secondary-plug": {
                "address": "10.0.0.72",
                "local_key": FAKE_KEY_B,
                "version": "3.4",
                "dps": "1",
                "label": "Secondary Server Plug",
            },
        }
    }
    path.write_text(json.dumps(payload))
    path.chmod(0o600)
    state_map = (
        state_map
        if state_map is not None
        else {"eb-primary-plug": {"dps": {"1": True}}}
    )
    calls = []
    journal = Journal(tmp_path / "journal")
    created = []

    def factory(dev_id, address, local_key, version):
        dev = FakeTuyaDevice(state_map, calls, dev_id, address, local_key, version)
        created.append(dev)
        return dev

    now = [time.time()]

    def tick():
        return clock() if clock else now[0]

    api = TinyTuyaPlugs(path, journal=journal, clock=tick, device_factory=factory)
    return api, calls, created, now, journal


def test_credentials_require_private_mode_and_private_unicast_ip(tmp_path):
    api, calls, _, _, _ = build_adapter(tmp_path)
    api.path.chmod(0o644)
    with pytest.raises(PermissionError):
        api.health()
    assert not calls

    for bad_addr in ("auto", "0.0.0.0", "127.0.0.1", "255.255.255.255", "8.8.8.8"):
        bad, _, _, _, _ = build_adapter(
            tmp_path,
            devices={
                "eb-bad": {
                    "address": bad_addr,
                    "local_key": FAKE_KEY_A,
                    "version": "3.3",
                }
            },
        )
        with pytest.raises(ValueError):
            bad.health()


def test_health_reports_permanent_non_expiring_local_authorization(tmp_path):
    api, _, _, _, _ = build_adapter(tmp_path)
    assert api.health() == {
        "expires_at": None,
        "remaining_seconds": None,
        "renewable": True,
        "refresh_verified": True,
        "refresh_uncertain": False,
        "provider": "tinytuya",
    }
    assert api.token(force_refresh=True) == "local-key-verified"


def test_status_preserves_changed_at_until_live_relay_state_changes(tmp_path):
    state_map = {"eb-primary-plug": {"dps": {"1": True}}}
    api, calls, created, now, _ = build_adapter(tmp_path, state_map)
    outlet = {"device_id": "eb-primary-plug", "component_id": "main"}

    t0 = now[0]
    first = api.status(outlet)
    assert first == {"state": "on", "changed_at": t0, "observed_at": t0}
    assert created[-1].closed is True

    now[0] = t0 + 15.0
    second = api.status(outlet)
    assert second == {"state": "on", "changed_at": t0, "observed_at": t0 + 15.0}

    now[0] = t0 + 30.0
    state_map["eb-primary-plug"] = {"dps": {"1": False}}
    third = api.status(outlet)
    assert third == {"state": "off", "changed_at": t0 + 30.0, "observed_at": t0 + 30.0}
    assert len(calls) == 3


@pytest.mark.parametrize(
    "bad_reply",
    [
        {"Error": "Network Error: Unable to Connect", "Err": "901"},
        {"dps": {}},
        {"dps": {"1": "unknown"}},
        OSError("connection timed out"),
    ],
)
def test_offline_or_corrupt_reply_is_never_interpreted_as_off(tmp_path, bad_reply):
    api, _, _, _, _ = build_adapter(tmp_path, {"eb-primary-plug": bad_reply})
    with pytest.raises(RuntimeError):
        api.status({"device_id": "eb-primary-plug", "component_id": "main"})


@pytest.mark.parametrize(
    "write_failure",
    [
        {"Error": "Check device key or version", "Err": "914"},
        {"dps": {"1": True}},  # contradicts requested "off"
        TimeoutError("socket timed out"),
    ],
)
def test_failed_switch_is_never_retried_and_does_not_leak_local_key(
    tmp_path, write_failure
):
    state_map = {
        "eb-primary-plug": {"dps": {"1": True}},
        "write_reply": write_failure,
    }
    api, calls, created, _, _ = build_adapter(tmp_path, state_map)
    with pytest.raises(RuntimeError) as caught:
        api.switch({"device_id": "eb-primary-plug", "component_id": "main"}, "off")
    assert calls == [("switch", "eb-primary-plug", 1, False)]
    assert created[0].closed is True
    assert FAKE_KEY_A not in str(caught.value)


def test_mains_end_to_end_cut_and_energize_with_tinytuya_provider(tmp_path):
    state_map = {"eb-primary-plug": {"dps": {"1": True}}}
    api, calls, _, now, journal = build_adapter(tmp_path, state_map)
    lock = Interlock(tmp_path / "locks", "primary")
    entry = {
        "enabled": True,
        "mode": "automatic",
        "provider": "tinytuya",
        "credentials_file": str(api.path),
        "outlets": [{"device_id": "eb-primary-plug", "component_id": "main"}],
    }
    validate({"mains": {"primary": entry}})

    # Record commissioning & site receipts so may_cut() exercises full automatic gates.
    journal.write(
        "primary-mains-acceptance.json",
        {"host": "primary", "outlets": entry["outlets"], "cycle_id": "verified-cycle"},
    )
    journal.write(
        "primary-mains-site.json",
        {
            "outlets": entry["outlets"],
            "electrical_rating": {"evidence": "15A", "checked_at": 900},
            "exclusive_load": {"evidence": "IMM loss check", "checked_at": 900},
            "no_competing_automation": {"evidence": "LAN only", "checked_at": 900},
        },
    )

    mains = Mains(entry, journal, "primary", lock, adapter=api, clock=lambda: now[0])
    assert mains.observe(imm_available=True) == "on"
    mains.may_cut()  # passes without allow_temporary_credentials

    # Graceful host shutdown completes; advance("off") sends one local TCP command.
    mains.shutdown_started("op-1")
    mains.shutdown_acknowledged()
    now[0] = time.time()
    state_map["write_reply"] = {}  # ACK frame without immediate status change
    mains.advance("off")
    pending_at = lock.read()["pending"]["at"]
    assert lock.read()["pending"]["action"] == "mains-off"

    # If relay has not yet opened, old changed_at < pending.at holds lock.
    now[0] = pending_at + 2.0
    assert mains.observe(imm_available=True) == "on"
    assert lock.read()["pending"] is not None

    # Relay opens and IMM drops offline -> settles mains-off and transitions phase to off.
    now[0] = pending_at + 5.0
    state_map["eb-primary-plug"] = {"dps": {"1": False}}
    assert mains.observe(imm_available=False) == "off"
    assert lock.read()["pending"] is None
    assert mains.read()["phase"] == "off"

    # Demand arrives -> mains-on energizes plug and waits for IMM standby.
    state_map["write_reply"] = {"dps": {"1": True}}
    mains.advance("on")
    on_pending_at = lock.read()["pending"]["at"]
    assert lock.read()["pending"]["action"] == "mains-on"
    now[0] = on_pending_at + 5.0
    state_map["eb-primary-plug"] = {"dps": {"1": True}}
    assert mains.observe(imm_available=False) == "on"
    assert lock.read()["pending"] is not None  # waits until IMM answers on :443
    now[0] = on_pending_at + 20.0
    assert mains.observe(imm_available=True) == "on"
    assert lock.read()["pending"] is None
    assert mains.read()["phase"] == "standby"

    # Unexpected manual plug shutoff while standby -> blocks for operator inspection.
    mains.journal.write("primary-mains.json", {**mains.read(), "phase": "off"})
    with pytest.raises(PowerBlocked, match="Unexpected outlet change"):
        mains.observe(imm_available=True)
