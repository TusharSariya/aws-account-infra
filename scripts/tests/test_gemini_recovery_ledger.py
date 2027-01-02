import base64
import copy
import hashlib
import json
import os
import runpy
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
LEDGER = runpy.run_path(str(ROOT / "scripts" / "gemini-recovery-ledger.py"))
RUN = "a" * 32
NAMESPACE = LEDGER["NAMESPACE"]
NOW = int(datetime(2026, 12, 23, 12, tzinfo=timezone.utc).timestamp() * 1000)
VALID = {
    "startsAt": "2026-12-23T12:00:00Z", "endsAt": "2026-12-25T12:00:00Z",
    "generationBytes": 1_200_000_000, "generationAttempts": 5, "stateAttempts": 6,
    "retainedBytes": 1000, "usedAndReservedPutClass": 5000,
    "incremental": {"chunkBytes": 1_300_000_000, "chunkPuts": 550},
}


def test_finite_incremental_caps_match_pinned_studio_math():
    parsed, cap = LEDGER["budget"](json.dumps(VALID).encode(), NOW)
    assert parsed == VALID
    assert cap["bytes"] == 1_320_996_096
    assert cap["puts"] == 561
    assert cap["getClass"] == 7873
    assert cap["generation"] == {"bytes": 4194304, "puts": 1}


@pytest.mark.parametrize("updates", [
    {"startsAt": "2026-12-25T12:00:00Z"},
    {"endsAt": "2027-01-02T12:00:00Z"},
    {"endsAt": "2026-12-23T12:00:00.0001Z"},
    {"generationAttempts": 4}, {"stateAttempts": 1}, {"generationBytes": True},
    {"generationBytes": 2_000_000_001}, {"retainedBytes": 10_000_000_000},
    {"usedAndReservedPutClass": 9500},
    {"incremental": {"chunkBytes": 2_000_000_000, "chunkPuts": 1000}},
    {"incremental": {"chunkBytes": 1, "chunkPuts": 1, "extra": 1}},
    {"uri": "https://unexpected.invalid/"},
])
def test_unreviewable_trial_fails_closed(updates):
    with pytest.raises(ValueError):
        LEDGER["budget"](json.dumps(VALID | updates).encode(), NOW)


def test_duplicate_keys_expired_trial_and_non_incremental_fail_closed():
    duplicate = b'{"generationBytes":1,' + json.dumps(VALID).encode()[1:]
    with pytest.raises(ValueError):
        LEDGER["budget"](duplicate, NOW)
    with pytest.raises(ValueError):
        LEDGER["budget"](json.dumps(VALID).encode(), NOW + 3 * 86400_000)
    without_incremental = {k: v for k, v in VALID.items() if k != "incremental"}
    with pytest.raises(ValueError):
        LEDGER["budget"](json.dumps(without_incremental).encode(), NOW)


def manifest():
    return LEDGER["resources"](RUN, "test-node", {"budget": VALID, "volumeDirectory": "test-vol"})


@pytest.mark.parametrize("mutation", ["mount", "volume", "env", "sidecar", "label", "gate", "service-account", "fsGroup"])
def test_admission_must_preserve_every_isolation_boundary(mutation):
    policy, pod = manifest()
    assert policy["spec"] == {
        "podSelector": {"matchLabels": {LEDGER["RUN_LABEL"]: RUN}},
        "policyTypes": ["Ingress", "Egress"],
    }
    LEDGER["inspect_pod"](pod, pod)
    changed = copy.deepcopy(pod)
    spec = changed["spec"]
    container = spec["containers"][0]
    if mutation == "mount":
        container["volumeMounts"][0].pop("subPath")
    elif mutation == "volume":
        spec["volumes"].append({"name": "credentials", "secret": {"secretName": "unexpected"}})
    elif mutation == "env":
        container["env"].append({"name": "TOKEN", "value": "unexpected"})
    elif mutation == "sidecar":
        spec["containers"].append({"name": "unexpected"})
    elif mutation == "label":
        changed["metadata"]["labels"]["app"] = "gemini-studio"
    elif mutation == "gate":
        spec.pop("schedulingGates")
    elif mutation == "service-account":
        spec["automountServiceAccountToken"] = True
    else:
        spec["securityContext"]["fsGroup"] = 1000
    with pytest.raises(ValueError):
        LEDGER["inspect_pod"](changed, pod)


