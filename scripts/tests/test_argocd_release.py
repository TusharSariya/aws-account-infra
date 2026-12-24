"""Exercise rendered releases and fail-closed transfer and sync gates without credentials."""

import importlib.util
import json
import shutil
import sys
import time
from pathlib import Path

import pytest
import yaml

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import argocd_release as ar
import chat_cutover as cut
from test_gemini_studio import legacy_gemini  # noqa: F401

spec = importlib.util.spec_from_file_location("apps", SCRIPTS / "homelab-apps.py")
apps = importlib.util.module_from_spec(spec)
spec.loader.exec_module(apps)
SHA = "a" * 40
SPLIT = ("--set", "groupedAdmission=false,interactiveHeadroom=false")


@pytest.fixture
def split_chat(monkeypatch):
    """Render the split portable layout that a grouped Chat release rolls back to."""
    run = ar.run

    def render(*args, **kwargs):
        if args[:2] == ("helm", "template"):
            args += SPLIT
        return run(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(ar, "run", render)
        return ar.render("llm-chat")


def test_reviewed_chat_release_is_grouped_at_interactive_priority():
    docs = ar.render("llm-chat")
    assert cut.portable(docs) and cut.grouped(docs["Deployment", "open-webui"])
    pod = docs["Deployment", "open-webui"]["spec"]["template"]["spec"]
    assert pod["tolerations"] == [
        {
            "key": "homelab.tfdraw.dev/interactive-headroom",
            "operator": "Equal",
            "value": "true",
            "effect": "NoSchedule",
        }
    ]


@pytest.mark.usefixtures("legacy_gemini")
def test_project_scope_and_adoption():
    projects = list(yaml.safe_load_all((ar.ARGO / "projects.yaml").read_text()))
    project = projects[-1]["spec"]
    assert all(not p["spec"]["sourceRepos"] for p in projects[:-1])
    assert not project["clusterResourceWhitelist"]
    allowed = {rule["kind"] for rule in project["namespaceResourceWhitelist"]}
    combined = set()
    for unit in ar.UNITS:
        docs = ar.render(unit)
        assert not set(docs) & combined
        combined.update(docs)
        app = ar.application(unit, SHA)
        assert not app["metadata"].get("finalizers")
        source = app["spec"]["source"]
        assert source["targetRevision"] == SHA
        assert source["repoURL"] in project["sourceRepos"]
        assert app["metadata"]["name"] == source["helm"]["releaseName"]
        assert app["spec"]["destination"] in project["destinations"]
        assert app["spec"]["syncPolicy"] == {
            "syncOptions": [
                "RespectIgnoreDifferences=true",
                "FailOnSharedResource=true",
                "Prune=false",
                "Delete=false",
            ]
        }
        ignored = app["spec"]["ignoreDifferences"]
        assert all(
            i["group"] == "apps"
            and i["namespace"] == ar.NS
            and i["kind"] == "Deployment"
            and i["jsonPointers"] == ["/spec/replicas"]
            for i in ignored
        )
        assert {i["name"] for i in ignored} == {
            name for kind, name in docs if kind == "Deployment" and name != ar.BACKUP_MONITOR
        }
    assert len([n for k, n in combined if k == "Deployment" and n != ar.BACKUP_MONITOR]) == 5
    assert allowed == {k for k, n in combined}
    for obj in yaml.safe_load_all((ar.ARGO / "destination.yaml").read_text()):
        if obj["kind"] == "Role":
            assert obj["metadata"]["namespace"] == ar.NS
            for rule in obj["rules"]:
                assert not set(rule["verbs"]) & {"create", "delete", "*"}
                assert not set(rule["resources"]) & {
                    "secrets",
                    "persistentvolumes",
                    "*",
                }
                if "patch" in rule["verbs"]:
                    assert rule["resourceNames"]


def test_handoffs_are_serial_and_nondestructive(tmp_path, monkeypatch):
    monkeypatch.setattr(apps, "TF", tmp_path)
    shutil.copytree(ar.TF / "transfers", tmp_path / "transfers")
    for unit in ar.UNITS:
        (tmp_path / (unit + ".tf")).write_text("active")

    def transfer(unit):
        name = unit + ".tf"
        shutil.copyfile(tmp_path / "transfers" / (name + ".tmpl"), tmp_path / name)

    def plan(*changes):
        return {
            "resource_changes": [
                {"address": name, "change": {"actions": [action]}}
                for name, action in [
                    *((a, "no-op") for a in apps.ADDRESSES - {ar.UNITS["llm-chat"]}),
                    *changes,
                ]
            ]
        }

    gemini, chat = ar.UNITS.values()
    with pytest.raises(ValueError):
        apps.guard_plan(plan((gemini, "forget"), (chat, "no-op")))
    transfer("llm-chat")
    with pytest.raises(ValueError):
        apps.guard_plan(plan((gemini, "no-op"), (chat, "forget")))
    (tmp_path / "llm-chat.tf").write_text("active")
    transfer("gemini")
    apps.guard_plan(plan((gemini, "forget"), (chat, "no-op")))
    apps.guard_plan(plan((chat, "no-op")))
    for change in [(gemini, "delete"), (gemini, "create"), (chat, "forget")]:
        with pytest.raises(ValueError):
            apps.guard_plan(plan(change, (chat, "no-op")))
    with pytest.raises(ValueError):
        apps.guard_plan(plan((gemini, "forget"), (chat, "update")))
    transfer("llm-chat")
    with pytest.raises(ValueError):
        apps.guard_plan(plan((gemini, "forget"), (chat, "forget")))
    apps.guard_plan(plan((chat, "forget")))
    apps.guard_plan(plan())


def test_backup_bound_to_state_storage_and_pods():
    receipt = {
        "time": time.time(),
        "unit": "gemini",
        "data": "a" * 64,
        "state": ar.hashlib.sha256(b"state").hexdigest(),
        "snapshot": {"id": 1},
    }
    ar.check_backup(receipt, "gemini", b"state", {"id": 1})
    for args in [
        ("llm-chat", b"state", {"id": 1}),
        ("gemini", b"new", {"id": 1}),
        ("gemini", b"state", {"id": 2}),
    ]:
        with pytest.raises(ValueError):
            ar.check_backup(receipt, *args)
    receipt["time"] -= 86401
    with pytest.raises(ValueError):
        ar.check_backup(receipt, "gemini", b"state", {"id": 1})


def test_explicit_sync_checks_revision_and_identities(monkeypatch):
    desired = ar.application("gemini", SHA)
    observed = {
        "status": {
            "sync": {"status": "Synced", "revision": SHA},
            "health": {"status": "Healthy"},
            "operationState": {"phase": "Succeeded", "syncResult": {"revision": SHA}},
        }
    }
    assert ar.healthy(observed, SHA)
    assert not ar.healthy(observed, "b" * 40)
    assert not ar.healthy(dict(observed, operation={"sync": {}}), SHA)
    calls = []

    def api(token, name, payload=None):
        calls.append(payload)
        return desired

    monkeypatch.setattr(ar, "api", api)
    monkeypatch.setattr(ar, "kube", lambda *a, **k: observed)
    identity = {"storage": {"uid": "original"}, "pods": ["old"]}
    monkeypatch.setattr(ar, "snapshot", lambda *a, **k: identity)
    ar.finish([("gemini", desired, True, identity)], "test")
    assert calls[-1]["revision"] == SHA and calls[-1]["prune"] is False
    assert not {"force", "replace", "strategy"} & calls[-1].keys()
    with pytest.raises(ValueError):
        ar.finish([("gemini", desired, True, dict(identity, pods=["new"]))], "test")


@pytest.mark.usefixtures("legacy_gemini")
def test_live_release_uses_service_host_even_when_portable_chat_moves(monkeypatch):
    monkeypatch.setattr(ar.cutover, "owner", lambda _: "talos-worker-01")
    assert ar.release_worker(portable=True) == "talos-worker-01"
    assert ar.release_worker(portable=False) == "talos-worker-02"
    for (kind, name), resource in ar.render("gemini").items():
        if kind == "Deployment":
            selector = resource["spec"]["template"]["spec"]["nodeSelector"]
            if name == ar.BACKUP_MONITOR:
                assert selector == {"node-role.kubernetes.io/control-plane": ""}
            else:
                assert selector["kubernetes.io/hostname"] == ar.release_worker(False)


def test_release_paths_do_not_cross_ownership():
    assert ar.changed("gemini", ["charts/homelab-gemini-studio/templates/studio.yaml"])
    assert ar.changed(
        "llm-chat", ["config/environments/kubernetes/homelab/llm-chat-values.yaml"]
    )
    assert not ar.changed(
        "llm-chat", ["config/environments/kubernetes/homelab/gemini-values.yaml"]
    )
    assert not ar.changed("gemini", ["charts/homelab-postgres/templates/network.yaml"])


def test_release_ref_requires_trusted_current_approval_and_protection(
    monkeypatch, tmp_path
):
    import json

    head = "b" * 40
    pr = {
        "number": 9,
        "base": {"ref": "main", "repo": {"full_name": ar.REPO}},
        "state": "open",
        "draft": False,
        "head": {"repo": {"full_name": ar.REPO}, "sha": head},
        "merge_commit_sha": SHA,
        "labels": [{"name": "apply"}],
    }
    event = tmp_path / "event.json"
    owner = ar.REPO.split("/")[0]
    payload = {
        "pull_request": pr,
        "sender": {"login": owner},
        "action": "labeled",
        "label": {"name": "apply"},
    }
    event.write_text(json.dumps(payload))
    monkeypatch.setenv("GITHUB_ACTOR", owner)
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    review = {
        "user": {"login": "reviewer"},
        "author_association": "COLLABORATOR",
        "state": "APPROVED",
        "commit_id": head,
    }
    rule = {
        "conditions": {
            "ref_name": {"include": ["refs/tags/homelab-release-*"], "exclude": []}
        },
        "rules": [{"type": "update"}, {"type": "deletion"}],
        "bypass_actors": [],
    }
    fixture = {
        "pulls/9": pr,
        "pulls/9/reviews?per_page=100": [review],
        "environments/prod": {"name": "prod"},
        "rulesets": [{"target": "tag", "enforcement": "active", "id": 1}],
        "rulesets/1": rule,
        "git/matching-refs/tags/homelab-release-" + SHA: [],
        "git/ref/tags/homelab-release-" + SHA: {"object": {"sha": SHA}},
    }
    writes = []

    def fake(token, endpoint, *args):
        if endpoint == "git/refs":
            writes.append(args)
            return {}
        return fixture[endpoint]

    monkeypatch.setattr(ar, "github", fake)
    for obj, key, value in [
        (pr, "labels", []),
        (pr, "merge_commit_sha", head),
        (pr["base"], "ref", "other"),
        (review, "state", "CHANGES_REQUESTED"),
        (review, "state", "DISMISSED"),
        (rule, "bypass_actors", [{}]),
        (fixture, "rulesets", []),
        (fixture["environments/prod"], "name", "test"),
    ]:
        with monkeypatch.context() as ctx:
            ctx.setitem(obj, key, value)
            with pytest.raises(ValueError):
                ar.retain("token", SHA)
    for bad in [
        {"sender": {"login": "untrusted"}},
        {"action": "synchronize"},
        {"label": {"name": "test"}},
    ]:
        event.write_text(json.dumps(payload | bad))
        with pytest.raises(ValueError):
            ar.retain("token", SHA)
    event.write_text(json.dumps(payload))
    fixture["pulls/9/reviews?per_page=100"] = []
    assert not writes
    ar.retain("token", SHA)
    assert writes == [
        ("-f", "ref=refs/tags/homelab-release-" + SHA, "-f", "sha=" + SHA)
    ]


def test_dashboard_policy_rejects_overlapping_destinations():
    import runpy

    dashboard = runpy.run_path(str(ar.ARGO.parent / "dashboard.py"))
    expected = dashboard["fragment"]("owner@example.org", "other@example.org")
    verify = dashboard["verify"]
    verify(expected, expected)
    single = dashboard["fragment"]("owner@example.org")
    verify(
        dict(
            single,
            grants=single["grants"]
            + [
                {
                    "src": ["*"],
                    "dst": ["autogroup:member", "10.0.0.231/32", "tag:k8s"],
                    "ip": ["*"],
                }
            ],
        ),
        single,
    )
    assert {
        t["src"] for t in single["tests"] if "tag:argocd:443" in t.get("deny", [])
    } == {"tag:k8s", "tag:github-ci", "tag:k8s-operator"}
    for dst in [
        "*",
        "tag:argocd",
        "tag:argocd:443",
        "100.64.0.0/10",
        "autogroup:tagged",
    ]:
        with pytest.raises(ValueError):
            verify(dict(expected, acls=[{"src": ["*"], "dst": [dst]}]), expected)
    with pytest.raises(ValueError):
        verify(dict(expected, tagOwners={}), expected)


def test_surge_gate_counts_proxy_and_rejects_reduced_two_cpu_node(monkeypatch):
    import json
    import runpy

    capacity = runpy.run_path(str(ar.ARGO.parent / "argocd_capacity.py"))
    alloc = {"cpu": "2", "memory": "4065564Ki"}
    node = {
        "spec": {},
        "status": {
            "allocatable": alloc,
            "conditions": [{"type": "Ready", "status": "True"}],
        },
    }
    pod = {
        "metadata": {"namespace": "kube-system"},
        "status": {"phase": "Running"},
        "spec": {
            "containers": [
                {"resources": {"requests": {"cpu": "1185m", "memory": "2796Mi"}}}
            ]
        },
    }
    monkeypatch.setattr(
        ar.subprocess,
        "check_output",
        lambda cmd: json.dumps(node if "node" in cmd else {"items": [pod]}),
    )
    with pytest.raises(SystemExit, match="surge"):
        capacity["headroom"](["kubectl"])
    alloc.update(cpu="3", memory="4480Mi")
    capacity["headroom"](["kubectl"])


@pytest.mark.usefixtures("legacy_gemini")
def test_first_adoption_checks_hold_placement_backup_and_token_before_retention(
    tmp_path, monkeypatch
):
    import json

    (tmp_path / "power-hold.json").write_text(
        json.dumps({"name": "ci-hold", "uid": "lease-1", "hosts": "secondary"})
    )
    for key, value in {
        "GITHUB_ACTIONS": "true",
        "GITHUB_REPOSITORY": ar.REPO,
        "GITHUB_SHA": SHA,
        "GITHUB_RUN_ID": "12",
    }.items():
        monkeypatch.setenv(key, value)
    lease = {
        "metadata": {
            "uid": "lease-1",
            "labels": {"homelab.tfdraw.dev/power-hold": "true"},
            "annotations": {"homelab.tfdraw.dev/hosts": "secondary"},
        },
        "spec": {"holderIdentity": "github-12"},
    }
    pods = [
        {
            "metadata": {"labels": {"app.kubernetes.io/name": "argocd-" + component}},
            "spec": {"nodeName": "talos-cp-01"},
            "status": {"conditions": [{"type": "Ready", "status": "True"}]},
        }
        for component in ("application-controller", "redis", "repo-server", "server")
    ]

    def fake_kube(action, kind, *args, **kwargs):
        assert kwargs["ns"] in {"homelab-platform", "argocd"}
        if action == "apply":
            assert kind == "--dry-run=server"
            return kwargs["obj"]
        return {
            "lease": lease,
            "pods": {"items": pods},
            "applications.argoproj.io": None,
        }[kind]

    monkeypatch.setattr(ar, "kube", fake_kube)
    monkeypatch.setattr(ar, "transferred", lambda: ["gemini"])
    monkeypatch.setattr(
        ar, "run", lambda *args: SHA.encode() if args[0] == "git" else b"state"
    )
    monkeypatch.setattr(ar, "snapshot", lambda *args: {"storage": {}})
    monkeypatch.setattr(ar, "api", lambda token: {"loggedIn": True, "username": token})
    saved = []
    monkeypatch.setattr(ar, "retain", lambda token, sha: saved.append(sha))
    summary = [{"resource": ar.UNITS["gemini"], "actions": ["forget"]}]
    credentials = {
        "HOMELAB_RELEASE_TOKEN": "test",
        "ARGOCD_AUTH_TOKEN": "dashboard",
        "ARGOCD_BACKUP_RECEIPT": json.dumps(
            {
                "unit": "gemini",
                "time": time.time(),
                "state": ar.hashlib.sha256(b"state").hexdigest(),
                "data": "b" * 64,
                "snapshot": {"storage": {}},
            }
        ),
    }
    with pytest.raises(ValueError, match="identity"):
        ar.prepare(tmp_path, summary, credentials)
    credentials["ARGOCD_AUTH_TOKEN"] = "release-ci"
    lease["metadata"]["uid"] = "stale"
    with pytest.raises(ValueError, match="hold"):
        ar.prepare(tmp_path, summary, credentials)
    lease["metadata"]["uid"] = "lease-1"
    pods[0]["spec"]["nodeName"] = "talos-worker-01"
    with pytest.raises(ValueError, match="placement"):
        ar.prepare(tmp_path, summary, credentials)
    pods[0]["spec"]["nodeName"] = "talos-cp-01"
    assert not saved
    assert ar.prepare(tmp_path, summary, credentials)[0][0] == "gemini"
    assert saved == [SHA]


def test_portable_chat_preview_retains_rollback_without_mounting_it(split_chat):
    import subprocess

    unit = "llm-chat"
    source = ar.application(unit, SHA)["spec"]["source"]
    chart = ar.ROOT / source["path"]
    values = chart / source["helm"]["valueFiles"][0]
    legacy = ar.documents(
        subprocess.check_output(
            [
                "helm",
                "template",
                "homelab-llm-chat",
                str(chart),
                "-n",
                ar.NS,
                "-f",
                str(values),
                *SPLIT,
                "--set",
                "portable=false",
            ]
        )
    )
    preview = split_chat
    assert set(preview) == set(legacy)
    for key in preview:
        if key[0] != "Deployment" and key != ("NetworkPolicy", "open-webui"):
            assert preview[key] == legacy[key]
    for name in ("open-webui", "litellm"):
        spec = preview["Deployment", name]["spec"]
        assert spec["replicas"] == 1 and spec["strategy"]["type"] == "Recreate"
        pod = spec["template"]["spec"]
        assert pod["nodeSelector"] == {
            "homelab.tfdraw.dev/stateless-compute": "true",
            "homelab.tfdraw.dev/llm-chat-owner": "true",
        }
        assert "affinity" not in pod
        assert not any("persistentVolumeClaim" in v for v in pod["volumes"])
        (c,) = pod["containers"]
        assert "envFrom" not in c
        env = {v["name"]: v for v in c["env"]}
        if name == "litellm":
            assert "llm-chat-storage" not in str(pod)
            assert "WEBUI_SECRET_KEY" not in env
            continue
        assert (
            env["WEBUI_SECRET_KEY"]["valueFrom"]["secretKeyRef"]["name"]
            == "llm-chat-secrets"
        )
        assert (
            "sslmode=verify-full&sslrootcert=/identity/ca.crt"
            in env["DATABASE_URL"]["value"]
        )
        assert env["STORAGE_PROVIDER"]["value"] == "s3"
        assert env["VECTOR_DB"]["value"] == "pgvector"
        assert env["PGVECTOR_CREATE_EXTENSION"]["value"] == "false"
        assert not any(k.startswith("AWS_ACCESS") for k in env)
        init = next(c for c in pod["initContainers"] if c["name"] == "install-helper")
        assert init["image"] == c["image"]
        assert {v["name"] for v in init["volumeMounts"]} == {"tools"}
        compile(init["args"][0], "install_helper.py", "exec")
        assert "credential_process" in init["args"][0]
        (secret,) = [v["secret"] for v in pod["volumes"] if "secret" in v]
        assert {item["key"] for item in secret["items"]} == {
            "tls.key",
            "tls.crt",
            "ca.crt",
        }


def test_portable_embeddings_use_only_the_verified_image_cache():
    pod = ar.render("llm-chat")["Deployment", "open-webui"]["spec"]["template"]["spec"]
    seed = next(c for c in pod["initContainers"] if c["name"] == "seed-embedding-cache")
    app = next(c for c in pod["containers"] if c["name"] == "open-webui")
    (cache,) = [v for v in pod["volumes"] if v["name"] == "embedding-cache"]
    path = "/opt/offline-embeddings"
    assert seed["image"] == app["image"]
    assert (
        seed["args"][0]
        == (ar.ROOT / "charts/homelab-llm-chat/seed_embedding_cache.py").read_text()
    )
    assert seed["args"][1] == path
    assert "env" not in seed and "envFrom" not in seed
    assert seed["securityContext"]["runAsNonRoot"]
    assert seed["securityContext"]["readOnlyRootFilesystem"]
    assert seed["volumeMounts"] == [{"name": "embedding-cache", "mountPath": path}]
    assert {"name": "embedding-cache", "mountPath": path, "readOnly": True} in app[
        "volumeMounts"
    ]
    assert cache["emptyDir"]["sizeLimit"] == "128Mi"
    assert app["resources"]["requests"]["memory"] == "1152Mi"
    env = {item["name"]: item.get("value") for item in app["env"]}
    assert env["OFFLINE_MODE"] == "true"
    assert env["HF_HUB_OFFLINE"] == env["TRANSFORMERS_OFFLINE"] == "1"
    assert env["SENTENCE_TRANSFORMERS_HOME"] == path
    assert env["RAG_EMBEDDING_ENGINE"] == ""
    assert env["RAG_EMBEDDING_MODEL"] == "sentence-transformers/all-MiniLM-L6-v2"
    assert (
        env["RAG_EMBEDDING_MODEL_AUTO_UPDATE"]
        == env["RAG_EMBEDDING_MODEL_TRUST_REMOTE_CODE"]
        == "false"
    )


def test_chat_migration_pod_isolation(split_chat):
    from copy import deepcopy

    import chat_cutover as cut

    docs = split_chat
    assert cut.portable(docs)
    original = deepcopy(docs)
    for mode in ("transfer", "probe"):
        policy, pod = cut.worker(docs, "check", mode)
        assert docs == original
        assert not policy["spec"]["ingress"]
        assert policy["spec"]["podSelector"]["matchLabels"] == pod["metadata"]["labels"]
        assert all(
            "podSelector" not in peer
            for rule in policy["spec"]["egress"]
            for peer in rule["to"]
        )
        spec = pod["spec"]
        assert (
            spec["restartPolicy"] == "Never"
            and not spec["automountServiceAccountToken"]
        )
        (c,) = spec["containers"]
        compile(c["args"][0], "worker", "exec")
        assert "OPENAI_API_KEY" not in str(c["env"])
        assert "envFrom" not in c
        volumes = {v["name"]: v for v in spec["volumes"]}
        assert next(m for m in c["volumeMounts"] if m["name"] == "data")["readOnly"]
        if mode == "transfer":
            assert spec["nodeSelector"]["kubernetes.io/hostname"] == cut.SOURCE
            assert volumes["data"]["persistentVolumeClaim"] == {
                "claimName": cut.CLAIM,
                "readOnly": True,
            }
        else:
            assert spec["nodeSelector"]["kubernetes.io/hostname"] == cut.TARGET
            assert "persistentVolumeClaim" not in volumes["data"]
            assert "WEBUI_SECRET_KEY" not in str(c["env"])


@pytest.mark.parametrize("change", ["selector", "mount", "database", "replica"])
def test_refuse_unsafe_chat_rollout(change):
    import chat_cutover as cut

    docs = ar.render("llm-chat")
    spec = docs["Deployment", "open-webui"]["spec"]
    pod = spec["template"]["spec"]
    if change == "selector":
        pod["nodeSelector"] = {"homelab.tfdraw.dev/worker-role": "primary"}
    if change == "mount":
        pod["volumes"].append({"persistentVolumeClaim": {"claimName": "original"}})
    if change == "database":
        next(e for e in pod["containers"][0]["env"] if e["name"] == "DATABASE_URL")[
            "value"
        ] = "unsafe"
    if change == "replica":
        spec["replicas"] = 2
    with pytest.raises(ValueError):
        cut.portable(docs)


def test_frozen_receipt_requires_no_traffic_and_stopped_sources():
    import chat_cutover as cut

    annotations = dict(
        head=SHA,
        at=str(time.time()),
        gateway="gateway",
        claim="claim",
        storage="storage",
        litellm="litellm",
        **{"open-webui": "open-webui"},
    )
    receipt = {
        "immutable": True,
        "metadata": {"annotations": annotations, "uid": "receipt"},
    }
    endpoints, pods = [], []

    def kube(action, kind, name, *args):
        assert action == "get"
        if kind == "service":
            return {"metadata": {"uid": "gateway"}, "spec": {"selector": cut.FENCE}}
        if kind == "endpointslices":
            return {"items": [{"endpoints": endpoints}]}
        if kind == "secret":
            return receipt if name == cut.RECEIPT else {"metadata": {"uid": "storage"}}
        if kind == "pvc":
            return {"metadata": {"uid": "claim"}, "spec": {"volumeName": cut.VOLUME}}
        if kind == "deployment":
            return {"metadata": {"uid": name}, "spec": {"replicas": 0}}
        assert kind == "pods"
        return {"items": pods}

    assert cut.frozen(kube, SHA) == "receipt"
    with pytest.raises(ValueError):
        cut.frozen(kube, "b" * 40)
    for items in (pods, endpoints):
        items.append({})
        with pytest.raises(ValueError):
            cut.frozen(kube, SHA)
        items.clear()
    annotations["at"] = str(time.time() - 3601)
    with pytest.raises(ValueError):
        cut.frozen(kube, SHA)


def test_reject_ambiguous_owner():
    import chat_cutover as cut

    nodes = [
        {
            "metadata": {"name": n, "labels": dict(cut.SELECTOR)},
            "spec": {},
            "status": {"conditions": [{"type": "Ready", "status": "True"}]},
        }
        for n in (cut.SOURCE, cut.TARGET)
    ]

    def kube(*args):
        return {"items": nodes}

    with pytest.raises(ValueError):
        cut.owner(kube)
    nodes.pop(0)
    assert cut.owner(kube) == cut.TARGET
    nodes[0]["spec"]["unschedulable"] = True
    with pytest.raises(ValueError):
        cut.owner(kube)


def test_live_placement_respects_argo_ownership(monkeypatch, tmp_path):
    import runpy

    path = ar.ARGO.parent / "placement"
    monkeypatch.syspath_prepend(str(path))
    entry = runpy.run_path(str(path / "reconcile.py"))
    assert entry["ROOT"] == ar.ROOT
    original = entry["plan"].DEPLOYMENTS
    managed = entry["managed"](original, ar.TF)
    assert managed["homelab-services"] == set()
    assert original["homelab-services"] == {"litellm", "open-webui"}
    assert all(managed[k] == v for k, v in original.items() if k != "homelab-services")
    shutil.copytree(ar.TF / "transfers", tmp_path / "transfers")
    (tmp_path / "llm-chat.tf").write_text("pre-adoption")
    assert entry["managed"](original, tmp_path) == original


def test_grouped_chat_can_render_but_cannot_run_the_storage_importer(monkeypatch):
    run = ar.run

    def render(*args, **kwargs):
        if args[:2] == ("helm", "template"):
            args += ("--set", "groupedAdmission=true")
        return run(*args, **kwargs)

    monkeypatch.setattr(ar, "run", render)
    docs = ar.render("llm-chat")
    assert cut.portable(docs)
    assert cut.grouped(docs["Deployment", "open-webui"])
    with pytest.raises(ValueError, match="Invalid transfer mode"):
        cut.worker(docs, "private-rehearsal", "transfer")
    pointers = ar.application("llm-chat", SHA, grouped=True)["spec"][
        "ignoreDifferences"
    ]
    assert pointers[0]["jsonPointers"] == [
        "/spec/replicas",
        "/spec/template/spec/nodeSelector/kubernetes.io~1hostname",
    ]
    assert pointers[1]["jsonPointers"] == ["/spec/replicas"]


@pytest.fixture
def parked_chat():
    from datetime import datetime, timezone

    token = cut.PARKED_PREFIX + "reviewed"
    deployed = {
        n: {
            "metadata": {"uid": n, "generation": 2, "resourceVersion": "15"},
            "spec": {
                "replicas": 0,
                "template": {"spec": {"nodeSelector": {**cut.SELECTOR}}},
            },
            "status": {"observedGeneration": 2},
        }
        for n in cut.NAMES
    }
    objects = {
        ("get", "service", cut.GATEWAY): {
            "metadata": {"uid": "service"},
            "spec": {"selector": cut.FENCE.copy()},
        },
        ("get", "lease", cut.GATEWAY): {
            "metadata": {
                "uid": "lease",
                "annotations": {
                    cut.DRAIN: token,
                    cut.PARKED_ACK: token,
                    cut.STARTUP_ACK: token,
                    "homelab.tfdraw.dev/active": "0",
                },
            },
            "spec": {
                "renewTime": datetime.now(timezone.utc).isoformat(),
                "holderIdentity": "gateway-pod",
            },
        },
        ("get", "pods", "-l", "app=" + cut.GATEWAY): {
            "items": [
                {
                    "metadata": {"uid": "gateway-pod"},
                    "status": {"conditions": [{"type": "Ready", "status": "True"}]},
                }
            ]
        },
        ("get", "endpointslices", "-l", "kubernetes.io/service-name=" + cut.GATEWAY): {
            "items": []
        },
        ("get", "workloads.kueue.x-k8s.io"): {"items": []},
        **{("get", "deployment", n): dep for n, dep in deployed.items()},
        **{("get", "pods", "-l", "app=" + n): {"items": []} for n in cut.NAMES},
    }
    return deployed, objects


def test_parked_chat_requires_both_acknowledgements_and_quota_cleanup(parked_chat):
    deployed, objects = parked_chat
    assert cut.parked(lambda *a: objects[a], deployed)["deployments"] == {
        name: name for name in cut.NAMES
    }
    annotations = objects["get", "lease", cut.GATEWAY]["metadata"]["annotations"]
    token = annotations.pop(cut.PARKED_ACK)
    with pytest.raises(ValueError, match="acknowledged maintenance fence"):
        cut.parked(lambda *a: objects[a], deployed)
    annotations[cut.PARKED_ACK] = token
    objects["get", "workloads.kueue.x-k8s.io"]["items"] = [
        {
            "metadata": {
                "ownerReferences": [{"kind": "Pod", "name": "open-webui-old"}]
            },
        }
    ]
    with pytest.raises(ValueError, match="quota cleanup"):
        cut.parked(lambda *a: objects[a], deployed)


def test_parked_chat_ignores_only_finished_gateway_pods(parked_chat):
    deployed, objects = parked_chat
    pods = objects["get", "pods", "-l", "app=" + cut.GATEWAY]["items"]
    pods[0]["status"]["phase"] = "Running"
    # A control-plane restart leaves the previous Pods Succeeded or Failed.
    pods[:0] = [
        {"metadata": {"uid": phase}, "status": {"phase": phase, "conditions": []}}
        for phase in ("Succeeded", "Failed")
    ]
    assert cut.parked(lambda *a: objects[a], deployed)
    pods[0]["status"]["phase"] = "Running"
    with pytest.raises(ValueError, match="acknowledged maintenance fence"):
        cut.parked(lambda *a: objects[a], deployed)


def test_rollback_clears_only_parked_runtime_hostname(parked_chat):
    deployed, objects = parked_chat
    evidence = cut.parked(lambda *a: objects[a], deployed)
    selector = deployed["open-webui"]["spec"]["template"]["spec"]["nodeSelector"]
    selector[cut.HOSTNAME] = cut.TARGET
    patches = []

    def kube(*args):
        if args[0] == "patch":
            patches.append(json.loads(args[-1]))
            return None
        return objects[args]

    cut.clear_parked_pin(kube, evidence)
    assert patches[0][:-1] == [
        {"op": "test", "path": "/metadata/uid", "value": "open-webui"},
        {"op": "test", "path": "/metadata/resourceVersion", "value": "15"},
        {"op": "test", "path": "/spec/replicas", "value": 0},
        {"op": "test", "path": patches[0][-1]["path"], "value": cut.TARGET},
    ]
    assert patches[0][-1] == {
        "op": "remove",
        "path": "/spec/template/spec/nodeSelector/kubernetes.io~1hostname",
    }
    deployed["open-webui"]["spec"]["replicas"] = 1
    with pytest.raises(ValueError, match="fully parked"):
        cut.clear_parked_pin(kube, evidence)
    assert len(patches) == 1


@pytest.mark.parametrize("grouped", [True, False])
def test_protected_parked_release_keeps_fence_and_checks_storage(monkeypatch, grouped):
    desired = ar.application("llm-chat", SHA, grouped=grouped)
    before = {
        "parked": {"token": "parked:reviewed"},
        "grouped": grouped,
        "live_grouped": not grouped,
        "storage": {"claim": ["old", "retained"]},
        "chat_credentials": {"llm-chat-storage": ["storage", "4"]},
    }
    calls = []

    def snapshot(unit, adopting, after=False, *, parked_release=False):
        assert (unit, adopting) == ("llm-chat", False)
        calls.append(("snapshot", after, parked_release))
        return before | ({"live_grouped": grouped} if after else {})

    monkeypatch.setattr(ar, "snapshot", snapshot)
    monkeypatch.setattr(ar, "healthy", lambda app, sha: sha == SHA)
    monkeypatch.setattr(ar, "kube", lambda *a, **kw: calls.append((a[0],)) or {})
    monkeypatch.setattr(
        ar, "api", lambda *a, **kw: {"spec": desired["spec"], "metadata": {}}
    )
    monkeypatch.setattr(
        cut, "clear_parked_pin", lambda *a: calls.append(("clear_pin",))
    )
    monkeypatch.setattr(
        cut, "activate", lambda *a: pytest.fail("Parked releases leave ingress closed")
    )
    monkeypatch.setattr(
        cut, "migrate", lambda *a: pytest.fail("Parked releases never import storage")
    )
    ar.finish([("llm-chat", desired, False, before)], "token")
    expected = [("snapshot", False, False)]
    if not grouped:
        expected.append(("clear_pin",))
    assert calls == expected + [("apply",), ("get",), ("snapshot", True, True)]


@pytest.mark.parametrize("grouped", [True, False])
def test_snapshot_checks_real_parked_chart_inventory(monkeypatch, parked_chat, split_chat, grouped):
    from copy import deepcopy

    _, objects = parked_chat
    run = ar.run
    split = split_chat
    if grouped:
        monkeypatch.setattr(
            ar,
            "run",
            lambda *args, **kw: run(*args, "--set", "groupedAdmission=true", **kw),
        )
        desired = ar.render("llm-chat")
    else:
        desired = split

    # Before activation and after rollback the live layout is split, but the
    # operator has parked both writers under the same fenced Lease.
    live = deepcopy(split)
    for (kind, name), obj in live.items():
        meta = obj["metadata"]
        group = obj["apiVersion"].split("/")[0] if "/" in obj["apiVersion"] else ""
        meta.update(
            uid=name,
            generation=2,
            resourceVersion="42",
            annotations=meta.get("annotations", {})
            | {
                ar.TRACKING: f"homelab-llm-chat:{group}/{kind}:{ar.NS}/{name}",
                "meta.helm.sh/release-name": "homelab-llm-chat",
                "meta.helm.sh/release-namespace": ar.NS,
            },
        )
        if kind == "Deployment":
            obj["spec"]["replicas"] = 0
            obj["status"] = {"observedGeneration": 2}
        if kind == "PersistentVolumeClaim":
            obj["spec"]["volumeName"] = cut.RETAINED_COPY
            obj["status"] = {"phase": "Bound"}
        objects["get", kind, name] = obj
        objects["get", kind.lower(), name] = obj

    objects["get", "pv", cut.RETAINED_COPY] = {
        "metadata": {"uid": "retained-volume"},
        "spec": {
            "storageClassName": "worker-local-retain",
            "persistentVolumeReclaimPolicy": "Retain",
            "claimRef": {"uid": cut.CLAIM, "namespace": ar.NS, "name": cut.CLAIM},
            "nodeAffinity": {
                "required": {
                    "nodeSelectorTerms": [
                        {
                            "matchExpressions": [
                                {
                                    "key": "kubernetes.io/hostname",
                                    "operator": "In",
                                    "values": [cut.TARGET],
                                }
                            ]
                        }
                    ]
                }
            },
        },
        "status": {"phase": "Bound"},
    }
    objects["get", "pvc", cut.CLAIM] = live["PersistentVolumeClaim", cut.CLAIM]
    objects["get", "pv", cut.VOLUME] = {
        "metadata": {"uid": "original-volume"},
        "spec": {
            "persistentVolumeReclaimPolicy": "Retain",
            "claimRef": {
                "uid": "released-claim",
                "namespace": ar.NS,
                "name": cut.CLAIM,
            },
        },
        "status": {"phase": "Released"},
    }
    for name, keys in {
        "llm-chat-secrets": ["WEBUI_SECRET_KEY", "LITELLM_MASTER_KEY"],
        "llm-chat-storage": ["password", "tls.crt", "tls.key", "ca.crt"],
    }.items():
        objects["get", "secret", name] = {
            "metadata": {"uid": name, "resourceVersion": "42"},
            "data": dict.fromkeys(keys, "fixture"),
        }

    def kube(*args, obj=None, **kw):
        return live["PersistentVolumeClaim", cut.CLAIM] if obj else objects[args]

    policy_checks = []
    monkeypatch.setattr(ar, "render", lambda unit: desired)
    monkeypatch.setattr(
        ar, "run", lambda *args: yaml.safe_dump_all(split.values()).encode()
    )
    monkeypatch.setattr(ar, "kube", kube)
    monkeypatch.setattr(cut, "grouped_policy", lambda k: policy_checks.append(k))
    evidence = ar.snapshot(
        "llm-chat", False, after=not grouped, parked_release=not grouped
    )
    assert evidence["grouped"] == grouped
    assert evidence["storage"][cut.CLAIM] == [
        cut.CLAIM,
        cut.RETAINED_COPY,
        "retained-volume",
    ]
    assert evidence["storage"]["chat_retained_binding"] == [
        cut.CLAIM,
        "retained-volume",
        "original-volume",
    ]
    assert evidence["parked"]["deployments"] == dict(zip(cut.NAMES, cut.NAMES))
    assert len(policy_checks) == int(grouped)

    # The deployment preflight exempts a serving grouped Pod; Chat itself still parks.
    objects["get", "lease", cut.GATEWAY]["metadata"]["annotations"].pop(cut.DRAIN)
    with pytest.raises(ValueError, match="maintenance fence"):
        ar.snapshot("llm-chat", False, after=not grouped, parked_release=not grouped)


def test_staged_studio_policy_and_destination_are_isolated():
    from copy import deepcopy

    staged = ar.application("gemini", SHA, portable_studio=True)
    legacy = ar.application("gemini", SHA)
    assert staged["metadata"]["name"] == legacy["metadata"]["name"]
    ar.studio.verify_policy(legacy, staged)
    for mutation in ("broad-ignore", "new-app", "prune"):
        changed = deepcopy(staged)
        if mutation == "broad-ignore":
            changed["spec"]["ignoreDifferences"][0]["jsonPointers"].append(
                "/spec/template/spec"
            )
        elif mutation == "new-app":
            changed["metadata"]["name"] += "-copies"
        else:
            changed["spec"]["syncPolicy"]["syncOptions"].remove("Prune=false")
        with pytest.raises(ValueError):
            ar.studio.verify_policy(legacy, changed)
    use = "destination-gemini-portable.yaml"
    active = ar.ARGO / "destination.yaml"
    kustomization = ar.ARGO / "kustomization.yaml"
    assert use not in active.read_text() and use not in kustomization.read_text()
    role, binding = ar.yaml.safe_load_all((ar.ARGO / use).read_text())
    assert role["metadata"]["namespace"] == ar.NS
    assert binding["roleRef"]["name"] == role["metadata"]["name"]
    assert binding["subjects"] == [
        {
            "kind": "ServiceAccount",
            "name": "argocd-application-controller",
            "namespace": "argocd",
        }
    ]
    assert all(r["verbs"] == ["patch"] for r in role["rules"])
    assert {
        resource: set(rule["resourceNames"])
        for rule in role["rules"]
        for resource in rule["resources"]
    } == {
        "deployments": {"gemini-generation", "gemini-sync-owner"},
        "configmaps": {"gemini-background-jobs"},
        "services": {"gemini-generation", "gemini-sync-owner"},
        "serviceaccounts": {"gemini-sync-owner"},
        "networkpolicies": {"gemini-generation", "gemini-sync-owner"},
    }


@pytest.mark.usefixtures("legacy_gemini")
def test_studio_preview_matches_private_build_and_validates_render(
    tmp_path, monkeypatch
):
    import json

    from test_gemini_studio import portable_values

    values = portable_values()
    revision = values["portableRelease"]["sourceRevision"]
    paths = [tmp_path / name for name in ("values.json", "artifacts.json")]
    valuesfile, artifactsfile = paths
    valuesfile.write_text(json.dumps(values))
    artifacts = {
        "version": 1,
        "sourceRepository": "TusharSariya/googleCloudAgentPlatformStudio",
        "sourceRef": "refs/heads/homelab/kubernetes",
        "sourceRevision": revision,
        "runId": 123,
        "runAttempt": 1,
        "workflow": ".github/workflows/homelab.yml",
        "image": "ghcr.io/tusharsariya/gemini-studio",
        "anonymousPullDenied": True,
        "roles": {
            name: {
                "indexDigest": image.split("@")[1],
                "manifestDigest": "sha256:" + "a" * 64,
                "configDigest": "sha256:" + "b" * 64,
                "provenanceDigest": "sha256:" + "c" * 64,
            }
            for name, image in values["portableRelease"]["images"].items()
        },
    }
    native_run = ar.run

    def mocked_run(*args):
        if args[0] == "git":
            return (
                f"160000 commit {revision}\tapps/platform/gemini-studio\n".encode()
                if args[3] == "ls-tree"
                else SHA.encode()
            )
        return native_run(*args)

    monkeypatch.setattr(ar, "run", mocked_run)
    artifactsfile.write_text(json.dumps(artifacts))
    ar.preview_studio(*paths)
    for fault in (
        "source",
        "ref",
        "workflow",
        "denial",
        "role",
        "digest",
        "provenance",
    ):
        from copy import deepcopy

        bad = deepcopy(artifacts)
        if fault == "source":
            bad["sourceRevision"] = "e" * 40
        elif fault == "ref":
            bad["sourceRef"] = "refs/heads/unreviewed"
        elif fault == "workflow":
            bad["workflow"] = ".github/workflows/test.yml"
        elif fault == "denial":
            bad["anonymousPullDenied"] = False
        elif fault == "role":
            del bad["roles"]["generation"]
        elif fault == "digest":
            bad["roles"]["generation"]["indexDigest"] = "sha256:" + "f" * 64
        else:
            del bad["roles"]["generation"]["provenanceDigest"]
        artifactsfile.write_text(json.dumps(bad))
        with pytest.raises(ValueError):
            ar.preview_studio(*paths)

    docs = ar.render_source(ar.application("gemini", SHA)["spec"]["source"], valuesfile)
    docs["Deployment", "gemini-generation"]["spec"]["template"]["spec"].pop(
        "serviceAccountName"
    )
    with pytest.raises(ValueError, match="identity"):
        ar.studio.verify_render(docs, values)


def test_portable_studio_is_refused_by_existing_live_apply(tmp_path, monkeypatch):
    values = tmp_path / "gemini.yaml"
    values.write_text("portable: true\n")
    monkeypatch.setattr(ar, "transferred", lambda: ["gemini"])
    monkeypatch.setattr(ar, "gemini_values", lambda: values)

    def no_live_calls(*args, **kwargs):
        pytest.fail("The portable gate must fail before Kubernetes or GitHub access")

    monkeypatch.setattr(ar, "kube", no_live_calls)
    monkeypatch.setattr(ar, "github", no_live_calls)
    with pytest.raises(ValueError, match="protected cutover"):
        ar.prepare(tmp_path, [], {})


def test_portable_studio_requires_current_exact_no_op_plan():
    studio = ar.studio
    plan_file = b"binary plan fixture"
    plan = {
        "format_version": "1.2",
        "terraform_version": "1.11.5",
        "configuration": {},
        "planned_values": {},
        "errored": False,
        "resource_changes": [
            {"change": {"actions": ["no-op"]}},
        ],
    }
    review = {
        "head": SHA,
        "reviewedAt": 100,
        "planSha256": ar.hashlib.sha256(plan_file).hexdigest(),
    }
    studio.verify_plan(SHA, review, plan_file, plan, now=200)
    for head, saved, rendered, now in (
        ("b" * 40, plan_file, plan, 200),
        (SHA, b"different plan", plan, 200),
        (SHA, plan_file, plan, 3701),
        (SHA, plan_file, plan | {"complete": False}, 200),
        (SHA, plan_file, plan | {"applyable": True}, 200),
        (SHA, plan_file, plan | {"deferred_changes": [{}]}, 200),
        (SHA, plan_file, plan | {"terraform_version": "unknown"}, 200),
        (
            SHA,
            plan_file,
            plan | {"resource_drift": [{"change": {"actions": ["update"]}}]},
            200,
        ),
        (
            SHA,
            plan_file,
            plan | {"output_changes": {"output": {"actions": ["update"]}}},
            200,
        ),
    ):
        with pytest.raises(ValueError):
            studio.verify_plan(head, review, saved, rendered, now=now)


def test_portable_studio_rejects_partial_freeze_and_checks_rollback_bindings():
    from copy import deepcopy

    studio = ar.studio
    legacy = {name: {"spec": {"replicas": 0}} for name in studio.LEGACY}
    claims, volumes = {}, {}
    for i, name in enumerate(sorted(studio.CLAIMS)):
        pv_name = f"pv-{i}"
        claims[name] = {
            "metadata": {
                "name": name,
                "uid": f"claim-{i}",
                "annotations": {
                    "helm.sh/resource-policy": "keep",
                    "argocd.argoproj.io/sync-options": "Prune=false,Delete=false",
                },
            },
            "spec": {"volumeName": pv_name, "storageClassName": "worker-local-retain"},
            "status": {"phase": "Bound"},
        }
        volumes[pv_name] = {
            "metadata": {"name": pv_name, "uid": f"volume-{i}"},
            "spec": {
                "storageClassName": "worker-local-retain",
                "persistentVolumeReclaimPolicy": "Retain",
                "claimRef": {"name": name, "uid": f"claim-{i}", "namespace": ar.NS},
            },
            "status": {"phase": "Bound"},
        }
    before = studio.verify_frozen(legacy, [], [], claims, volumes)
    assert set(before) == studio.CLAIMS
    with_monitor = legacy | {studio.BACKUP_MONITOR: {"spec": {"replicas": 0}}}
    assert studio.verify_frozen(with_monitor, [], [], claims, volumes, full_backup=True) == before
    with pytest.raises(ValueError, match="writers"):
        studio.verify_frozen(with_monitor, [], [], claims, volumes)
    with pytest.raises(ValueError, match="writers"):
        studio.verify_frozen(legacy, [], [], claims, volumes, full_backup=True)
    with_monitor[studio.BACKUP_MONITOR]["spec"]["replicas"] = 1
    with pytest.raises(ValueError, match="writers"):
        studio.verify_frozen(with_monitor, [], [], claims, volumes, full_backup=True)
    assert (
        studio.verify_frozen(legacy, [], [], deepcopy(claims), deepcopy(volumes))
        == before
    )
    with pytest.raises(ValueError, match="writers"):
        studio.verify_frozen(legacy, [{}], [], claims, volumes)
    with pytest.raises(ValueError, match="endpoints"):
        studio.verify_frozen(legacy, [], [{}], claims, volumes)
    legacy["gemini-sync"]["spec"]["replicas"] = 1
    with pytest.raises(ValueError, match="writers"):
        studio.verify_frozen(legacy, [], [], claims, volumes)
    legacy["gemini-sync"]["spec"]["replicas"] = 0
    volumes["pv-0"]["spec"]["persistentVolumeReclaimPolicy"] = "Delete"
    with pytest.raises(ValueError, match="unsafe"):
        studio.verify_frozen(legacy, [], [], claims, volumes)


def render_disabled_studio(tmp_path, monkeypatch):
    original = yaml.safe_load(ar.gemini_values().read_text())
    original["fullBackup"] = {"enabled": False, "incremental": False}
    path = tmp_path / "disabled-gemini.yaml"
    path.write_text(yaml.safe_dump(original))
    with monkeypatch.context() as overrides:
        overrides.setattr(ar, "gemini_values", lambda: path)
        return ar.render("gemini")


@pytest.mark.usefixtures("legacy_gemini")
def test_full_backup_render_extends_only_legacy_inventory(tmp_path, monkeypatch):
    from copy import deepcopy

    baseline = render_disabled_studio(tmp_path, monkeypatch)
    values = yaml.safe_load(ar.gemini_values().read_text())
    values["fullBackup"] = dict(
        enabled=True,
        recipient="age1" + "a" * 58,
        maxBytes="1073741824",
        sourceRevision="a" * 40,
        infrastructureRevision="b" * 40,
        configRevision="c" * 40,
    )
    path = tmp_path / "gemini.yaml"
    path.write_text(yaml.safe_dump(values))
    monkeypatch.setattr(ar, "gemini_values", lambda: path)
    rendered = ar.render("gemini")
    assert set(rendered) - set(baseline) == set(ar.BACKUP_RESOURCES)
    assert rendered["Deployment", ar.BACKUP_MONITOR]["spec"]["replicas"] == 1

    altered = deepcopy(rendered)
    altered["Deployment", ar.BACKUP_MONITOR]["spec"]["template"]["spec"][
        "nodeSelector"
    ] = {"kubernetes.io/hostname": "talos-worker-02"}
    monkeypatch.setattr(ar, "render_source", lambda *args: altered)
    with pytest.raises(ValueError, match="Unsafe backup monitor placement"):
        ar.render("gemini")
    del altered["Service", ar.BACKUP_MONITOR]
    with pytest.raises(ValueError, match="Unexpected or missing"):
        ar.render("gemini")


def test_backup_bootstrap_checks_all_missing_resources_before_creating(monkeypatch):
    docs = {
        key: {"kind": key[0], "metadata": {"name": key[1]}, "spec": {"replicas": 1}}
        for key in ar.BACKUP_RESOURCES
    }
    monkeypatch.setattr(ar, "render", lambda unit: docs)
    calls = []

    def kube(action, *args, obj=None):
        if action == "create":
            calls.append((args, obj))
            return {"metadata": {"uid": obj["kind"] + "-uid"}}
        return None

    monkeypatch.setattr(ar, "kube", kube)
    before = {"backup_bootstrap": [list(key) for key in ar.BACKUP_RESOURCES]}
    assert ar.bootstrap_full_backup("gemini", before) == {key: key[0] + "-uid" for key in ar.BACKUP_RESOURCES}
    assert [obj["kind"] for _, obj in calls] == [
        kind for kind, _ in ar.BACKUP_RESOURCES
    ] * 2
    assert all("--dry-run=server" in args for args, _ in calls[:4])
    assert all("--dry-run=server" not in args for args, _ in calls[4:])
    assert calls[-1][1]["spec"]["replicas"] == 0
    assert docs["Deployment", ar.BACKUP_MONITOR]["spec"]["replicas"] == 1

    def collide(action, *args, obj=None):
        if action == "get" and args[0] == "Deployment":
            return docs["Deployment", ar.BACKUP_MONITOR]
        return kube(action, *args, obj=obj)

    calls.clear()
    monkeypatch.setattr(ar, "kube", collide)
    with pytest.raises(ValueError, match="identity appeared"):
        ar.bootstrap_full_backup("gemini", before)
    assert len(calls) == 3 and all("--dry-run=server" in args for args, _ in calls)


def test_full_backup_snapshot_requires_dedicated_credentials(monkeypatch):
    baseline = {
        ("ConfigMap", "gemini-legacy"): {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "gemini-legacy"},
        }
    }
    docs = {
        **baseline,
        **{
            key: {"kind": key[0], "metadata": {"name": key[1]}}
            for key in ar.BACKUP_RESOURCES
        },
    }
    monkeypatch.setattr(ar, "render", lambda unit: docs)
    monkeypatch.setattr(
        ar, "run", lambda *args: yaml.safe_dump_all(baseline.values()).encode()
    )
    secrets = {
        "gemini-ghcr": {".dockerconfigjson": "present"},
        "gemini-codec": {"token": "present"},
        "gemini-transfer": {"token": "present"},
        "gemini-remote": {"bucket": "present", "config": "present"},
    }
    live_baseline = {
        "metadata": {
            "annotations": {
                "meta.helm.sh/release-name": "homelab-gemini-studio",
                "meta.helm.sh/release-namespace": ar.NS,
                ar.TRACKING: f"homelab-gemini-studio:/ConfigMap:{ar.NS}/gemini-legacy",
            }
        }
    }

    def kube(action, kind, name, *args):
        assert action == "get"
        if kind == "secret":
            return {"data": secrets.get(name, {})}
        if name == "gemini-federation":
            return {"data": {"project": "present"}}
        if name == "gemini-legacy":
            return live_baseline
        return None

    monkeypatch.setattr(ar, "kube", kube)
    with pytest.raises(ValueError, match="Adopt legacy Studio"):
        ar.snapshot("gemini", True)
    with pytest.raises(ValueError, match="gemini-recovery-monitor"):
        ar.snapshot("gemini", False)
    for secret in ("gemini-recovery-monitor", "gemini-backup-writer"):
        secrets[secret] = dict.fromkeys(
            ("bucket", "config", "tls.crt", "tls.key"), "present"
        )
    assert {
        tuple(key) for key in ar.snapshot("gemini", False)["backup_bootstrap"]
    } == set(ar.BACKUP_RESOURCES)
    with pytest.raises(ValueError, match="Backup resource missing after"):
        ar.snapshot("gemini", False, after=True)


