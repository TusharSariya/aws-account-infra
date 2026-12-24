import hashlib
import json
import runpy
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
VALUES = ROOT / "config/environments/kubernetes/homelab/gemini-values.yaml"
CHART = ROOT / "charts/homelab-gemini-studio"
sys.path.insert(0, str(ROOT / "scripts"))

import argocd_release as ar

FULL_BACKUP = {
    "enabled": True,
    "incremental": True,
    "recipient": "age1" + "a" * 58,
    "maxBytes": "1700000000",
    "sourceRevision": "1" * 40,
    "infrastructureRevision": "2" * 40,
    "configRevision": "3" * 64,
}


def legacy_values(**overrides):
    """The committed values in legacy mode, whichever mode the file records."""
    values = yaml.safe_load(VALUES.read_text())
    values.pop("portableRelease", None)
    values.update(
        portable=False, migration=False, compact=True, expose=True, syncEnabled=True,
        megaCmd=True, compressionReplicas=2, interactiveHeadroom=False,
        fullBackup={"enabled": False, "incremental": False},
    )
    values.update(overrides)
    return values


@pytest.fixture
def legacy_gemini(tmp_path, monkeypatch):
    """Point the release code at legacy values with full backup on."""
    path = tmp_path / "legacy-gemini-values.yaml"
    path.write_text(yaml.safe_dump(legacy_values(fullBackup=FULL_BACKUP)))
    monkeypatch.setattr(ar, "gemini_values", lambda: path)


def render(**overrides):
    # The test cases select their features explicitly.
    return render_values(legacy_values(**overrides))


def render_values(values):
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
    # The legacy pins stay on the version a rollback returns to.
    live = config["portableRelease"] if config.get("portable") else config
    assert mode == "160000" and live["sourceRevision"] == revision
    assert len(set(config["images"].values())) == 3


def test_committed_values_render_for_their_mode():
    values = yaml.safe_load(VALUES.read_text())
    if not values.get("portable"):
        # Inventory, image pins, placement and the backup monitor of the legacy release.
        assert ("PersistentVolumeClaim", "gemini-data") in ar.render("gemini")
        return
    ar.studio.verify_render(render_values(values), values)
    backup = values["fullBackup"]
    assert backup["enabled"] is False and backup["incremental"] is False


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


def portable_values():
    roles = ("web", "generation", "compression", "sync")
    return {
        "enabled": True,
        "portable": True,
        "migration": False,
        "compact": False,
        "megaCmd": False,
        "syncEnabled": False,
        "expose": False,
        "portableRelease": {
            "sourceRevision": "a" * 40,
            "images": {
                role: f"ghcr.io/tusharsariya/gemini-studio@sha256:{str(i) * 64}"
                for i, role in enumerate(roles, 1)
            },
        },
    }