class FakeKube:
    def __init__(self, fail=None):
        self.objects = {}
        self.calls = []
        self.fail = fail

    def create(self, desired, dry_run=False):
        self.calls.append(("dry" if dry_run else "create", desired["kind"]))
        if not dry_run and desired["kind"] == self.fail:
            raise TimeoutError("ambiguous create")
        actual = copy.deepcopy(desired)
        actual["metadata"].update(uid=actual["kind"] + "-uid", resourceVersion="42")
        if not dry_run:
            self.objects[actual["kind"].lower()] = actual
        return actual

    def get(self, kind, *_args, **_kwargs):
        return self.objects.get(kind)

    def call(self, verb, *args, document=None):
        assert verb == "delete"
        path = args[1]
        kind = {"pods": "pod", "networkpolicies": "networkpolicy"}[path.split("/")[-2]]
        assert document["preconditions"] == {"uid": self.objects[kind]["metadata"]["uid"], "resourceVersion": "42"}
        self.calls.append(("delete", kind))
        del self.objects[kind]


def fixture(monkeypatch):
    ns = LEDGER["execute"].__globals__
    monkeypatch.setitem(ns, "observations", lambda _kube, own_pod=None: {"unchanged": True})
    monkeypatch.setitem(ns, "require_hold", lambda *_args: None)
    monkeypatch.setitem(ns["STORAGE"], "check_isolation", lambda *_args, **_kwargs: None)
    monkeypatch.setitem(ns, "activate", lambda *_args: None)
    monkeypatch.setitem(ns, "wait_for_receipt", lambda *_args: None)
    policy, pod = manifest()
    return {"run": RUN, "policy": policy, "pod": pod, "evidence": {"unchanged": True}}


def test_digest_rejection_never_admits_or_acquires_hold(monkeypatch):
    plan = fixture(monkeypatch)
    kube, holds = FakeKube(), []
    with pytest.raises(ValueError):
        LEDGER["execute"](kube, plan, "1" * 64, holds.append, "42")
    assert not kube.calls and not holds


def test_ambiguous_write_never_removes_isolation_or_hold(monkeypatch):
    plan = fixture(monkeypatch)
    kube, holds = FakeKube(fail="Pod"), []
    with pytest.raises(TimeoutError):
        LEDGER["execute"](kube, plan, LEDGER["sha"](plan), holds.append, "42")
    assert list(kube.objects) == ["networkpolicy"] and holds == ["acquire"]
    assert not any(action == "delete" for action, _kind in kube.calls)


def test_cleanup_uses_uid_and_removes_policy_after_pod(monkeypatch):
    plan = fixture(monkeypatch)
    kube, holds = FakeKube(), []
    LEDGER["execute"](kube, plan, LEDGER["sha"](plan), holds.append, "42")
    assert kube.calls[-2:] == [("delete", "pod"), ("delete", "networkpolicy")]
    assert holds == ["acquire", "release"]


def test_fresh_observation_blocks_arming_on_drift(monkeypatch):
    plan = fixture(monkeypatch)
    ns = LEDGER["execute"].__globals__
    monkeypatch.setitem(ns, "observations", lambda _kube, own_pod=None: {"unchanged": not own_pod})
    monkeypatch.setitem(ns, "activate", lambda *_args: pytest.fail("Changed evidence can never arm the writer"))
    kube, holds = FakeKube(), []
    with pytest.raises(ValueError):
        LEDGER["execute"](kube, plan, LEDGER["sha"](plan), holds.append, "42")
    assert kube.calls[-2:] == [("delete", "pod"), ("delete", "networkpolicy")]
    assert holds == ["acquire"]