def test_full_backup_finish_refuses_bootstrap_without_a_fence(
    monkeypatch,
):
    desired = ar.application("gemini", SHA)
    before = {
        "storage": {},
        "backup_bootstrap": [list(key) for key in ar.BACKUP_RESOURCES],
    }
    calls = []

    def kube(action, *args, **kwargs):
        if action == "apply":
            calls.append("application")
        return {"status": {}}

    def api(token, name, payload=None):
        calls.append("sync" if payload else "auth")
        return desired

    monkeypatch.setattr(ar, "kube", kube)
    monkeypatch.setattr(ar, "api", api)
    monkeypatch.setattr(ar, "healthy", lambda *_: True)
    monkeypatch.setattr(
        ar,
        "snapshot",
        lambda *args, **kwargs: {"storage": {}} if kwargs.get("after") else before,
    )
    monkeypatch.setattr(
        ar, "bootstrap_full_backup", lambda *_: calls.append("bootstrap")
    )
    with pytest.raises(ValueError, match="closed Studio release fence"):
        ar.finish([("gemini", desired, False, before)], "test")
    assert calls == []


@pytest.mark.usefixtures("legacy_gemini")
def test_portable_bootstrap_inventory_and_parked_rollback_claim(tmp_path):
    from copy import deepcopy

    from test_gemini_studio import portable_values

    values = portable_values()
    path = tmp_path / "candidate.yaml"
    path.write_text(yaml.safe_dump(values))
    legacy = ar.render("gemini")
    candidate = ar.render_source(ar.application("gemini", SHA)["spec"]["source"], path)
    old, new = ar.studio.transition_inventory(legacy, candidate)
    assert ("PersistentVolumeClaim", "gemini-data") in old
    assert ("PersistentVolumeClaim", "gemini-catalog") in old
    assert ("Ingress", "gemini") in old
    assert ("ConfigMap", "gemini-background-jobs") in new
    assert not any(kind in {"Ingress", "PersistentVolumeClaim", "Secret"} for kind, _ in new)

    extras = deepcopy(candidate)
    extras["Secret", "unreviewed"] = {}
    with pytest.raises(ValueError, match="inventory"):
        ar.studio.transition_inventory(legacy, extras)
    extras = deepcopy(candidate)
    extras["Deployment", "gemini-generation"]["spec"]["replicas"] = 1
    with pytest.raises(ValueError, match="writer"):
        ar.studio.transition_inventory(legacy, extras)

    claim = deepcopy(legacy["PersistentVolumeClaim", "gemini-catalog"])
    claim["metadata"].update(uid="claim-1", resourceVersion="7")
    annotations = claim["metadata"]["annotations"]
    annotations[ar.TRACKING] = "homelab-gemini-studio:/PersistentVolumeClaim:homelab-services/gemini-catalog"
    gateway = {
        "metadata": {"name": "gemini-gateway", "namespace": ar.NS, "uid": "fixture-uid"},
        "spec": {"selector": dict(ar.studio.GATEWAY_FENCE)},
    }

    def patch_parking(obj, *, parked, endpoints=()):
        return ar.studio.parking_patch(
            obj, parked=parked, gateway=gateway, endpoints=endpoints,
        )

    with pytest.raises(ValueError, match="fenced"):
        patch_parking(claim, parked=True, endpoints=[{}])
    patch = patch_parking(claim, parked=True)
    assert patch[:2] == [
        {"op": "test", "path": "/metadata/uid", "value": "claim-1"},
        {"op": "test", "path": "/metadata/resourceVersion", "value": "7"},
    ]
    assert patch[-1] == {
        "op": "add",
        "path": "/metadata/annotations/argocd.argoproj.io~1compare-options",
        "value": "IgnoreExtraneous",
    }
    annotations[ar.studio.PARK_ANNOTATION] = ar.studio.PARK_VALUE
    assert patch_parking(claim, parked=True) == []
    assert patch_parking(claim, parked=False)[-1]["op"] == "remove"
    del annotations["helm.sh/resource-policy"]
    with pytest.raises(ValueError, match="unprotected"):
        patch_parking(claim, parked=False)

    deployment = deepcopy(legacy["Deployment", "gemini-studio"])
    deployment["metadata"].update(uid="deployment-1", resourceVersion="7")
    with pytest.raises(ValueError, match="stopped"):
        patch_parking(deployment, parked=True)