def test_portable_render_stages_owner_bound_foreground_and_bounded_jobs():
    docs = render(**portable_values())
    owner_selector = {
        "homelab.tfdraw.dev/stateless-compute": "true",
        "homelab.tfdraw.dev/gemini-studio-owner": "true",
    }
    deployments = {name: obj for (kind, name), obj in docs.items() if kind == "Deployment"}
    assert set(deployments) == {"gemini-studio", "gemini-generation", "gemini-sync-owner"}
    assert {name for kind, name in docs if kind == "ServiceAccount"} == {
        "gemini-studio",
        "gemini-sync-owner",
    }
    assert not {"Job", "Pod", "CronJob", "Ingress", "PersistentVolumeClaim", "Secret"} & {
        kind for kind, _ in docs
    }
    for name, deployment in deployments.items():
        spec = deployment["spec"]
        pod = spec["template"]["spec"]
        assert spec["strategy"] == {"type": "Recreate"}
        assert spec["replicas"] == 0
        assert pod["nodeSelector"] == owner_selector
        assert not pod["automountServiceAccountToken"]
        assert pod["serviceAccountName"] == name
        assert not any("persistentVolumeClaim" in v or "hostPath" in v for v in pod["volumes"])
        assert all(v["emptyDir"]["sizeLimit"] for v in pod["volumes"] if "emptyDir" in v)
        container = pod["containers"][0]
        assert set(container["resources"]["requests"]) == {"cpu", "memory", "ephemeral-storage"}
        assert set(container["resources"]["limits"]) == {"cpu", "memory", "ephemeral-storage"}
        env = {entry["name"]: entry for entry in container["env"]}
        assert env["STUDIO_OWNER_GENERATION"]["valueFrom"]["fieldRef"]["fieldPath"].endswith(
            "['homelab.tfdraw.dev/gemini-owner-generation']"
        )
        assert ("GOOGLE_APPLICATION_CREDENTIALS" in env) == (name == "gemini-generation")
        assert ("SYNC_TOKEN" in env) == (name != "gemini-generation")
        assert ("STUDIO_PREVIOUS_GENERATION" in env) == (name == "gemini-studio")
        if name != "gemini-sync-owner":
            assert env["STUDIO_REQUIRE_OWNER_FENCE"]["value"] == "1"
            assert pod["priorityClassName"] == "homelab-nonpreempting"
            for labels in (deployment["metadata"]["labels"], spec["template"]["metadata"]["labels"]):
                assert labels["kueue.x-k8s.io/queue-name"] == "homelab-interactive"
                assert labels["kueue.x-k8s.io/priority-class"] == "homelab-interactive"

    jobs = docs["ConfigMap", "gemini-background-jobs"]["data"]
    assert set(jobs) == {"compression.yaml", "compression.json", "sync.yaml", "sync.json"}
    for filename, script in (
        ("compression.yaml", "cluster/worker.ts"),
        ("sync.yaml", "cluster/sync-worker.ts"),
    ):
        role = Path(filename).stem
        job = yaml.safe_load(jobs[filename])
        assert job == json.loads(jobs[f"{role}.json"])
        labels = job["metadata"]["labels"]
        spec = job["spec"]
        assert job["kind"] == "Job"
        assert labels["kueue.x-k8s.io/queue-name"] == "homelab-background"
        assert labels["kueue.x-k8s.io/priority-class"] == "homelab-compute"
        assert spec["suspend"] and spec["parallelism"] == spec["completions"] == 1
        assert spec["backoffLimit"] == 0
        assert spec["activeDeadlineSeconds"] == 600
        assert spec["ttlSecondsAfterFinished"] == 900
        assert spec["template"]["metadata"]["labels"] == {"app": f"gemini-{role}"}
        pod = spec["template"]["spec"]
        assert pod["nodeSelector"] == {"homelab.tfdraw.dev/stateless-compute": "true"}
        assert pod["serviceAccountName"] == f"gemini-{role}"
        assert pod["priorityClassName"] == "homelab-nonpreempting"
        assert not pod["automountServiceAccountToken"]
        assert pod["volumes"] == [{"name": "tmp", "emptyDir": {"sizeLimit": "512Mi"}}]
        container = pod["containers"][0]
        assert container["command"] == ["node", "--import", "tsx", script]
        assert set(container["resources"]["requests"]) == {"cpu", "memory", "ephemeral-storage"}
        assert set(container["resources"]["limits"]) == {"cpu", "memory", "ephemeral-storage"}
        refs = [entry["valueFrom"]["secretKeyRef"] for entry in container["env"] if "valueFrom" in entry]
        assert refs == [{"name": "gemini-background", "key": role}]


def test_portable_network_separates_gateway_and_worker_ports():
    docs = render(**portable_values())
    web = docs["NetworkPolicy", "gemini-studio"]["spec"]
    assert web["ingress"] == [
        {
            "from": [{"podSelector": {"matchLabels": {"app": "gemini-gateway"}}}],
            "ports": [{"port": 3000}, {"port": 3001}],
        },
        {
            "from": [
                {"podSelector": {"matchLabels": {"app": "gemini-compression"}}},
                {"podSelector": {"matchLabels": {"app": "gemini-sync"}}},
            ],
            "ports": [{"port": 3002}],
        },
    ]
    for role in ("compression", "sync"):
        spec = docs["NetworkPolicy", f"gemini-{role}"]["spec"]
        assert spec["policyTypes"] == ["Ingress", "Egress"] and "ingress" not in spec
        assert spec["egress"][1] == {
            "to": [{"podSelector": {"matchLabels": {"app": "gemini-studio"}}}],
            "ports": [{"port": 3002}],
        }
    generation = docs["NetworkPolicy", "gemini-generation"]["spec"]
    assert generation["ingress"] == [
        {
            "from": [{"podSelector": {"matchLabels": {"app": "gemini-studio"}}}],
            "ports": [{"port": 3004}],
        }
    ]


