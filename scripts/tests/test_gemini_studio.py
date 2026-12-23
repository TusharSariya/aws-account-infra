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
    isolated = render(enabled=True, migration=True, syncEnabled=False, expose=False, compact=False)
    assert {kind for kind, _ in isolated} == {
        "NetworkPolicy",
        "Pod",
        "PersistentVolumeClaim",
    }
    assert ("PersistentVolumeClaim", "gemini-catalog") not in isolated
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
        assert pod["nodeSelector"]["kubernetes.io/hostname"] == "talos-worker-02"
        assert pod["securityContext"]["runAsNonRoot"]
        assert pod["containers"][0]["securityContext"]["readOnlyRootFilesystem"]
        assert ("persistentVolumeClaim" in str(pod)) == (app == "gemini-studio")
        assert ("gemini-remote" in str(pod)) == (app == "gemini-sync")
        assert ("gemini-federation" in str(pod)) == (app == "gemini-studio")
    web = docs["Deployment", "gemini-studio"]["spec"]["template"]["spec"]
    compact = render(enabled=True, migration=False, compact=True, syncEnabled=True)
    assert compact["PersistentVolumeClaim", "gemini-catalog"]["spec"]["resources"]["requests"]["storage"] == "10Gi"
    volumes = compact["Deployment", "gemini-studio"]["spec"]["template"]["spec"]["volumes"]
    assert [v["persistentVolumeClaim"]["claimName"] for v in volumes if "persistentVolumeClaim" in v] == ["gemini-catalog"]
    assert {"name": "jxl-cache", "emptyDir": {"sizeLimit": "2Gi"}} in web["volumes"]
    assert {"name": "jxl-cache", "mountPath": "/cache"} in web["containers"][0]["volumeMounts"]
    assert "gemini-transfer" not in str(docs["Deployment", "gemini-compression"])
    assert "ipBlock" not in str(docs["NetworkPolicy", "gemini-compression"])
    ingress = docs["Ingress", "gemini"]
    assert ingress["metadata"]["annotations"]["tailscale.com/tags"] == "tag:gemini"
    assert ingress["spec"]["defaultBackend"]["service"]["name"] == "gemini-gateway"
    assert not any(kind == "Ingress" for kind, _ in render(enabled=True, expose=False))


def test_compaction_mounts_both_retained_claims_without_writers_or_ingress():
    options = dict(enabled=True, migration=True, compact=True, syncEnabled=False, expose=False)
    docs = render(**options)
    assert {kind for kind, _ in docs} == {"NetworkPolicy", "Pod", "PersistentVolumeClaim"}
    pod = docs["Pod", "gemini-migration"]["spec"]
    claims = {v["name"]: v["persistentVolumeClaim"]["claimName"] for v in pod["volumes"]}
    mounts = {m["mountPath"]: claims[m["name"]] for m in pod["containers"][0]["volumeMounts"]}
    assert mounts == {"/data": "gemini-data", "/catalog": "gemini-catalog"}
    for name in claims.values():
        claim = docs["PersistentVolumeClaim", name]
        assert claim["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"
        assert claim["spec"]["storageClassName"] == "worker-local-retain"
    for flag in ("expose", "syncEnabled"):
        with pytest.raises(subprocess.CalledProcessError):
            render(**{**options, flag: True})


def test_manifest_disallows_paths_outside_the_stage():
    read = runpy.run_path(str(ROOT / "scripts/gemini-transfer.py"))["manifest"]
    assert read("a" * 64 + "  saved-chats/index.json\n") == {
        "saved-chats/index.json": "a" * 64
    }
    for name in ["../.env.local", "generated-images/../../config", "/tmp/example"]:
        with pytest.raises(ValueError):
            read("a" * 64 + "  " + name)


def test_full_backup_uses_legacy_claim_and_independent_read_only_monitor():
    full = {
        "enabled": True,
        "recipient": "age1" + "a" * 58,
        "maxBytes": "10485760",
        "sourceRevision": "1" * 40,
        "infrastructureRevision": "2" * 40,
        "configRevision": "3" * 64,
    }
    options = dict(enabled=True, migration=False, compact=True, syncEnabled=True)
    assert ("Deployment", "gemini-backup-monitor") not in render(**options)
    docs = render(**options, fullBackup=full)
    web = docs["Deployment", "gemini-studio"]["spec"]["template"]["spec"]
    monitor = docs["Deployment", "gemini-backup-monitor"]["spec"]["template"]["spec"]
    assert {"name": "recovery-config", "configMap": {"name": "gemini-full-backup"}} in web["volumes"]
    assert {"name": "data", "mountPath": "/recovery-budget", "subPath": "recovery-budget"} in web["containers"][0]["volumeMounts"]
    assert docs["Service", "gemini-backup-monitor"]["spec"]["ports"] == [
        {"name": "metrics", "port": 8080}
    ]
    assert docs["NetworkPolicy", "gemini-backup-monitor"]["spec"]["ingress"] == [
        {
            "from": [{
                "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "monitoring"}},
                "podSelector": {"matchLabels": {"app": "prometheus"}},
            }],
            "ports": [{"port": 8080, "protocol": "TCP"}],
        }
    ]
    assert "gemini-recovery-monitor" not in str(web)
    assert monitor["nodeSelector"] == {"node-role.kubernetes.io/control-plane": ""}
    assert not monitor["automountServiceAccountToken"]
    assert [v["secret"]["secretName"] for v in monitor["volumes"]] == ["gemini-recovery-monitor"]
    assert json.loads(docs["ConfigMap", "gemini-full-backup"]["data"]["recovery-config.json"]) == {
        "source_revision": full["sourceRevision"],
        "infrastructure_revision": full["infrastructureRevision"],
        "config_revision": full["configRevision"],
    }
    for flag in ("migration", "portable"):
        with pytest.raises(subprocess.CalledProcessError):
            render(**{**options, flag: True}, fullBackup=full)
    with pytest.raises(subprocess.CalledProcessError):
        render(**{**options, "syncEnabled": False}, fullBackup=full)
    with pytest.raises(subprocess.CalledProcessError):
        render(**options, fullBackup={**full, "recipient": "invalid"})



def test_incremental_configuration_fences_legacy_backup_and_sync():
    with pytest.raises(subprocess.CalledProcessError):
        render(fullBackup={"enabled": False, "incremental": True})
    docs = render(enabled=True, migration=False, syncEnabled=True, fullBackup={
        "enabled": True,
        "incremental": True,
        "recipient": "age1" + "a" * 58,
        "maxBytes": "1400000000",
        "sourceRevision": "1" * 40,
        "infrastructureRevision": "2" * 40,
        "configRevision": "3" * 64,
    })
    for name in ("gemini-studio", "gemini-sync"):
        env = docs["Deployment", name]["spec"]["template"]["spec"]["containers"][0]["env"]
        assert {"name": "STUDIO_INCREMENTAL_BACKUP", "value": "1"} in env
    compression = docs["Deployment", "gemini-compression"]["spec"]["template"]["spec"]
    assert "STUDIO_INCREMENTAL_BACKUP" not in str(compression)