def test_portable_freeze_requires_explicit_gateway_fence():
    gateway = {
        "metadata": {"name": "gemini-gateway", "namespace": ar.NS, "uid": "fixture-uid"},
        "spec": {"selector": dict(ar.studio.GATEWAY_FENCE)},
    }
    ar.studio.verify_gateway_fence(gateway, [])
    with pytest.raises(ValueError, match="fenced"):
        ar.studio.verify_gateway_fence(gateway, [{}])
    gateway["spec"]["selector"] = {"app": "gemini-gateway"}
    with pytest.raises(ValueError, match="fenced"):
        ar.studio.verify_gateway_fence(gateway, [])


@pytest.mark.usefixtures("legacy_gemini")
def test_full_backup_portable_transition_holds_monitor_and_four_named_resources(tmp_path, monkeypatch):
    from test_gemini_studio import portable_values

    legacy_path = tmp_path / "legacy.yaml"
    legacy_values = yaml.safe_load(ar.gemini_values().read_text())
    legacy_values["fullBackup"] = {
        "enabled": True,
        "incremental": True,
        "recipient": "age1" + "a" * 58,
        "maxBytes": "1073741824",
        "sourceRevision": "a" * 40,
        "infrastructureRevision": "b" * 40,
        "configRevision": "c" * 64,
    }
    legacy_path.write_text(yaml.safe_dump(legacy_values))
    monkeypatch.setattr(ar, "gemini_values", lambda: legacy_path)
    legacy = ar.render("gemini")
    candidate_path = tmp_path / "candidate.yaml"
    candidate_path.write_text(yaml.safe_dump(portable_values()))
    candidate = ar.render_source(ar.application("gemini", SHA)["spec"]["source"], candidate_path)
    old, new = ar.studio.transition_inventory(legacy, candidate)
    assert set(old) == ar.studio.LEGACY_ONLY | set(ar.BACKUP_RESOURCES)
    assert set(new) == ar.studio.PORTABLE_ONLY
    del legacy["Service", ar.BACKUP_MONITOR]
    with pytest.raises(ValueError, match="inventory"):
        ar.studio.transition_inventory(legacy, candidate)
    normal = ar.application("gemini", SHA)
    rollback = ar.application("gemini", SHA, hold_backup_monitor=True)
    assert rollback["spec"]["ignoreDifferences"] == normal["spec"]["ignoreDifferences"] + [{
        "group": "apps", "kind": "Deployment", "namespace": ar.NS,
        "name": ar.BACKUP_MONITOR, "jsonPointers": ["/spec/replicas"],
    }]
    assert rollback["spec"]["syncPolicy"] == normal["spec"]["syncPolicy"]
    with pytest.raises(ValueError, match="legacy Studio rollback"):
        ar.application("gemini", SHA, portable_studio=True, hold_backup_monitor=True)