@pytest.mark.parametrize("flag", ("migration", "compact", "megaCmd", "syncEnabled", "expose"))
def test_portable_render_rejects_active_legacy_modes(flag):
    options = portable_values()
    options[flag] = True
    with pytest.raises(subprocess.CalledProcessError):
        render(**options)


@pytest.mark.parametrize("problem", ("missing", "public", "duplicate", "source"))
def test_portable_render_rejects_unpinned_or_incomplete_release(problem):
    options = portable_values()
    release = options["portableRelease"]
    if problem == "missing":
        del release["images"]["generation"]
    elif problem == "public":
        release["images"]["generation"] = "public.example/generator:latest"
    elif problem == "duplicate":
        release["images"]["generation"] = release["images"]["web"]
    else:
        release["sourceRevision"] = "main"
    with pytest.raises(subprocess.CalledProcessError):
        render(**options)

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
    assert {"name": "tmp", "mountPath": "/tmp"} in monitor["containers"][0]["volumeMounts"]
    assert {"name": "tmp", "emptyDir": {"sizeLimit": "64Mi"}} in monitor["volumes"]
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
    assert [v["secret"]["secretName"] for v in monitor["volumes"] if "secret" in v] == ["gemini-recovery-monitor"]
    sync = docs["Deployment", "gemini-sync"]["spec"]["template"]["spec"]
    assert {v["secret"]["secretName"] for v in sync["volumes"] if "secret" in v} == {
        "gemini-remote", "gemini-backup-writer"
    }
    for pod, name, root in (
        (monitor, "gemini-recovery-monitor", "/recovery-identity"),
        (sync, "gemini-backup-writer", "/backup-identity"),
    ):
        env = {entry["name"]: entry for entry in pod["containers"][0]["env"]}
        assert env["STUDIO_BACKUP_BUCKET"]["valueFrom"]["secretKeyRef"] == {"name": name, "key": "bucket"}
        assert env["STUDIO_BACKUP_AWS_CONFIG"]["value"] == f"{root}/config"
        assert env["STUDIO_BACKUP_AWS_REGION"]["value"] == "us-east-1"
    assert "STUDIO_BACKUP_AWS_CONFIG" not in str(web)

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


def test_backup_status_scrape_exists_only_with_full_backup():
    options = dict(enabled=True, migration=False, compact=True, syncEnabled=True)
    disabled = render(**options)
    docs = render(**options, fullBackup={
        "enabled": True,
        "recipient": "age1" + "a" * 58,
        "maxBytes": "10485760",
        "sourceRevision": "1" * 40,
        "infrastructureRevision": "2" * 40,
        "configRevision": "3" * 64,
    })
    metrics = {"name": "metrics", "port": 9101, "targetPort": 3001}
    scraper = {
        "from": [{
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "monitoring"}},
            "podSelector": {"matchLabels": {"app": "prometheus"}},
        }],
        "ports": [{"port": 3001, "protocol": "TCP"}],
    }
    for kind, field, entry in (("Service", "ports", metrics), ("NetworkPolicy", "ingress", scraper)):
        key = kind, "gemini-studio"
        assert docs[key]["spec"][field] == disabled[key]["spec"][field] + [entry]