def ledger_step(job):
    return next(step for step in job["steps"] if step.get("name") == "Review or initialize the first finite ledger")


def test_workflow_uses_environment_protection_and_only_sanitized_inputs():
    workflow = yaml.safe_load((ROOT / ".github/workflows/gemini-recovery-ledger-init.yml").read_text())
    assert set(workflow[True]) == {"workflow_dispatch"}
    job = workflow["jobs"]["ledger"]
    assert job["environment"] == "prod" and "'refs/heads/main'" in job["if"]
    assert job["concurrency"] == {"group": "tofu-apply", "cancel-in-progress": False}
    step = ledger_step(job)
    assert step["env"]["RECOVERY_BUDGET"] == "${{ secrets.GEMINI_RECOVERY_BUDGET_PLAN }}"
    assert step["run"].index("unset RECOVERY_BUDGET") < step["run"].index("python scripts/gemini-recovery-ledger.py")
    assert "${{ inputs." not in step["run"]


def test_disabled_ledger_observation_uses_shared_template_guard(tmp_path, monkeypatch):
    import time

    ar, studio = LEDGER["ar"], LEDGER["studio"]
    values = yaml.safe_load(ar.gemini_values().read_text())
    values["fullBackup"] = {"enabled": False, "incremental": False}
    # The ledger tool serves legacy Studio, whichever mode the file records.
    values.update(portable=False, migration=False, compact=True, expose=True,
                  syncEnabled=True, megaCmd=True, compressionReplicas=2)
    # Initialization ran once, for this release. The tool refuses later ones.
    values["sourceRevision"] = LEDGER["SOURCE"]
    values["images"]["web"] = LEDGER["IMAGE"]
    path = tmp_path / "disabled.yaml"
    path.write_text(yaml.safe_dump(values))
    monkeypatch.setattr(ar, "gemini_values", lambda: path)
    node, _ = LEDGER["service_node"]()
    source = "f" * 40
    app = ar.application("gemini", source)
    app["metadata"]["uid"] = "application"
    app["status"] = {
        "health": {"status": "Healthy"},
        "sync": {"status": "Synced", "revision": source},
        "operationState": {"phase": "Succeeded", "syncResult": {"revision": source}},
    }
    now = time.time()
    tokenless = {
        studio.DRAIN: "", studio.ACTIVE: "0",
        studio.STATUS: json.dumps({"at": now, "runs": 0, "pending": 0, "background": 0, "drained": ""}),
    }

    def ref(kind, uid):
        return {"kind": kind, "controller": True, "uid": uid}

    deployments = {}
    replica_sets = {}
    pods = {}
    for name, role in zip(studio.NAMES, ("web", "compression", "sync"), strict=True):
        pod_spec = {
            "nodeSelector": {"kubernetes.io/hostname": node},
            "containers": [{"name": role, "image": values["images"][role]}],
        }
        if role == "web":
            pod_spec["volumes"] = [{"name": "data", "persistentVolumeClaim": {"claimName": "gemini-catalog"}}]
            pod_spec["containers"][0]["volumeMounts"] = [
                {"name": "data", "mountPath": "/app/" + path, "subPath": path}
                for path in ("generated-images", "saved-chats")
            ]
        deployment = {
            "metadata": {"uid": name + "-deployment", "generation": 2},
            "spec": {
                "strategy": {"type": "Recreate"},
                "replicas": values["compressionReplicas"] if role == "compression" else 1,
                "template": {"metadata": {"labels": {"app": name}}, "spec": pod_spec},
            },
            "status": {"observedGeneration": 2},
        }
        template = copy.deepcopy(deployment["spec"]["template"])
        template["metadata"]["labels"]["pod-template-hash"] = "api-default"
        replica_sets[name] = {
            "metadata": {"uid": name + "-replicaset", "ownerReferences": [ref("Deployment", name + "-deployment")]},
            "spec": {"template": template},
        }
        group = []
        for replica in range(deployment["spec"]["replicas"]):
            uid = f"{name}-{replica}"
            spec = copy.deepcopy(template["spec"])
            spec["nodeName"] = node
            group.append({
                "metadata": {"uid": uid, "name": uid, "labels": {"app": name},
                             "ownerReferences": [ref("ReplicaSet", name + "-replicaset")]},
                "spec": spec,
                "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
            })
        deployments[name] = deployment
        pods[name] = group

    class Kube:
        def get(self, kind, name, namespace=None, ignore=False):
            if kind == "node":
                return {"metadata": {"uid": "node", "labels": {
                    "homelab.tfdraw.dev/worker-role": LEDGER["SERVICE_HOST"],
                    "homelab.tfdraw.dev/storage": "local-primary",
                }}, "status": {"nodeInfo": {"systemUUID": "fixture"}}}
            if kind == "applications.argoproj.io":
                return app
            if kind == "deployment":
                return deployments.get(name)
            assert kind == "service"
            return {"spec": {"selector": {"app": name}}}

        def list(self, kind, namespace, selector=None):
            if kind == "pods":
                return pods[selector.split("=")[1]] if selector else sum(pods.values(), [])
            if kind == "replicasets":
                return [replica_sets[selector.split("=")[1]]]
            raise AssertionError(kind)

    gateway = ("gateway", "gateway-uid")
    monkeypatch.setitem(LEDGER["STORAGE"]["CANARY"], "verify_node", lambda *_: None)
    monkeypatch.setitem(LEDGER["observations"].__globals__, "binding",
                        lambda _k, claim, _node: {"path": "/fixture/" + claim})
    monkeypatch.setattr(studio, "observe", lambda _k: (
        {"metadata": {"uid": "lease", "annotations": tokenless}},
        {"metadata": {"uid": "service"}, "spec": {"selector": studio.OPEN}},
        gateway,
    ))
    monkeypatch.setattr(studio, "renewed", lambda *_: now)
    monkeypatch.setattr(studio, "serving_endpoints", lambda _k, name:
                        [gateway] if name == studio.GATEWAY else [(name + "-0", name + "-0")])

    observed = LEDGER["observations"](Kube())
    assert observed["webPod"] == "gemini-studio-0"
    assert observed["workloads"]["gemini-studio"]["backupMode"] == "disabled"
    replica_sets["gemini-studio"]["spec"]["template"]["spec"]["containers"][0]["image"] = "wrong-image"
    with pytest.raises(ValueError, match="workload ownership"):
        LEDGER["observations"](Kube())
    values["fullBackup"]["enabled"] = True
    path.write_text(yaml.safe_dump(values))
    with pytest.raises(ValueError, match="ledger precondition"):
        LEDGER["observations"](Kube())