def test_full_backup_parking_adds_only_its_own_no_prune_hold():
    studio = ar.studio
    gateway = {
        "metadata": {"name": "gemini-gateway", "namespace": ar.NS, "uid": "gateway"},
        "spec": {"selector": studio.GATEWAY_FENCE},
    }
    tracking = f"homelab-gemini-studio:apps/Deployment:{ar.NS}/{ar.BACKUP_MONITOR}"
    monitor = {
        "apiVersion": "apps/v1", "kind": "Deployment",
        "metadata": {
            "name": ar.BACKUP_MONITOR, "namespace": ar.NS, "uid": "monitor",
            "resourceVersion": "1", "annotations": {ar.TRACKING: tracking},
        },
        "spec": {"replicas": 1},
    }

    def park(parked):
        return studio.parking_patch(monitor, parked=parked, gateway=gateway, endpoints=[])

    with pytest.raises(ValueError, match="stopped"):
        park(True)
    monitor["spec"]["replicas"] = 0
    patch = park(True)
    assert [operation["value"] for operation in patch[2:]] == [
        studio.PARK_VALUE, studio.NO_PRUNE_VALUE, "true",
    ]
    annotations = monitor["metadata"]["annotations"]
    annotations[studio.NO_PRUNE_ANNOTATION] = studio.NO_PRUNE_VALUE
    annotations[studio.PARK_ANNOTATION] = studio.PARK_VALUE
    assert park(True) == []
    assert len(park(False)) == 3
    annotations[studio.PARK_HOLD_MARKER] = "true"
    assert [operation["op"] for operation in park(False)] == [
        "test", "test", "remove", "remove", "remove",
    ]
    annotations[studio.NO_PRUNE_ANNOTATION] = "Prune=true"
    with pytest.raises(ValueError, match="retention"):
        park(True)


