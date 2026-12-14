import importlib.util
import json
from pathlib import Path

import pytest
from homelab_capacity.config import load

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location(
    "coordinator_entrypoint",
    ROOT / "apps/containers/homelab-coordinator/entrypoint.py",
)
entrypoint = importlib.util.module_from_spec(spec)
spec.loader.exec_module(entrypoint)


def test_entrypoint_stages_mode_0600_secrets_and_valid_coordinator_config(
    tmp_path, monkeypatch
):
    state = tmp_path / "state"
    secrets = tmp_path / "secrets"
    private = tmp_path / "private"
    sa = tmp_path / "sa"
    config_dir = tmp_path / "config"
    secrets.mkdir()
    sa.mkdir()
    config_dir.mkdir()

    # Simulate Kubernetes Secret volume group-readable 0440 permissions.
    for name in (
        "pve_key",
        "known_hosts",
        "talosconfig",
        "imm-primary.json",
        "imm-secondary.json",
        "plugs.json",
    ):
        f = secrets / name
        f.write_text(
            json.dumps(
                {"devices": {"eb-1": {"address": "10.0.0.71", "local_key": "a" * 16}}}
            )
            + "\n"
        )
        f.chmod(0o440)

    (sa / "ca.crt").write_text("ca-pem")
    (sa / "token").write_text("projected-jwt")

    template_path = config_dir / "coordinator-template.json"
    template_path.write_text(
        json.dumps(
            {
                "modes": {"primary": "automatic", "secondary": "observe"},
                "idle_seconds": 300,
                "imm_username": "capacity",
                "imm_addresses": {"primary": "10.0.0.98", "secondary": "10.0.0.67"},
                "gateways": [],
                "capacity": None,
                "mains": {
                    "primary": {
                        "enabled": True,
                        "mode": "automatic",
                        "provider": "tinytuya",
                        "address": "10.0.0.71",
                        "outlets": [{"device_id": "eb-1", "component_id": "main"}],
                    }
                },
            }
        )
    )

    monkeypatch.setattr(entrypoint, "STATE_DIR", state)
    monkeypatch.setattr(entrypoint, "SECRETS_DIR", secrets)
    monkeypatch.setattr(entrypoint, "PRIVATE_DIR", private)
    monkeypatch.setattr(entrypoint, "TEMPLATE_PATH", template_path)
    monkeypatch.setattr(entrypoint, "SA_DIR", sa)

    rendered_path = entrypoint.stage()
    assert rendered_path.stat().st_mode & 0o077 == 0
    assert (private / "pve_key").stat().st_mode & 0o077 == 0
    assert (private / "plugs.json").stat().st_mode & 0o077 == 0

    parsed = load(rendered_path)
    assert parsed["mains"]["primary"]["provider"] == "tinytuya"
    assert parsed["mains"]["primary"]["credentials_file"] == str(private / "plugs.json")
    assert "address" not in parsed["mains"]["primary"]

    kubeconfig = json.loads((private / "kubeconfig").read_text())
    assert kubeconfig["users"][0]["user"]["tokenFile"] == str(sa / "token")


def test_entrypoint_fails_closed_when_required_secret_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(entrypoint, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(entrypoint, "SECRETS_DIR", tmp_path / "empty-secrets")
    monkeypatch.setattr(entrypoint, "PRIVATE_DIR", tmp_path / "private")
    (tmp_path / "empty-secrets").mkdir()
    with pytest.raises(FileNotFoundError, match="pve_key"):
        entrypoint.stage()