def test_monitoring_opens_the_studio_scrape_only_with_full_backup():
    module = runpy.run_path(str(ROOT / "kubernetes/platform/main/monitoring/render.py"))
    states = {}
    for enabled in (False, True):
        items = module["render"](full_backup=enabled)["items"]
        states[enabled] = {(o["kind"], o["metadata"]["name"]): o for o in items}
    off, on = states[False], states[True]
    policy = "NetworkPolicy", "gemini-studio-backup-metrics-egress"
    assert on.keys() - off.keys() == {policy}
    assert on[policy]["spec"]["podSelector"] == {"matchLabels": {"app": "prometheus"}}
    assert on[policy]["spec"]["egress"] == [{
        "to": [{
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "homelab-services"}},
            "podSelector": {"matchLabels": {"app": "gemini-studio"}},
        }],
        "ports": [{"protocol": "TCP", "port": 3001}],
    }]
    assert {key for key in off if on[key] != off[key]} == {
        ("ConfigMap", "prometheus"), ("ClusterRole", "main-node-metrics")
    }
    config = ("ConfigMap", "prometheus")
    jobs = {
        state: {job["job_name"]: job for job in yaml.safe_load(
            docs[config]["data"]["prometheus.yml"])["scrape_configs"]}
        for state, docs in states.items()
    }
    assert jobs[True].keys() - jobs[False].keys() == {"gemini-studio-backup"}
    assert jobs[True]["gemini-studio-backup"]["kubernetes_sd_configs"][0]["selectors"] == [
        {"role": "service", "field": "metadata.name=gemini-studio"}
    ]
    role = "ClusterRole", "main-node-metrics"
    assert on[role]["rules"][-1] == {
        "apiGroups": [""], "resources": ["services"], "verbs": ["list", "watch"],
        "resourceNames": ["gemini-backup-monitor", "gemini-portable-backup", "retained-queue-metrics",
                          "gemini-studio"],
    }
    # The committed manifests follow the committed Gemini values.
    assert module["full_backup_enabled"]() is yaml.safe_load(VALUES.read_text())["fullBackup"]["enabled"]


def test_portable_storage_credentials_are_scoped_to_the_consuming_pods():
    docs = render(**portable_values())
    allowed = {
        "gemini-studio": {"gemini-studio-database", "gemini-active-objects"},
        "gemini-generation": {
            "gemini-generation-database",
            "gemini-generation-active-objects",
        },
        "gemini-sync-owner": {
            "gemini-sync-owner-database",
            "gemini-portable-archive",
            "gemini-portable-mega",
        },
    }
    for name, expected in allowed.items():
        pod = docs["Deployment", name]["spec"]["template"]["spec"]
        secrets = {
            volume["secret"]["secretName"]
            for volume in pod["volumes"]
            if "secret" in volume
        }
        assert secrets == expected
        env = {entry["name"]: entry for entry in pod["containers"][0]["env"]}
        assert env["STUDIO_DATABASE_URL"]["valueFrom"]["secretKeyRef"] == {
            "name": f"{name}-database",
            "key": "url",
        }
        assert {
            mount["name"]
            for mount in pod["containers"][0]["volumeMounts"]
            if mount.get("readOnly") is True
        } >= {volume["name"] for volume in pod["volumes"] if "secret" in volume}
        credentials = env["AWS_CONFIG_FILE"]["value"]
        assert credentials == ("/archive/config" if name == "gemini-sync-owner" else "/objects/config")
        assert all("recovery" not in secret and "migration" not in secret for secret in secrets)