@pytest.fixture
def studio_gateway():
    import json
    from copy import deepcopy
    from datetime import datetime, timezone

    studio = ar.legacy_studio
    lease = {
        "metadata": {"name": studio.GATEWAY, "namespace": ar.NS, "uid": "lease", "resourceVersion": "3",
                     "annotations": {studio.DRAIN: ""}},
        "spec": {"holderIdentity": "gateway-pod", "leaseDurationSeconds": 30},
    }
    service = {
        "metadata": {"name": studio.GATEWAY, "namespace": ar.NS, "uid": "service", "resourceVersion": "4"},
        "spec": {"selector": deepcopy(studio.OPEN)},
    }
    pod = {
        "metadata": {"name": "gemini-gateway-fixture", "uid": "gateway-pod"},
        "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
    }
    patches = []
    settings = {"publish": True, "background": 0, "extra_pods": [], "endpoint_name": pod["metadata"]["name"]}

    def query(action, resource, *_args, **_kwargs):
        if action == "patch":
            obj = lease if resource == "lease" else service
            for patch in json.loads(_args[-1]):
                path = patch["path"][1:].split("/")
                target = obj
                for entry in path[:-1]:
                    target = target[entry.replace("~1", "/")]
                key = path[-1].replace("~1", "/")
                if patch["op"] == "test":
                    assert target[key] == patch["value"]
                else:
                    target[key] = patch["value"]
            obj["metadata"]["resourceVersion"] += "0"
            patches.append(resource)
            return deepcopy(obj)
        if resource == "lease":
            if settings["publish"]:
                at = datetime.now(timezone.utc).timestamp()
                lease["spec"]["renewTime"] = datetime.fromtimestamp(at, timezone.utc).isoformat()
                annotations = lease["metadata"]["annotations"]
                token = annotations.get(studio.DRAIN, "")
                annotations.update({
                    studio.ACK: token, studio.ACTIVE: "0", studio.STATUS: json.dumps({
                        "at": at, "drained": token if not settings["background"] else "", "runs": 0, "pending": 0,
                        "background": settings["background"],
                    }),
                })
            return deepcopy(lease)
        if resource == "service":
            return deepcopy(service)
        if resource == "pods":
            return {"items": deepcopy([pod, *settings["extra_pods"]])}
        assert resource == "endpointslices"
        expected = [] if service["spec"]["selector"] == studio.CLOSED else [{
            "conditions": {"ready": True},
            "targetRef": {"kind": "Pod", "namespace": ar.NS, "name": settings["endpoint_name"], "uid": "gateway-pod"},
        }]
        return {"items": [{"endpoints": expected}]}

    return query, lease, service, pod, patches, settings


