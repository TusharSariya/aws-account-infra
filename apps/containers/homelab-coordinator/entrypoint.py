#!/usr/bin/env python3
"""Stage mode-0600 private credentials onto tmpfs and launch homelab-coordinator."""

import json
import os
import shutil
import sys
from pathlib import Path

STATE_DIR = Path(os.environ.get("COORDINATOR_STATE_DIR", "/state"))
SECRETS_DIR = Path(os.environ.get("COORDINATOR_SECRETS_DIR", "/secrets"))
PRIVATE_DIR = Path(
    os.environ.get("COORDINATOR_PRIVATE_DIR", "/run/coordinator-private/private")
)
TEMPLATE_PATH = Path(
    os.environ.get("COORDINATOR_TEMPLATE", "/config/coordinator-template.json")
)
SA_DIR = Path(
    os.environ.get(
        "COORDINATOR_SA_DIR", "/var/run/secrets/kubernetes.io/serviceaccount"
    )
)
API_SERVER = os.environ.get(
    "COORDINATOR_API_SERVER",
    f"https://{os.environ.get('KUBERNETES_SERVICE_HOST', '10.96.0.1')}:{os.environ.get('KUBERNETES_SERVICE_PORT', '443')}",
)

REQUIRED_SECRETS = (
    "pve_key",
    "known_hosts",
    "talosconfig",
    "imm-primary.json",
    "imm-secondary.json",
)


def write_private_json(path: Path, payload: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)
        handle.write("\n")
    tmp.chmod(0o600)
    tmp.replace(path)


def copy_private_secret(source: Path, dest: Path) -> None:
    if not source.is_file():
        raise FileNotFoundError(f"Required coordinator secret missing: {source.name}")
    data = source.read_bytes()
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    tmp.chmod(0o600)
    tmp.replace(dest)


def stage() -> Path:
    os.umask(0o077)
    for sub in ("journal", "locks"):
        target = STATE_DIR / sub
        target.mkdir(mode=0o700, parents=True, exist_ok=True)
        if target.stat().st_uid == os.getuid():
            target.chmod(0o700)

    PRIVATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    if PRIVATE_DIR.stat().st_uid == os.getuid():
        PRIVATE_DIR.chmod(0o700)

    for name in REQUIRED_SECRETS:
        copy_private_secret(SECRETS_DIR / name, PRIVATE_DIR / name)

    template = json.loads(TEMPLATE_PATH.read_text(encoding="utf-8"))
    mains_cfg = template.get("mains", {})
    need_plugs = any(
        entry.get("outlets") for entry in mains_cfg.values() if isinstance(entry, dict)
    )
    plugs_src = SECRETS_DIR / "plugs.json"
    plugs_dst = PRIVATE_DIR / "plugs.json"
    if need_plugs or plugs_src.is_file():
        copy_private_secret(plugs_src, plugs_dst)

    ca_file = SA_DIR / "ca.crt"
    token_file = SA_DIR / "token"
    if not ca_file.is_file() or not token_file.is_file():
        raise FileNotFoundError("Projected ServiceAccount credentials are missing")

    kubeconfig_path = PRIVATE_DIR / "kubeconfig"
    write_private_json(
        kubeconfig_path,
        {
            "apiVersion": "v1",
            "kind": "Config",
            "clusters": [
                {
                    "name": "homelab",
                    "cluster": {
                        "server": API_SERVER,
                        "certificate-authority": str(ca_file),
                    },
                }
            ],
            "users": [
                {
                    "name": "retained-host-coordinator",
                    "user": {"tokenFile": str(token_file)},
                }
            ],
            "contexts": [
                {
                    "name": "default",
                    "context": {
                        "cluster": "homelab",
                        "user": "retained-host-coordinator",
                    },
                }
            ],
            "current-context": "default",
        },
    )

    imm_addresses = template["imm_addresses"]
    imm_username = template.get("imm_username", "capacity")
    hosts_path = PRIVATE_DIR / "hosts.json"
    write_private_json(
        hosts_path,
        {
            "lock_dir": str(STATE_DIR / "locks"),
            "known_hosts": str(PRIVATE_DIR / "known_hosts"),
            "hosts": {
                host: {
                    "address": imm_addresses[host],
                    "username": imm_username,
                    "transport": "ipmi",
                    "password_file": str(PRIVATE_DIR / f"imm-{host}.json"),
                }
                for host in ("primary", "secondary")
            },
        },
    )

    rendered_mains = {}
    for host, entry in mains_cfg.items():
        item = dict(entry)
        item.pop("address", None)
        if item.get("outlets"):
            item["credentials_file"] = str(plugs_dst)
        rendered_mains[host] = item

    coordinator_path = PRIVATE_DIR / "coordinator.json"
    write_private_json(
        coordinator_path,
        {
            "modes": template["modes"],
            "idle_seconds": template["idle_seconds"],
            "journal": str(STATE_DIR / "journal"),
            "power_config": str(hosts_path),
            "pve_key": str(PRIVATE_DIR / "pve_key"),
            "known_hosts": str(PRIVATE_DIR / "known_hosts"),
            "in_cluster": True,
            "kubectl": shutil.which("kubectl") or "/usr/local/bin/kubectl",
            "kubeconfig": str(kubeconfig_path),
            "talosctl": shutil.which("talosctl") or "/usr/local/bin/talosctl",
            "talosconfig": str(PRIVATE_DIR / "talosconfig"),
            "gateways": template.get("gateways", []),
            "capacity": template.get("capacity"),
            "mains": rendered_mains,
        },
    )
    return coordinator_path


def main() -> None:
    config_path = stage()
    if len(sys.argv) > 1:
        os.execvp(sys.argv[1], sys.argv[1:])
    binary = shutil.which("homelab-coordinator") or "/usr/local/bin/homelab-coordinator"
    os.execvp(
        binary,
        ["homelab-coordinator", "--config", str(config_path)],
    )


if __name__ == "__main__":
    main()