def test_portable_generation_and_mega_identity_boundaries():
    docs = render(**portable_values())
    deployments = ("gemini-studio", "gemini-generation", "gemini-sync-owner")
    pods = {
        name: docs["Deployment", name]["spec"]["template"]["spec"]
        for name in deployments
    }

    def environment(name):
        return {entry["name"]: entry for entry in pods[name]["containers"][0]["env"]}

    def volumes(name):
        return {volume["name"]: volume for volume in pods[name]["volumes"]}

    generation = volumes("gemini-generation")["identity"]["projected"]["sources"]
    token, config = generation
    assert token["serviceAccountToken"] == {
        "audience": "gemini-generation", "expirationSeconds": 3600, "path": "token",
    }
    assert config["configMap"] == {
        "name": "gemini-generation-federation",
        "items": [{"key": "adc.json", "path": "adc.json"}],
    }
    assert all("identity" not in volumes(name) for name in ("gemini-studio", "gemini-sync-owner"))

    remote = pods["gemini-sync-owner"]
    assert volumes("gemini-sync-owner")["mega-session"]["secret"] == {
        "secretName": "gemini-portable-mega", "defaultMode": 288,
        "items": [{"key": "session", "path": "session"}],
    }
    assert volumes("gemini-sync-owner")["archive"]["secret"]["secretName"] == "gemini-portable-archive"
    assert environment("gemini-sync-owner")["AWS_CONFIG_FILE"]["value"] == "/archive/config"
    assert environment("gemini-sync-owner")["HOME"]["value"] == "/tmp/mega"
    assert "gemini-remote" not in str(remote)
    for name in ("gemini-sync-owner", "gemini-studio"):
        assert environment(name)["SYNC_TOKEN"]["valueFrom"]["secretKeyRef"] == {
            "name": "gemini-portable-transfer", "key": "token",
        }
    container = remote["containers"][0]
    assert container["command"] == ["node", "--import", "tsx", "--input-type=module", "-e"]
    assert container["args"][0].strip() == (CHART / "start-portable-remote.js").read_text().strip()
    assert container["args"][1:] == ["/archive/config", "/archive/cert.pem", "/archive/key.pem", "/remote/session"]
    assert all(
        "gemini-portable-mega" not in str(obj) and "gemini-portable-archive" not in str(obj)
        for (kind, name), obj in docs.items()
        if (kind, name) != ("Deployment", "gemini-sync-owner")
    )

    assert [int(environment(name)["STUDIO_DATABASE_POOL_SIZE"]["value"]) for name in deployments] == [2, 1, 1]
    jobs = docs["ConfigMap", "gemini-background-jobs"]["data"]
    assert all(
        all(key not in template for key in ("STUDIO_DATABASE_URL", "gemini-generation-federation", "gemini-portable-transfer"))
        for template in jobs.values()
    )


def test_protected_headroom_is_opt_in_on_portable_interactive_roles_only():
    marker = {
        "key": "homelab.tfdraw.dev/interactive-headroom",
        "operator": "Equal",
        "value": "true",
        "effect": "NoSchedule",
    }
    for enabled in (False, True):
        docs = render(**portable_values(), interactiveHeadroom=enabled)
        pods = {
            name: docs["Deployment", name]["spec"]["template"]["spec"]
            for name in ("gemini-studio", "gemini-generation", "gemini-sync-owner")
        }
        for name in ("gemini-studio", "gemini-generation"):
            assert pods[name].get("tolerations", []) == ([marker] if enabled else [])
        assert not pods["gemini-sync-owner"].get("tolerations")
        jobs = docs["ConfigMap", "gemini-background-jobs"]["data"]
        for role in ("compression", "sync"):
            for extension in ("yaml", "json"):
                pod = yaml.safe_load(jobs[f"{role}.{extension}"])["spec"]["template"]["spec"]
                assert not pod.get("tolerations")
    with pytest.raises(subprocess.CalledProcessError):
        render(enabled=True, interactiveHeadroom=True)


def test_activation_has_no_pending_release_values():
    # Holds the activation branch back until a published private build fills these.
    pending = [line for line in VALUES.read_text().splitlines()
               if "PENDING_NEW_STUDIO_RELEASE" in line and not line.startswith("#")]
    assert not pending, "Fill the values with scripts/gemini-fullbackup-fill.py:\n" + "\n".join(pending)