@pytest.mark.parametrize("operation", ["plan", "apply"])
def test_workflow_prepares_empty_workspace_before_delivering_budget(tmp_path, operation):
    workflow = yaml.safe_load((ROOT / ".github/workflows/gemini-recovery-ledger-init.yml").read_text())
    script = ledger_step(workflow["jobs"]["ledger"])["run"]
    budget = json.dumps(VALID, indent=2)
    talos_fixture = "isolated fake Talos input\n"
    (tmp_path / "identity.json").write_text(json.dumps({
        "secrets_sha256": hashlib.sha256(talos_fixture.encode()).hexdigest(),
    }))
    tools = tmp_path / ".cache/aws-account-infra/talos"
    tools.mkdir(parents=True)
    (tools / "kubectl-v1.36.3").write_text("local fixture only\n")
    shim = tmp_path / "uv"
    shim.write_text(f"#!{sys.executable}\n" + r'''
import os
import runpy
import stat
import sys
from pathlib import Path

sys.path.insert(0, "scripts")
root = Path(os.environ["RUNNER_TEMP"])
assert "RECOVERY_BUDGET" not in os.environ
assert sys.argv[1] == "run"
if sys.argv[2] == "scripts/talos-ci.py":
    stage, flag, path = sys.argv[3:]
    assert flag == "--private"
    talos = runpy.run_path("scripts/talos-ci.py")
    private = talos["private_dir"](Path(path))
    assert not (private / "budget.json").exists() or stage == "prepare"
    if stage == "prepare":
        scope = talos["prepare"].__globals__
        scope["INPUTS"] = root

        def generate(argv, env):
            assert argv[2] == "generate"
            assert argv[-1] == private / "generated"
            assert "TALOS_SECRETS_B64" not in env

        scope["run_private"] = generate
        try:
            talos["prepare"](private, None)
        except talos["StageError"] as error:
            raise SystemExit(str(error)) from None
    elif stage == "connect":
        assert "TALOS_SECRETS_B64" not in os.environ
        assert (private / "talos-secrets.yaml").is_file()
        session = object.__new__(talos["Session"])
        session.private = private
        session.tc = ["fixture-talosctl"]

        def talosctl(argv):
            assert argv[0] == "fixture-talosctl"
            if argv[1:] == ["get", "machinestatus", "-o", "yaml"]:
                return "spec: {stage: running}"
            if argv[1:] == ["etcd", "members"]:
                return "isolated fixture member"
            assert argv[1:] == ["kubeconfig", private / "kubeconfig", "--merge=false", "--force"]
            (private / "kubeconfig").write_text("clusters: [{cluster: {server: 'https://10.0.0.231:6443'}}]\n")

        session.run = talosctl
        session.connect()
    else:
        raise AssertionError(stage)
    assert "budget_json" not in os.environ
else:
    assert "budget_json" not in os.environ
    assert sys.argv[2:6] == ["--with", "PyYAML==6.0.3", "python", "scripts/gemini-recovery-ledger.py"]
    assert "TALOS_SECRETS_B64" not in os.environ
    ledger = runpy.run_path(sys.argv[5])
    scope = ledger["main"].__globals__

    def review(kube, run, revision, raw):
        expected = (root / "fixture-budget").read_bytes()
        assert raw == expected
        private = Path(kube.command[2]).parent
        assert stat.S_IMODE((private / "budget.json").stat().st_mode) == 0o600
        assert stat.S_IMODE((private / "kubectl").stat().st_mode) == 0o700
        assert (private / "kubeconfig").read_text().startswith("clusters: ")
        assert run == os.environ["RUN_ID"] and revision == os.environ["GITHUB_SHA"]
        return {"fixture": True}

    def execute(_kube, plan, digest, _hold, run):
        assert plan == {"fixture": True}
        assert digest == os.environ["REVIEWED_DIGEST"] and run == os.environ["GITHUB_RUN_ID"]
        (root / "apply-reached").touch()

    scope.update(review=review, execute=execute)
    sys.argv = sys.argv[5:]
    raise SystemExit(ledger["main"]())
''')
    shim.chmod(0o700)
    (tmp_path / "fixture-budget").write_text(budget)
    result = subprocess.run(["bash", "-c", script], cwd=ROOT, capture_output=True, text=True, env={
        "PATH": f"{tmp_path}{os.pathsep}{os.defpath}", "HOME": str(tmp_path),
        "RUNNER_TEMP": str(tmp_path), "RECOVERY_BUDGET": budget, "budget_json": "inherited fixture",
        "TALOS_SECRETS_B64": base64.b64encode(talos_fixture.encode()).decode(),
        "GITHUB_ACTIONS": "true", "GITHUB_REF": "refs/heads/main", "GITHUB_SHA": "a" * 40,
        "GITHUB_REPOSITORY": "TusharSariya/aws-account-infra", "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_RUN_ID": "42", "RUN_ID": RUN, "OPERATION": operation,
        "REVIEWED_DIGEST": "1" * 64 if operation == "apply" else "",
    })
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "apply-reached").exists() == (operation == "apply")
    assert talos_fixture not in result.stdout + result.stderr
    assert budget not in result.stdout + result.stderr
    assert not list(tmp_path.glob("gemini-recovery-ledger.*"))