def test_studio_release_owns_the_fence_and_restores_only_its_route(tmp_path, studio_gateway):
    query, lease, service, _pod, patches, _settings = studio_gateway
    studio = ar.legacy_studio
    fence = studio.begin(query, tmp_path / "receipt", "123", SHA)
    assert patches == ["lease", "service"]
    assert service["spec"]["selector"] == studio.CLOSED
    assert lease["metadata"]["annotations"][studio.DRAIN].startswith("parked:gemini-release:123:")
    studio.finish(query, fence)
    assert patches == ["lease", "service", "lease", "service"]
    assert service["spec"]["selector"] == studio.OPEN
    assert lease["metadata"]["annotations"][studio.DRAIN] == ""


@pytest.mark.parametrize("change", ["heartbeat", "owner", "drain", "selector", "same-version", "timeout"])
def test_studio_lease_claim_retries_only_rejected_cas(tmp_path, studio_gateway, capsys, change):
    query, lease, service, pod, patches, _settings = studio_gateway
    studio = ar.legacy_studio
    attempted = 0

    def patch_with_race(action, resource, *args):
        nonlocal attempted
        if (action, resource) == ("patch", "lease"):
            attempted += 1
            if attempted == 1:
                if change == "timeout":
                    raise TimeoutError("private diagnostic fixture")
                if change != "same-version":
                    lease["metadata"]["resourceVersion"] += "0"
                if change == "owner":
                    lease["spec"]["holderIdentity"] = pod["metadata"]["uid"] = "replacement"
                elif change == "drain":
                    lease["metadata"]["annotations"][studio.DRAIN] = "foreign-fence"
                elif change == "selector":
                    service["spec"]["selector"] = studio.CLOSED
                raise studio.LeaseVersionConflict("fixture CAS rejection")
        return query(action, resource, *args)

    if change == "heartbeat":
        studio.begin(patch_with_race, tmp_path / "receipt", "123", SHA)
        assert attempted == 2
        assert patches == ["lease", "service"]
    else:
        with pytest.raises(TimeoutError if change == "timeout" else ValueError):
            studio.begin(patch_with_race, tmp_path / "receipt", "123", SHA)
        assert attempted == 1
        assert not patches
        assert (tmp_path / "receipt").exists()
        assert capsys.readouterr().err.splitlines()[-1] == "Application release phase gateway-claim failed"


@pytest.mark.parametrize(("error", "classified"), [
    (b"The request is invalid: the server rejected our request due to an error in our request", True),
    (b"Error from server (BadRequest): testing value /metadata/resourceVersion failed: test failed", True),
    (b"Error from server (Conflict): the object has been modified; please apply your changes to the latest version and try again", True),
    (b"Error from server (BadRequest): testing value /metadata/uid failed: test failed", False),
    (b"Error from server (Forbidden): private diagnostic fixture", False),
    (b"transport timeout: private diagnostic fixture", False),
])
def test_studio_lease_cas_classifies_only_definite_api_rejection(monkeypatch, error, classified):
    monkeypatch.setattr(ar.subprocess, "run", lambda *args, **kwargs:
                        ar.subprocess.CompletedProcess(args, 1, stdout=b"", stderr=error))
    with pytest.raises(ValueError) as caught:
        ar.kube("patch", "lease", ar.legacy_studio.GATEWAY)
    assert isinstance(caught.value, ar.legacy_studio.LeaseVersionConflict) is classified
    assert "private diagnostic fixture" not in str(caught.value)


@pytest.mark.parametrize("change", ["heartbeat", "repeated-heartbeat", "owner", "drain"])
def test_studio_release_clears_its_fence_across_gateway_heartbeats(tmp_path, studio_gateway, change):
    query, lease, service, _pod, patches, _settings = studio_gateway
    studio = ar.legacy_studio
    fence = studio.begin(query, tmp_path / "receipt", "123", SHA)
    races = 3 if change == "repeated-heartbeat" else 1

    def racing(action, resource, *args):
        nonlocal races
        if (action, resource) == ("patch", "lease") and races:
            races -= 1
            # The renewal lands between the read and the write.
            lease["metadata"]["resourceVersion"] += "0"
            if change == "owner":
                lease["spec"]["holderIdentity"] = "replacement"
            elif change == "drain":
                lease["metadata"]["annotations"][studio.DRAIN] = "foreign-fence"
            raise studio.LeaseVersionConflict("fixture CAS rejection")
        return query(action, resource, *args)

    if change.endswith("heartbeat"):
        studio.finish(racing, fence)
        assert service["spec"]["selector"] == studio.OPEN
        assert lease["metadata"]["annotations"][studio.DRAIN] == ""
    else:
        with pytest.raises(ValueError, match="beyond its heartbeat"):
            studio.finish(racing, fence)
        assert patches == ["lease", "service"]
        assert service["spec"]["selector"] == studio.CLOSED


def test_studio_release_never_reopens_replaced_or_foreign_gateway(studio_gateway, tmp_path):
    query, lease, service, pod, patches, _settings = studio_gateway
    studio = ar.legacy_studio
    review = tmp_path / "receipt"
    lease["metadata"]["annotations"][studio.DRAIN] = "parked:another-operation"
    with pytest.raises(ValueError, match="already"):
        studio.begin(query, review, "123", SHA)
    assert not patches and not review.exists()
    lease["metadata"]["annotations"][studio.DRAIN] = ""
    fence = studio.begin(query, review, "123", SHA)
    pod["metadata"]["uid"] = lease["spec"]["holderIdentity"] = "replacement"
    with pytest.raises(ValueError, match="fence changed"):
        studio.finish(query, fence)
    assert patches == ["lease", "service"]
    assert service["spec"]["selector"] == studio.CLOSED
    assert lease["metadata"]["annotations"][studio.DRAIN] == fence["token"]


def test_studio_transport_ack_does_not_substitute_for_no_work(studio_gateway):
    import json

    query, _, _, _, _, settings = studio_gateway
    studio = ar.legacy_studio
    token = "parked:fixture"
    observed = query("get", "lease", studio.GATEWAY)
    annotations = observed["metadata"]["annotations"]
    annotations[studio.ACK] = token
    payload = json.loads(annotations[studio.STATUS])
    payload["drained"] = token
    current = time.time()
    assert not studio.drained(observed, token, current - 1, current)
    annotations[studio.STATUS] = json.dumps(payload)
    assert studio.drained(observed, token, current - 1, current)
    assert not studio.drained(observed, token, current + 1, current + 1)
    assert not studio.drained(observed, token, current - 1, current + 31)
    for key in ("runs", "pending", "background"):
        annotations[studio.STATUS] = json.dumps(payload | {key: 1})
        assert not studio.drained(observed, token, current - 1, current)
    annotations[studio.STATUS] = json.dumps(payload | {"background": False})
    assert not studio.drained(observed, token, current - 1, current)
    settings["publish"] = False


