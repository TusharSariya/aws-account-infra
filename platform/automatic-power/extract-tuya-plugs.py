#!/usr/bin/env python3
"""Extract Smart Life / Tuya local keys via QR login and verify LAN TCP :6668 access.

Writes mode-0600 plugs.json outside the repository without printing local_key values.
Run once from a LAN workstation via:
  uv run --with tuya-device-sharing-sdk --with qrcode --with tinytuya==1.17.4 \
    python3 platform/automatic-power/extract-tuya-plugs.py \
    --user-code YOUR_SMART_LIFE_USER_CODE \
    --output ~/.config/homelab-capacity/plugs.json \
    --ip DEVICE_ID_1=10.0.0.71 --ip DEVICE_ID_2=10.0.0.72
"""

import argparse
import ipaddress
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# Official Home Assistant Tuya Device Sharing client ID (bypasses IoT Core 6-month trial).
CLIENT_ID = "HA_3y9q4ak7g4ephrvke"
SCHEMA = "haauthorize"


def parse_ip_map(entries: list[str]) -> dict[str, str]:
    mapping = {}
    for item in entries:
        if "=" not in item:
            raise ValueError("Expected --ip DEVICE_ID=IPV4_ADDRESS")
        dev_id, raw_ip = item.split("=", 1)
        addr = ipaddress.IPv4Address(raw_ip.strip())
        if not addr.is_private or addr.is_loopback or addr.is_unspecified:
            raise ValueError(f"Expected private LAN IPv4 address, got {raw_ip}")
        mapping[dev_id.strip()] = str(addr)
    return mapping


def ensure_outside_repo(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    if resolved == ROOT or ROOT in resolved.parents:
        raise ValueError("Refusing to write private local keys inside the repository")
    resolved.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return resolved


def qr_fetch_devices(user_code: str, app_schema: str) -> list[dict]:
    import qrcode
    from tuya_sharing import LoginControl, Manager, SharingTokenListener

    class NoopListener(SharingTokenListener):
        def update_token(self, token_info):
            pass

    login = LoginControl()
    response = login.qr_code(CLIENT_ID, SCHEMA, user_code)
    if not response.get("success"):
        raise RuntimeError("Failed to request Tuya QR login code; check --user-code")
    qr_token = response["result"]["qrcode"]
    qr_url = f"tuyaSmart--qrLogin?token={qr_token}"

    qr = qrcode.QRCode(border=1)
    qr.add_data(qr_url)
    print(
        f"\nScan this QR code in the {app_schema} mobile app (Me -> top-right [+] scanner):\n"
    )
    qr.print_ascii(invert=True)
    input("\nPress Enter after tapping 'Confirm login' on your phone...")

    ok, info = login.login_result(qr_token, CLIENT_ID, user_code)
    if not ok:
        raise RuntimeError("QR login was not confirmed or expired")

    manager = Manager(
        CLIENT_ID,
        user_code,
        info["terminal_id"],
        info["endpoint"],
        info,
        NoopListener(),
    )
    manager.update_device_cache()
    results = []
    for dev in manager.device_map.values():
        local_key = getattr(dev, "local_key", None) or (
            dev.get("local_key") if isinstance(dev, dict) else None
        )
        if not local_key:
            continue
        results.append(
            {
                "device_id": dev.id,
                "name": dev.name,
                "category": getattr(dev, "category", ""),
                "local_key": local_key,
            }
        )
    return results


def probe_lan(dev_id: str, address: str, local_key: str, dps: str) -> tuple[str, str]:
    import tinytuya

    for version in ("3.3", "3.4", "3.5"):
        dev = tinytuya.OutletDevice(
            dev_id=dev_id,
            address=address,
            local_key=local_key,
            version=float(version),
            connection_timeout=4,
            connection_retry_limit=1,
            persist=False,
        )
        try:
            reply = dev.status(nowait=False)
        finally:
            dev.close()
        if (
            isinstance(reply, dict)
            and "Error" not in reply
            and isinstance(reply.get("dps"), dict)
            and dps in reply["dps"]
            and type(reply["dps"][dps]) is bool
        ):
            return version, ("on" if reply["dps"][dps] else "off")
    raise RuntimeError(
        f"Could not verify {dev_id} at {address}:6668 on protocol 3.3/3.4/3.5"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--user-code",
        required=True,
        help="Smart Life / Tuya Smart app User Code (Settings -> Account and Security -> User Code)",
    )
    parser.add_argument(
        "--app",
        default="Smart Life",
        choices=["Smart Life", "Tuya Smart"],
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--ip",
        action="append",
        default=[],
        help="Static DHCP reservation mapping DEVICE_ID=10.0.0.X (repeatable)",
    )
    parser.add_argument("--dps", default="1", help="Relay DPS index (default: 1)")
    parser.add_argument(
        "--skip-probe",
        action="store_true",
        help="Write plugs.json before assigning static IPs (requires --version)",
    )
    parser.add_argument("--version", default="3.3", choices=["3.3", "3.4", "3.5"])
    args = parser.parse_args()

    os.umask(0o077)
    output_path = ensure_outside_repo(args.output)
    ip_map = parse_ip_map(args.ip)
    fetched = qr_fetch_devices(args.user_code, args.app)
    if not fetched:
        raise RuntimeError("No local_key-capable devices returned by account")

    print("\nDiscovered devices (keys redacted):")
    for item in fetched:
        print(
            f"  - {item['device_id']}  name={item['name']!r}  category={item['category']}"
        )

    devices_out = {}
    for item in fetched:
        dev_id = item["device_id"]
        if ip_map and dev_id not in ip_map:
            continue
        address = ip_map.get(dev_id, "")
        if not args.skip_probe:
            if not address:
                raise ValueError(
                    f"Pass --ip {dev_id}=10.0.0.X (router static DHCP reservation) to verify LAN control"
                )
            version, state = probe_lan(dev_id, address, item["local_key"], args.dps)
            print(
                f"  Verified {dev_id} ({item['name']!r}) @ {address}:6668 -> protocol v{version}, state={state}"
            )
        else:
            version = args.version
        devices_out[dev_id] = {
            "address": address or "10.0.0.254",
            "local_key": item["local_key"],
            "version": version,
            "dps": args.dps,
            "label": item["name"],
        }

    if not devices_out:
        raise RuntimeError("No matching devices selected by --ip filters")

    fd = os.open(output_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump({"devices": devices_out}, stream, indent=2)
        stream.write("\n")
    output_path.chmod(0o600)
    print(
        f"\nWrote {len(devices_out)} verified device(s) to {output_path} (mode 0600)."
    )


if __name__ == "__main__":
    main()