def test_reviewed_incremental_activation_pins_configuration_and_monitor_identity():
    values = yaml.safe_load(VALUES.read_text())
    backup = values["fullBackup"]
    if values.get("portable"):
        # The chart refuses the legacy backup here; its monitor is checked below.
        assert backup["enabled"] is False and backup["incremental"] is False
        assert ("Deployment", "gemini-backup-monitor") not in render_values(values)
        return
    assert backup["enabled"] is True and backup["incremental"] is True
    assert backup["maxBytes"] == "1700000000"
    assert backup["sourceRevision"] == values["sourceRevision"]
    docs = render_values(values)
    revision = backup.pop("configRevision")
    canonical = json.dumps(values, sort_keys=True, separators=(",", ":")).encode("utf-8")
    assert hashlib.sha256(canonical).hexdigest() == revision
    config = json.loads(docs["ConfigMap", "gemini-full-backup"]["data"]["recovery-config.json"])
    assert config == {
        "source_revision": backup["sourceRevision"],
        "infrastructure_revision": backup["infrastructureRevision"],
        "config_revision": revision,
    }
    assert_backup_monitor(docs)


def test_legacy_incremental_backup_monitor_identity():
    assert_backup_monitor(render_values(legacy_values(fullBackup=FULL_BACKUP)))


def assert_backup_monitor(docs):
    monitor = docs["Deployment", "gemini-backup-monitor"]["spec"]
    assert monitor["replicas"] == 1 and monitor["strategy"]["type"] == "Recreate"
    pod = monitor["template"]["spec"]
    assert pod["nodeSelector"] == {"node-role.kubernetes.io/control-plane": ""}
    assert pod["automountServiceAccountToken"] is False
    assert pod["volumes"] == [{
        "name": "identity",
        "secret": {"secretName": "gemini-recovery-monitor", "defaultMode": 0o440},
    }, {"name": "tmp", "emptyDir": {"sizeLimit": "64Mi"}}]
    policy = docs["NetworkPolicy", "gemini-backup-monitor"]["spec"]
    assert policy["ingress"] == [{
        "from": [{
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "monitoring"}},
            "podSelector": {"matchLabels": {"app": "prometheus"}},
        }],
        "ports": [{"port": 8080, "protocol": "TCP"}],
    }]
    assert [port["port"] for rule in policy["egress"] for port in rule["ports"]] == [53, 53, 443]


def test_portable_backup_is_disabled_by_default_and_changes_no_studio_object():
    base = render(**portable_values())
    assert not any("portable-backup" in name for _, name in base)
    enabled = render(**portable_values(), portableBackup={
        "enabled": True,
        "image": "ghcr.io/tusharsariya/gemini-studio@sha256:" + "a" * 64,
        "recipient": "age1" + "q" * 58,
    })
    added = {key for key in enabled if key not in base}
    assert added == {
        (kind, "gemini-portable-backup")
        for kind in ("Deployment", "Service", "NetworkPolicy")
    } | {("PersistentVolumeClaim", "gemini-portable-backup-ledger")}
    assert {key: enabled[key] for key in base} == base

    pod = enabled["Deployment", "gemini-portable-backup"]["spec"]["template"]["spec"]
    # It runs on the always-on node, so it never needs a worker to wake.
    assert pod["nodeSelector"] == {"node-role.kubernetes.io/control-plane": ""}
    assert not pod["automountServiceAccountToken"]
    assert pod["securityContext"]["fsGroupChangePolicy"] == "OnRootMismatch"
    assert "kueue" not in str(enabled["Deployment", "gemini-portable-backup"])
    assert "gemini-portable-backup" not in str([enabled[key] for key in base])
    claim = enabled["PersistentVolumeClaim", "gemini-portable-backup-ledger"]
    assert claim["metadata"]["annotations"]["argocd.argoproj.io/sync-options"] == "Prune=false,Delete=false"


@pytest.mark.parametrize("change", (
    {"image": "ghcr.io/tusharsariya/gemini-studio:latest"},
    {"recipient": ""},
))
def test_portable_backup_rejects_unpinned_or_unkeyed_releases(change):
    backup = {
        "enabled": True,
        "image": "ghcr.io/tusharsariya/gemini-studio@sha256:" + "a" * 64,
        "recipient": "age1" + "q" * 58,
    }
    with pytest.raises(subprocess.CalledProcessError):
        render(**portable_values(), portableBackup={**backup, **change})
    with pytest.raises(subprocess.CalledProcessError):
        render(enabled=True, portableBackup=backup)
