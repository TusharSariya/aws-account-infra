import json
import runpy
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
VALUES = ROOT / "config/environments/kubernetes/homelab/gemini-values.yaml"
CHART = ROOT / "charts/homelab-gemini-studio"


def render(**overrides):
    values = yaml.safe_load(VALUES.read_text())
    values.update(overrides)
    output = subprocess.check_output(
        ["helm", "template", "studio", str(CHART), "-n", "homelab-services", "-f", "-"],
        input=json.dumps(values).encode(),
    )
    return {
        (obj["kind"], obj["metadata"]["name"]): obj
        for obj in yaml.safe_load_all(output)
        if obj
    }


def test_private_source_pointer_matches_release_without_submodule_checkout():
    config = yaml.safe_load(VALUES.read_text())
    mode, revision, *_ = subprocess.check_output(
        ["git", "ls-files", "--stage", "apps/platform/gemini-studio"],
        cwd=ROOT,
        text=True,
    ).split()
    assert mode == "160000" and config["sourceRevision"] == revision
    assert len(set(config["images"].values())) == 3


def test_isolated_migration_and_production():
    isolated = render(enabled=True, migration=True, syncEnabled=False, expose=False)
    assert {kind for kind, _ in isolated} == {
        "NetworkPolicy",
        "Pod",
        "PersistentVolumeClaim",
    }
    docs = render(enabled=True, migration=False, expose=True, syncEnabled=True)
    pvc = docs["PersistentVolumeClaim", "gemini-data"]
    assert pvc["spec"]["resources"]["requests"]["storage"] == "64Gi"
    assert pvc["spec"]["storageClassName"] == "worker-local-retain"
    assert pvc["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"
    for app in ("gemini-studio", "gemini-compression", "gemini-sync"):
        deployment = docs["Deployment", app]["spec"]
        assert deployment["replicas"] == (2 if app == "gemini-compression" else 1)
        pod = deployment["template"]["spec"]
        assert not pod["automountServiceAccountToken"]
        assert pod["nodeSelector"]["kubernetes.io/hostname"] == "talos-worker-01"
        assert pod["securityContext"]["runAsNonRoot"]
        assert pod["containers"][0]["securityContext"]["readOnlyRootFilesystem"]
        assert ("persistentVolumeClaim" in str(pod)) == (app == "gemini-studio")
        assert ("gemini-remote" in str(pod)) == (app == "gemini-sync")
        assert ("gemini-federation" in str(pod)) == (app == "gemini-studio")
    assert "gemini-transfer" not in str(docs["Deployment", "gemini-compression"])
    assert "ipBlock" not in str(docs["NetworkPolicy", "gemini-compression"])
    ingress = docs["Ingress", "gemini"]
    assert ingress["metadata"]["annotations"]["tailscale.com/tags"] == "tag:gemini"
    assert ingress["spec"]["defaultBackend"]["service"]["name"] == "gemini-gateway"
    assert not any(kind == "Ingress" for kind, _ in render(enabled=True, expose=False))


def test_manifest_disallows_paths_outside_the_stage():
    read = runpy.run_path(str(ROOT / "scripts/gemini-transfer.py"))["manifest"]
    assert read("a" * 64 + "  saved-chats/index.json\n") == {
        "saved-chats/index.json": "a" * 64
    }
    for name in ["../.env.local", "generated-images/../../config", "/tmp/example"]:
        with pytest.raises(ValueError):
            read("a" * 64 + "  " + name)
