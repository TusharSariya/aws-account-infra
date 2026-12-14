"""Bounded local-LAN TinyTuya requests. Never broadcast or retry a switch write."""

import ipaddress
import json
import time
import uuid
from pathlib import Path

import tinytuya

from .journal import Journal

SUPPORTED_VERSIONS = {"3.3": 3.3, "3.4": 3.4, "3.5": 3.5}


def _default_factory(dev_id, address, local_key, version, *, timeout=5):
    device = tinytuya.OutletDevice(
        dev_id=dev_id,
        address=address,
        local_key=local_key,
        version=version,
        connection_timeout=timeout,
        connection_retry_limit=1,
        connection_retry_delay=1,
        persist=False,
    )
    return device


def _validate_unicast_ipv4(value):
    try:
        addr = ipaddress.IPv4Address(value)
    except (ipaddress.AddressValueError, TypeError) as exc:
        raise ValueError("TinyTuya outlet requires a fixed IPv4 address") from exc
    if (
        addr.is_unspecified
        or addr.is_loopback
        or addr.is_multicast
        or addr == ipaddress.IPv4Address("255.255.255.255")
        or not addr.is_private
    ):
        raise ValueError("TinyTuya outlet address must be a private unicast LAN IPv4")
    return str(addr)


class TinyTuyaPlugs:
    def __init__(
        self,
        credentials,
        *,
        journal=None,
        clock=time.time,
        device_factory=_default_factory,
    ):
        self.path = Path(credentials).expanduser()
        self.journal = journal or Journal(self.path.parent)
        self.clock = clock
        self.device_factory = device_factory

    def credentials(self):
        if self.path.stat().st_mode & 0o077:
            raise PermissionError("TinyTuya credentials must be private (0600)")
        data = json.loads(self.path.read_text())
        devices = data.get("devices")
        if not isinstance(devices, dict) or not devices:
            raise ValueError("TinyTuya credentials require a nonempty devices map")
        validated = {}
        for dev_id, entry in devices.items():
            if not isinstance(dev_id, str) or not dev_id.strip():
                raise ValueError("TinyTuya device_id must be nonempty")
            if not isinstance(entry, dict):
                raise ValueError("TinyTuya device entry must be an object")
            address = _validate_unicast_ipv4(entry.get("address"))
            local_key = entry.get("local_key")
            if not isinstance(local_key, str) or len(local_key) < 16:
                raise ValueError("TinyTuya local_key must be at least 16 characters")
            raw_version = str(entry.get("version", "3.3"))
            if raw_version not in SUPPORTED_VERSIONS:
                raise ValueError("Unsupported TinyTuya protocol version")
            dps = str(entry.get("dps", "1")).strip()
            if not dps.isdigit():
                raise ValueError("TinyTuya dps index must be numeric")
            validated[dev_id] = {
                "address": address,
                "local_key": local_key,
                "version": SUPPORTED_VERSIONS[raw_version],
                "version_str": raw_version,
                "dps": dps,
                "label": entry.get("label", dev_id),
            }
        return validated

    def _resolve(self, outlet):
        devices = self.credentials()
        dev_id = outlet["device_id"]
        if dev_id not in devices:
            raise KeyError("Unregistered TinyTuya device_id")
        spec = devices[dev_id]
        comp = str(outlet.get("component_id", "main")).strip()
        if comp == "main":
            dps = spec["dps"]
        elif comp.isdigit():
            dps = comp
        else:
            raise ValueError("TinyTuya component_id must be 'main' or a numeric DPS")
        return dev_id, spec, dps

    def health(self):
        self.credentials()
        return {
            "expires_at": None,
            "remaining_seconds": None,
            "renewable": True,
            "refresh_verified": True,
            "refresh_uncertain": False,
            "provider": "tinytuya",
        }

    def token(self, *, force_refresh=False):
        # Local AES keys do not expire or rotate over OAuth; validate file integrity.
        _ = force_refresh
        self.credentials()
        return "local-key-verified"

    def discover(self):
        devices = self.credentials()
        items = []
        for dev_id, spec in sorted(devices.items()):
            sample = self.status({"device_id": dev_id, "component_id": spec["dps"]})
            items.append(
                {
                    "device_id": dev_id,
                    "label": spec["label"],
                    "address": spec["address"],
                    "version": spec["version_str"],
                    "components": [{"id": "main", "dps": spec["dps"]}],
                    "state": sample["state"],
                }
            )
        return items

    def status(self, outlet):
        dev_id, spec, dps = self._resolve(outlet)
        device = self.device_factory(
            dev_id,
            spec["address"],
            spec["local_key"],
            spec["version"],
        )
        try:
            result = device.status(nowait=False)
        except OSError as exc:
            raise RuntimeError("TinyTuya status request failed") from exc
        finally:
            close = getattr(device, "close", None)
            if callable(close):
                close()
        if (
            not isinstance(result, dict)
            or "Error" in result
            or "Err" in result
            or not isinstance(result.get("dps"), dict)
            or dps not in result["dps"]
            or type(result["dps"][dps]) is not bool
        ):
            raise RuntimeError("TinyTuya outlet is offline or unknown")
        state = "on" if result["dps"][dps] else "off"
        now = self.clock()
        key = f"{dev_id}:{dps}"
        with self.journal.locked("tinytuya-observed.lock"):
            observed = self.journal.read("tinytuya-observed.json", {})
            previous = observed.get(key)
            if (
                not isinstance(previous, dict)
                or previous.get("state") != state
                or type(previous.get("changed_at")) not in {int, float}
                or previous["changed_at"] > now + 5
            ):
                changed_at = now
                observed[key] = {"state": state, "changed_at": changed_at}
                self.journal.write("tinytuya-observed.json", observed)
            else:
                changed_at = float(previous["changed_at"])
        return {
            "state": state,
            "changed_at": changed_at,
            "observed_at": now,
        }

    def switch(self, outlet, state):
        if state not in {"on", "off"}:
            raise ValueError("Explicit switch state required")
        dev_id, spec, dps = self._resolve(outlet)
        target_bool = state == "on"
        device = self.device_factory(
            dev_id,
            spec["address"],
            spec["local_key"],
            spec["version"],
        )
        set_retry = getattr(device, "set_retry", None)
        if callable(set_retry):
            set_retry(False)
        try:
            result = device.set_status(target_bool, switch=int(dps), nowait=False)
        except OSError as exc:
            raise RuntimeError(
                "TinyTuya switch transport failed; observe outcome"
            ) from exc
        finally:
            close = getattr(device, "close", None)
            if callable(close):
                close()
        if not isinstance(result, dict) or "Error" in result or "Err" in result:
            raise RuntimeError("TinyTuya did not accept command; observe outcome")
        if (
            isinstance(result.get("dps"), dict)
            and dps in result["dps"]
            and result["dps"][dps] is not target_bool
        ):
            raise RuntimeError(
                "TinyTuya reported mismatched relay state; observe outcome"
            )
        return "tinytuya-" + str(uuid.uuid4())
