import copy
import json
import runpy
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


def test_workflow_uses_environment_protection_and_only_sanitized_inputs():
    workflow = yaml.safe_load((ROOT / ".github/workflows/gemini-recovery-ledger-init.yml").read_text())
    assert set(workflow[True]) == {"workflow_dispatch"}
    job = workflow["jobs"]["ledger"]
    assert job["environment"] == "prod" and "'refs/heads/main'" in job["if"]
    assert job["concurrency"] == {"group": "tofu-apply", "cancel-in-progress": False}
    step = job["steps"][-1]
    assert step["env"]["RECOVERY_BUDGET"] == "${{ secrets.GEMINI_RECOVERY_BUDGET_PLAN }}"
    assert step["run"].index("unset RECOVERY_BUDGET") < step["run"].index("python scripts/gemini-recovery-ledger.py")
    assert "${{ inputs." not in step["run"]