def test_failed_studio_recreate_sync_keeps_the_fence(monkeypatch, tmp_path):
    sha = "a" * 40
    previous = "b" * 40
    old = ar.application("gemini", previous)
    old["metadata"]["uid"] = "app-uid"
    desired = ar.application("gemini", sha)
    desired["metadata"]["uid"] = "app-uid"
    base = {"storage": {"gemini-catalog": ["claim", "pv", "volume"]}, "studio_roles": {}}
    before = base | {"studio_recreate": {
        "app_uid": "app-uid", "previous": previous, "hold": {},
        "run_id": "123", "receipt": tmp_path / "receipt", "retired_backup": {},
        "source_backup": False, "target_backup": True, "prior_backup": {},
        "prior_drift": (), "prior_pruning": False,
    }}
    calls = []

    def kube(action, *_args, **_kwargs):
        if action == "apply":
            calls.append("apply")
        return old

    def api(_token, _name, payload=None):
        if payload is not None:
            calls.append("sync")
            raise ValueError("Synthetic Argo sync error")
        return desired

    monkeypatch.setattr(ar, "kube", kube)
    monkeypatch.setattr(ar, "snapshot", lambda *_a: base)
    monkeypatch.setattr(ar, "api", api)
    monkeypatch.setattr(ar, "healthy", lambda *_a: True)
    monkeypatch.setattr(ar, "check_release_hold", lambda *_a: calls.append("hold"))
    monkeypatch.setattr(ar.legacy_studio, "verify_pods", lambda *_a: calls.append("pods"))
    monkeypatch.setattr(ar.legacy_studio, "begin", lambda *_a, **_k: calls.append("fence") or {"fixture": True})
    monkeypatch.setattr(ar.legacy_studio, "wait_drained", lambda *_a, **_k: calls.append("drained"))
    monkeypatch.setattr(ar.legacy_studio, "finish", lambda *_a: pytest.fail("Ambiguous sync must never clear the fence"))
    with pytest.raises(ValueError, match="Synthetic Argo sync error"):
        ar.finish([("gemini", desired, False, before)], "fixture-token")
    assert calls == ["hold", "pods", "fence", "apply", "hold", "drained", "sync"]


def test_studio_recreate_requires_exact_role_counts_and_sync_ownership():
    studio = ar.legacy_studio
    roles = {
        name: {
            "replicas": 2 if name == "gemini-compression" else 1,
            "strategy": "Recreate", "uid": name + "-deployment",
            "node": "service-host", "images": {name: "pinned-image"},
            "template": studio.template_fingerprint({"metadata": {"labels": {"app": name}}, "spec": {}}),
        }
        for name in studio.NAMES
    }
    problem = None

    def kube(_, resource, name_or_flag, label=None):
        name = label.split("=")[1] if label else name_or_flag
        if resource == "service":
            return {"spec": {"selector": {"app": name}}}
        uid = name + "-pod"
        if resource == "endpointslices":
            return {"items": [{"endpoints": [{
                "conditions": {"ready": True},
                "targetRef": {"kind": "Pod", "namespace": ar.NS, "name": uid, "uid": uid},
            }]}]}
        if resource == "replicasets":
            return {"items": [{"metadata": {
                "uid": name + "-replicaset",
                "ownerReferences": [{"controller": True, "kind": "Deployment", "uid": roles[name]["uid"]}],
            }, "spec": {"template": {"metadata": {"labels": {
                "app": ("old-template" if problem == "wrong template" else name),
                "pod-template-hash": "defaulted",
            }}, "spec": {}}}}]}
        assert resource == "pods"
        replica = {
            "metadata": {"name": uid, "uid": uid, "ownerReferences": [{
                "controller": True, "kind": "ReplicaSet",
                "uid": "orphan-replicaset" if name == "gemini-sync" and problem == "orphan" else name + "-replicaset",
            }]},
            "spec": {"nodeName": "service-host", "containers": [{"name": name, "image": "pinned-image"}]},
            "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
        }
        items = [replica] * (2 if name == "gemini-sync" and problem == "duplicate" else 1)
        if name == "gemini-compression" and problem != "missing compression":
            items.append({
                **replica,
                "metadata": {**replica["metadata"], "name": uid + "-second", "uid": uid + "-second"},
            })
        if name == "gemini-sync":
            items += [terminal_studio_pod("old-sync")]
        return {"items": items}

    studio.verify_pods(kube, roles)
    for problem in ("duplicate", "orphan", "missing compression", "wrong template"):
        with pytest.raises(ValueError, match="ownership"):
            studio.verify_pods(kube, roles)


def terminal_studio_pod(name):
    return {
        "metadata": {"name": name, "uid": name},
        "spec": {"containers": [{"name": "studio"}]},
        "status": {
            "phase": "Succeeded",
            "conditions": [{"type": "Ready", "status": "False"}],
            "containerStatuses": [{"name": "studio", "state": {"terminated": {"exitCode": 0}}}],
        },
    }


def test_studio_gateway_ignores_four_proven_terminal_pods(studio_gateway, tmp_path):
    query, lease, _, _, patches, settings = studio_gateway
    studio = ar.legacy_studio
    settings["extra_pods"] = [terminal_studio_pod(f"old-gateway-{i}") for i in range(4)]
    fence = studio.begin(query, tmp_path / "receipt", "123", SHA)
    assert fence["identity"]["owner"] == lease["spec"]["holderIdentity"]
    studio.finish(query, fence)
    assert patches == ["lease", "service", "lease", "service"]


@pytest.mark.parametrize("problem", ("running", "pending", "unknown", "conflicting-state", "missing-status", "unknown-container", "ready-unknown"))
def test_studio_gateway_refuses_extra_active_or_ambiguous_pods(studio_gateway, problem):
    query, _, _, _, patches, settings = studio_gateway
    ambiguous = terminal_studio_pod("ambiguous")
    status = ambiguous["status"]
    if problem in {"running", "pending", "unknown"}:
        status["phase"] = problem.title()
    elif problem == "conflicting-state":
        status["containerStatuses"][0]["state"] = {"running": {}}
    elif problem == "missing-status":
        del status["containerStatuses"]
    elif problem == "unknown-container":
        status["containerStatuses"][0]["state"]["terminated"]["reason"] = "ContainerStatusUnknown"
    elif problem == "ready-unknown":
        status["conditions"][0]["status"] = "Unknown"
    settings["extra_pods"] = [ambiguous]
    with pytest.raises(ValueError, match="ambiguous"):
        ar.legacy_studio.observe(query)
    assert not patches


def test_studio_gateway_refuses_wrong_endpoint_name_or_stale_lease(studio_gateway, tmp_path):
    from datetime import datetime, timezone

    query, lease, _, _, patches, settings = studio_gateway
    studio = ar.legacy_studio
    settings["endpoint_name"] = "old-pod-with-wrong-name"
    with pytest.raises(ValueError, match="unverified routing"):
        studio.begin(query, tmp_path / "receipt", "123", SHA)
    settings["publish"] = False
    lease["spec"]["renewTime"] = datetime.fromtimestamp(time.time() - 31, timezone.utc).isoformat()
    with pytest.raises(ValueError, match="renewal"):
        studio.observe(query)
    assert not patches


@pytest.mark.usefixtures("legacy_gemini")
def test_same_image_full_backup_template_change_and_configuration_hash(tmp_path, monkeypatch):
    import copy

    baseline = render_disabled_studio(tmp_path, monkeypatch)["Deployment", "gemini-studio"]
    baseline["metadata"].update(uid="web", generation=1)
    baseline["status"] = {"observedGeneration": 1}
    values = yaml.safe_load(ar.gemini_values().read_text())
    values["fullBackup"] = dict(
        enabled=True, recipient="age1" + "a" * 58, maxBytes="1073741824",
        sourceRevision="a" * 40, infrastructureRevision="b" * 40, configRevision="c" * 40,
    )
    config = tmp_path / "values.yaml"
    config.write_text(yaml.safe_dump(values))
    monkeypatch.setattr(ar, "gemini_values", lambda: config)
    target = ar.render("gemini")["Deployment", "gemini-studio"]
    snapshot = ar.legacy_studio.role_snapshot(baseline, target, after=False)
    assert snapshot["images"] == snapshot["target"]
    assert snapshot["template"] != snapshot["targetTemplate"]
    assert (snapshot["backupMode"], snapshot["targetBackupMode"]) == ("disabled", "full")
    with pytest.raises(ValueError, match="did not converge"):
        ar.legacy_studio.role_snapshot(baseline, target, after=True)
    live = copy.deepcopy(target)
    live["metadata"].update(uid="web", generation=2)
    live["status"] = {"observedGeneration": 1}
    with pytest.raises(ValueError, match="observed"):
        ar.legacy_studio.role_snapshot(live, target, after=True)
    live["status"]["observedGeneration"] = 2
    ar.legacy_studio.role_snapshot(live, target, after=True)
    values["fullBackup"]["configRevision"] = "d" * 40
    config.write_text(yaml.safe_dump(values))
    reordered = ar.render("gemini")["Deployment", "gemini-studio"]
    assert ar.legacy_studio.role_snapshot(live, reordered, after=False)["targetTemplate"] != snapshot["targetTemplate"]


