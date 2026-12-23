"""No cluster or OAuth credentials are used here."""

import base64
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import portal_release as release  # noqa: E402


def test_capacity_includes_proxy_and_reserve():
    node = {
        "metadata": {"name": "talos-cp-01"},
        "spec": {},
        "status": {
            "allocatable": {"cpu": "500m", "memory": "768Mi"},
            "conditions": [
                {"type": name, "status": "True" if name == "Ready" else "False"}
                for name in ["Ready", "MemoryPressure", "DiskPressure", "PIDPressure"]
            ],
        },
    }
    pod = {
        "spec": {
            "containers": [
                {"resources": {"requests": {"memory": "128Mi", "cpu": "140m"}}}
            ]
        },
        "status": {"phase": "Running"},
    }
    release.capacity(node, [pod])
    for key, value in [("memory", "767Mi"), ("cpu", "499m")]:
        with (
            patch.dict(node["status"]["allocatable"], {key: value}),
            pytest.raises(ValueError),
        ):
            release.capacity(node, [pod])
    node["spec"]["unschedulable"] = True
    with pytest.raises(ValueError):
        release.capacity(node, [])


def test_runtime_never_copies_admin_keys():
    keys = ["GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET", "PGPASSWORD"]
    values = dict.fromkeys(keys + ["GH_TOKEN", "ADMIN_PASSWORD"], "fixture")
    data = release.runtime(values)["stringData"]
    assert set(data) == set(keys + ["PGUSER", "PGHOST", "PG_CA_PEM"])
    assert data["PGUSER"].startswith("portal_runtime.")
    for key in keys:
        with patch.dict(values, {key: ""}), pytest.raises(ValueError):
            release.runtime(values)


def test_namespace_extension_and_policy_are_exact():
    settings = next(
        x["data"]
        for x in yaml.safe_load_all(
            release.run("kubectl", "kustomize", str(release.ARGO))
        )
        if x["kind"] == "ConfigMap" and x["metadata"]["name"] == "argocd-rbac-cm"
    )
    existing = release.objects("destination.yaml")[0]["stringData"]
    existing["namespaces"] = "homelab-services"
    cluster = {
        "data": {k: base64.b64encode(v.encode()).decode() for k, v in existing.items()}
    }
    rbac = {
        "data": {
            "policy.csv": "\n".join(settings["policy.csv"].splitlines()[:-4]),
            "policy.default": "role:authenticated",
        }
    }
    changes = release.changes(cluster, rbac, settings)
    assert len(changes) == 2
    assert base64.b64decode(changes[0][-1]) == b"homelab-services,backstage"
    with (
        patch.dict(cluster["data"], {"clusterResources": "dHJ1ZQ=="}),
        pytest.raises(ValueError),
    ):
        release.changes(cluster, rbac, settings)
    with patch.dict(rbac["data"], {"policy.csv": ""}), pytest.raises(ValueError):
        release.changes(cluster, rbac, settings)


def test_plan_must_match_operation_and_main():
    sha = "a" * 40
    plan = dict(
        event="workflow_dispatch",
        conclusion="success",
        path=".github/workflows/portal-release.yml",
        head_branch="main",
        head_sha=sha,
        display_title="Portal plan at " + sha,
        actor={"login": "TusharSariya"},
    )
    release.verify_plan(plan, sha)
    for key in plan:
        with (
            patch.dict(plan, {key: {"login": "other"} if key == "actor" else "other"}),
            pytest.raises(ValueError),
        ):
            release.verify_plan(plan, sha)


def test_access_fails_on_unsafe_or_inconclusive_review():
    for result in ({"allowed": True}, {"allowed": False, "evaluationError": "unknown"}):
        with (
            patch.object(release, "run", return_value=json.dumps({"status": result})),
            pytest.raises(ValueError),
        ):
            release.check_access()


def test_only_completed_capacity_trial_unlocks_bootstrap():
    release.verify_trial({"state": "closed", "state_reason": "completed"})
    for state, reason in [("open", None), ("closed", "not_planned"), ("closed", None)]:
        with pytest.raises(ValueError):
            release.verify_trial({"state": state, "state_reason": reason})