@pytest.mark.parametrize("background, completes, message", [
    (1, True, None), (1, False, "did not acknowledge"), (0, False, "no fresh first-capture"),
])
def test_studio_capture_extension_is_bounded_and_requires_current_progress(
    monkeypatch, studio_gateway, tmp_path, background, completes, message,
):
    studio = ar.legacy_studio
    query, _, service, _, patches, settings = studio_gateway
    fence = studio.begin(query, tmp_path / "receipt", "123", SHA)
    clock = [0]
    settings["background"] = background

    def elapse(seconds):
        clock[0] += seconds
        if completes and clock[0] >= 6:
            settings["background"] = 0

    monkeypatch.setattr(studio.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(studio.time, "sleep", elapse)
    monkeypatch.setattr(studio, "FIRST_CAPTURE_SECONDS", 8)

    def probe(action, resource, *args):
        value = query(action, resource, *args)
        if resource == "lease" and not background:
            value["metadata"]["annotations"][studio.ACK] = "old-revision-token"
        return value

    if message:
        with pytest.raises(ValueError, match=message):
            studio.wait_drained(probe, fence, studio.CLOSED, timeout=4, allow_capture=True)
        assert service["spec"]["selector"] == studio.CLOSED
        assert patches == ["lease", "service"]
    else:
        studio.wait_drained(probe, fence, studio.CLOSED, timeout=4, allow_capture=True)
        assert 4 < clock[0] < 8


def test_studio_ready_failure_keeps_external_route_closed(monkeypatch, studio_gateway, tmp_path):
    studio = ar.legacy_studio
    query, lease, service, _, patches, _ = studio_gateway
    fence = studio.begin(query, tmp_path / "receipt", "123", SHA)
    assert fence["revision"] == SHA and f":{SHA}:" in fence["token"]
    clock = [0]
    monkeypatch.setattr(studio.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(studio.time, "sleep", lambda sec: clock.__setitem__(0, clock[0] + sec))
    monkeypatch.setattr(studio, "STANDARD_DRAIN_SECONDS", 4)

    def acknowledge():
        assert service["spec"]["selector"] == studio.CLOSED
        assert lease["metadata"]["annotations"][studio.DRAIN] == fence["token"]

    def not_ready():
        assert service["spec"]["selector"] == studio.CLOSED
        assert lease["metadata"]["annotations"][studio.DRAIN] == ""
        return False

    with pytest.raises(ValueError, match="/ready did not recover"):
        studio.finish(query, fence, ack_check=acknowledge, ready_check=not_ready)
    assert patches == ["lease", "service", "lease"]
    assert service["spec"]["selector"] == studio.CLOSED


def test_rollback_argo_status_allows_only_reviewed_stopped_backup_resources():
    from copy import deepcopy

    monitor = {"namespace": ar.NS, "kind": "Deployment", "name": ar.BACKUP_MONITOR,
               "status": "OutOfSync"}
    app = {"status": {
        "sync": {"status": "OutOfSync", "revision": SHA},
        "operationState": {"phase": "Succeeded", "syncResult": {"revision": SHA}},
        "health": {"status": "Healthy"},
        "resources": [monitor],
    }}
    allowed = set(ar.BACKUP_RESOURCES)
    assert ar.healthy_studio(app, SHA, permitted_drift={("Deployment", ar.BACKUP_MONITOR)})
    assert not ar.healthy_studio(app, SHA, permitted_drift=allowed, pruning=True)
    monitor["requiresPruning"] = True
    assert ar.healthy_studio(app, SHA, permitted_drift=allowed, pruning=True)
    foreign = deepcopy(app)
    foreign["status"]["resources"][0]["name"] = "foreign"
    assert not ar.healthy_studio(foreign, SHA, permitted_drift=allowed, pruning=True)
    assert not ar.healthy_studio(app, "b" * 40, permitted_drift=allowed, pruning=True)


def test_full_backup_bootstrap_starts_only_after_recreate_fence_and_exact_release_ack(monkeypatch, tmp_path):
    prior = "b" * 40
    old = ar.application("gemini", prior)
    desired = ar.application("gemini", SHA)
    old["metadata"]["uid"] = desired["metadata"]["uid"] = "app-uid"
    studio = ar.legacy_studio
    calls = []
    source_roles = {
        name: {"uid": name, "replicas": 2 if name == "gemini-compression" else 1,
               "node": "retained", "template": "old", "targetTemplate": "new"}
        for name in studio.NAMES
    }
    base = {
        "storage": {},
        "studio_roles": source_roles,
        "backup_bootstrap": [list(key) for key in ar.BACKUP_RESOURCES],
        "backup_staged": [],
        "backup_identities": {},
    }
    created = {key: key[0] + "-uid" for key in ar.BACKUP_RESOURCES}
    new_roles = {name: value | {"template": "new"} for name, value in source_roles.items()}
    after = {"studio_roles": new_roles, "storage": {}, "backup_identities": created}
    before = base | {"studio_recreate": {
        "app_uid": "app-uid", "previous": prior, "hold": {}, "run_id": "123",
        "receipt": tmp_path / "receipt", "retired_backup": {}, "prior_backup": {},
        "prior_drift": (), "prior_pruning": False,
        "source_backup": False, "target_backup": True,
    }}

    def kube(action, *_args, **_kw):
        if action == "apply":
            calls.append("application")
        return desired if "sync" in calls else old

    def api(_token, _name, payload=None):
        if payload:
            assert payload["revision"] == SHA and payload["prune"] is False
            calls.append("sync")
        return desired

    def fence(_kube, _receipt, _run, revision, *, allow_capture):
        assert revision == SHA and not allow_capture
        calls.append("fence-closed")
        return {"revision": revision, "token": "fixture-new-revision"}

    def end(_kube, proof, *, after, allow_capture, ack_check, ready_check):
        assert proof["revision"] == SHA and allow_capture and after > time.time()
        ack_check()
        assert ready_check()
        calls.append("gateway-reopened")

    def web_probe(pod, path, *, drain=None):
        assert pod == "gemini-studio-new"
        assert drain == ("fixture-new-revision" if path == "/activity" else None)
        calls.append(path)
        return True

    monkeypatch.setattr(ar, "kube", kube)
    monkeypatch.setattr(ar, "api", api)
    monkeypatch.setattr(ar, "snapshot", lambda *_a, **kw: after if kw.get("after") else base)
    monkeypatch.setattr(ar, "healthy", lambda app, sha: app["spec"]["source"]["targetRevision"] == sha)
    monkeypatch.setattr(ar, "check_release_hold", lambda *_: None)
    monkeypatch.setattr(ar, "bootstrap_full_backup", lambda *_: calls.append("staged-stopped") or created)
    monkeypatch.setattr(ar, "studio_web_probe", web_probe)
    monkeypatch.setattr(
        studio, "verify_pods",
        lambda _kube, roles: {name: [(name + "-" + role["template"], role["template"] + "-uid")]
                              for name, role in roles.items()},
    )
    monkeypatch.setattr(studio, "begin", fence)
    monkeypatch.setattr(studio, "wait_drained", lambda *_a, **_kw: calls.append("drained"))
    monkeypatch.setattr(studio, "finish", end)
    ar.finish([("gemini", desired, False, before)], "fixture")
    assert calls == [
        "fence-closed", "application", "drained", "staged-stopped", "sync",
        "/live", "/activity", "/ready", "gateway-reopened",
    ]


@pytest.mark.usefixtures("legacy_gemini")
def test_prepare_selects_fullbackup_template_release_with_unchanged_images(monkeypatch, tmp_path):
    previous = "b" * 40
    current = ar.application("gemini", previous)
    current["metadata"]["uid"] = "reviewed-app"
    (tmp_path / "power-hold.json").write_text("{}")
    for key, value in {
        "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": ar.REPO,
        "GITHUB_SHA": SHA, "GITHUB_RUN_ID": "123",
    }.items():
        monkeypatch.setenv(key, value)
    controller = [
        {"metadata": {"labels": {"app.kubernetes.io/name": "argocd-" + name}},
         "spec": {"nodeName": "talos-cp-01"},
         "status": {"conditions": [{"type": "Ready", "status": "True"}]}}
        for name in ("application-controller", "server", "redis", "repo-server")
    ]

    # A finished Pod left by a control-plane restart is not a fifth controller.
    leftover = {
        "metadata": {"name": "argocd-server-old", "uid": "old",
                     "labels": {"app.kubernetes.io/name": "argocd-server"}},
        "spec": {"nodeName": "talos-cp-01", "containers": [{"name": "server"}]},
        "status": {"phase": "Succeeded", "conditions": [{"type": "Ready", "status": "False"}],
                   "containerStatuses": [{"name": "server", "state": {"terminated": {"exitCode": 0}}}]},
    }

    def kube(action, target, *_args, **_kw):
        if action == "apply":
            assert target == "--dry-run=server"
            return None
        return {"pods": {"items": [*controller, leftover]}, "applications.argoproj.io": current}[target]

    roles = {
        name: {
            "node": "retained", "strategy": "Recreate",
            "replicas": 2 if name == "gemini-compression" else 1,
            "images": {"role": "pin"}, "target": {"role": "pin"},
            "template": "disabled", "targetTemplate": "enabled",
            "backupMode": "disabled", "targetBackupMode": "incremental",
        } for name in ar.legacy_studio.NAMES
    }
    proof = {"studio_roles": roles, "backup_bootstrap": [["Deployment", ar.BACKUP_MONITOR]]}
    monkeypatch.setattr(ar, "transferred", lambda: ["gemini"])
    monkeypatch.setattr(ar, "run", lambda *_: SHA.encode())
    monkeypatch.setattr(ar, "changed", lambda *_: True)
    monkeypatch.setattr(ar, "check_release_hold", lambda *_: None)
    monkeypatch.setattr(ar, "kube", kube)
    monkeypatch.setattr(ar, "healthy", lambda app, revision: revision == previous)
    monkeypatch.setattr(ar, "snapshot", lambda *_: proof.copy())
    monkeypatch.setattr(ar, "api", lambda *_: {"loggedIn": True, "username": "release-ci"})
    monkeypatch.setattr(ar, "retain", lambda *_: None)
    credentials = {"ARGOCD_AUTH_TOKEN": "fixture", "HOMELAB_RELEASE_TOKEN": "fixture"}
    prepared = ar.prepare(tmp_path, [{"resource": ar.UNITS["gemini"], "actions": ["no-op"]}], credentials)
    fence = prepared[0][3]["studio_recreate"]
    assert not fence["source_backup"] and fence["target_backup"]
    assert fence["previous"] == previous
    with pytest.raises(ValueError, match="no-op infrastructure"):
        ar.prepare(tmp_path, [{"resource": ar.UNITS["gemini"], "actions": ["update"]}], credentials)


@pytest.mark.parametrize("drain, selector", [
    ("parked:gemini-release:1:" + SHA + ":fixture", "OPEN"),
    ("parked:gemini-release:1:" + SHA + ":fixture", "CLOSED"),
    ("", "CLOSED"),
])
def test_converged_rerun_refuses_an_abandoned_release_fence(studio_gateway, drain, selector):
    query, lease, service, _pod, patches, settings = studio_gateway
    studio = ar.legacy_studio
    settings["publish"] = False
    studio.require_unfenced(query)
    lease["metadata"]["annotations"][studio.DRAIN] = drain
    service["spec"]["selector"] = getattr(studio, selector)
    with pytest.raises(ValueError, match="still fenced"):
        studio.require_unfenced(query)
    assert not patches


@pytest.mark.usefixtures("legacy_gemini")
def test_prepare_checks_the_fence_when_a_studio_release_needs_no_recreate(monkeypatch, tmp_path):
    previous = "b" * 40
    current = ar.application("gemini", previous)
    current["metadata"]["uid"] = "reviewed-app"
    (tmp_path / "power-hold.json").write_text("{}")
    for key, value in {
        "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": ar.REPO,
        "GITHUB_SHA": SHA, "GITHUB_RUN_ID": "123",
    }.items():
        monkeypatch.setenv(key, value)
    controller = [
        {"metadata": {"labels": {"app.kubernetes.io/name": "argocd-" + name}},
         "spec": {"nodeName": "talos-cp-01"},
         "status": {"conditions": [{"type": "Ready", "status": "True"}]}}
        for name in ("application-controller", "server", "redis", "repo-server")
    ]
    roles = {
        name: {"template": "same", "targetTemplate": "same",
               "backupMode": "incremental", "targetBackupMode": "incremental"}
        for name in ar.legacy_studio.NAMES
    }
    monkeypatch.setattr(ar, "transferred", lambda: ["gemini"])
    monkeypatch.setattr(ar, "run", lambda *_: SHA.encode())
    monkeypatch.setattr(ar, "changed", lambda *_: True)
    monkeypatch.setattr(ar, "check_release_hold", lambda *_: None)
    monkeypatch.setattr(ar, "kube", lambda _action, target, *_a, **_kw:
                        {"pods": {"items": controller}, "applications.argoproj.io": current}[target])
    monkeypatch.setattr(ar, "snapshot", lambda *_: {"studio_roles": roles})

    def fenced(_kube):
        raise ValueError("Studio gateway is still fenced by an earlier release")

    monkeypatch.setattr(ar.legacy_studio, "require_unfenced", fenced)
    with pytest.raises(ValueError, match="still fenced"):
        ar.prepare(tmp_path, [{"resource": ar.UNITS["gemini"], "actions": ["no-op"]}], {})


@pytest.mark.parametrize("failures", [1, 99])
def test_studio_release_probe_retries_are_bounded(monkeypatch, failures):
    attempts = []
    monkeypatch.setattr(ar.time, "sleep", lambda _: None)
    monkeypatch.setattr(ar, "studio_web_probe",
                        lambda *_, **__: attempts.append(1) or len(attempts) > failures)
    if failures == 1:
        ar.require_studio_probe("fixture unavailable", "gemini-studio-new", "/live")
        assert len(attempts) == 2
    else:
        with pytest.raises(ValueError, match="fixture unavailable"):
            ar.require_studio_probe("fixture unavailable", "gemini-studio-new", "/live")
        assert len(attempts) == ar.PROBE_ATTEMPTS


@pytest.mark.parametrize("path, token, port", [("/live", None, ":3000"),
                                              ("/ready", None, ":3000"),
                                              ("/activity", "exact-token", ":3001")])
def test_studio_web_probe_pins_pod_loopback_port(monkeypatch, path, token, port):
    from io import BytesIO
    from types import SimpleNamespace

    class Tunnel:
        stdout = BytesIO(b"Forwarding from 127.0.0.1:4242 -> remote port\n")

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def terminate(self):
            pass

    class Connection:
        def __init__(self, host, port, *, timeout):
            assert (host, port, timeout) == ("127.0.0.1", 4242, 5)

        def request(self, verb, target, *, headers):
            assert (verb, target, headers) == ("GET", path, {"X-Drain": token} if token else {})

        def getresponse(self):
            return SimpleNamespace(
                status=200, read=lambda _: b'{"drained":"exact-token","runs":0,"pending":0,"background":0}'
            )

        def close(self):
            pass

    def open_tunnel(args, **_options):
        assert args[-3:] == ["--address=127.0.0.1", "pod/gemini-studio-exact", port]
        return Tunnel()

    monkeypatch.setattr(ar.subprocess, "Popen", open_tunnel)
    monkeypatch.setattr(ar.select, "select", lambda *_: ([True], [], []))
    monkeypatch.setattr(ar.http.client, "HTTPConnection", Connection)
    assert ar.studio_web_probe("gemini-studio-exact", path, drain=token)
