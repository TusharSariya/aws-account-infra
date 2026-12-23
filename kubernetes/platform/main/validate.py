#!/usr/bin/env python3
"""Offline invariants plus deterministic-render and vendor-integrity checks."""

import hashlib
import importlib.util
import json
import re
import runpy
import subprocess
from pathlib import Path

import yaml

LOCAL_KUBECTL = Path.home() / ".local/share/main-control-plane/private/kubectl"
KUBECTL = str(LOCAL_KUBECTL) if LOCAL_KUBECTL.exists() else "kubectl"

ROOT = Path(__file__).resolve().parent


def verify_nonroot(objects):
    for obj in objects:
        if obj["kind"] not in ["Deployment", "StatefulSet"]:
            continue
        pod = obj["spec"]["template"]["spec"]
        for container in pod.get("containers", []) + pod.get("initContainers", []):
            effective = {
                **pod.get("securityContext", {}),
                **container.get("securityContext", {}),
            }
            assert effective.get("runAsNonRoot") is True, (
                obj["metadata"]["name"],
                container["name"],
                "must run non-root",
            )
            assert effective.get("runAsUser") != 0


spec = importlib.util.spec_from_file_location(
    "main_renderer", ROOT / "monitoring/render.py"
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
assert (
    json.loads((ROOT / "monitoring/resources.json").read_text()) == module.render()
), "Regenerate monitoring resources"
monitoring = yaml.safe_load_all(
    subprocess.check_output([KUBECTL, "kustomize", str(ROOT / "monitoring")], text=True)
)
items = list(monitoring)
for o in items:
    text = json.dumps(o)
    assert not any(
        x in text for x in ["pilot", "prototype", "10.0.2.", "host-telemetry"]
    )
    if o["kind"] == "Deployment":
        pod = o["spec"]["template"]["spec"]
        name = o["metadata"]["name"]
        claim = next(
            v["persistentVolumeClaim"]["claimName"]
            for v in pod["volumes"]
            if v["name"] == "data"
        )
        assert o["spec"]["strategy"]["type"] == "Recreate"
        if name in {"prometheus", "alertmanager", "grafana"}:
            assert claim == "laptop-" + name
            assert pod["nodeSelector"] == {
                "kubernetes.io/hostname": "talos-cp-01",
                "node-role.kubernetes.io/control-plane": "",
            }
            assert pod["tolerations"] == [
                {
                    "key": "node-role.kubernetes.io/control-plane",
                    "operator": "Exists",
                    "effect": "NoSchedule",
                }
            ]
        else:
            assert name in {"loki", "alloy"} and claim == name
            assert pod["nodeSelector"] == {
                "homelab.tfdraw.dev/storage": "local-primary",
                "homelab.tfdraw.dev/worker-role": "secondary",
            }
            assert not pod.get("tolerations")
        assert o["spec"]["replicas"] == 1
        for c in pod["containers"]:
            assert re.search(r"@sha256:[a-f0-9]{64}$", c["image"])
            assert all(
                k in c
                for k in [
                    "resources",
                    "readinessProbe",
                    "livenessProbe",
                    "startupProbe",
                ]
            )
    if o["kind"] == "PersistentVolume":
        pv = o["spec"]
        name = o["metadata"]["name"].removeprefix("monitoring-")
        assert name in module.LAPTOP and "namespace" not in o["metadata"]
        assert pv["claimRef"] == {"namespace": "monitoring", "name": "laptop-" + name}
        assert pv["local"]["path"] == "/var/mnt/" + name
        assert (
            pv["storageClassName"] == "laptop-local-retain"
            and pv["persistentVolumeReclaimPolicy"] == "Retain"
        )
        assert pv["capacity"]["storage"] == module.SIZES[name]
        assert pv["nodeAffinity"]["required"]["nodeSelectorTerms"] == [
            {
                "matchExpressions": [
                    {
                        "key": "kubernetes.io/hostname",
                        "operator": "In",
                        "values": ["talos-cp-01"],
                    }
                ]
            }
        ]
    if o["kind"] == "PersistentVolumeClaim":
        name = o["metadata"]["name"].removeprefix("laptop-")
        if name in module.LAPTOP:
            assert o["spec"]["storageClassName"] == "laptop-local-retain"
            assert o["spec"]["volumeName"] == "monitoring-" + name
        else:
            assert o["spec"]["storageClassName"] == "local-primary"
            assert "volumeName" not in o["spec"]
        assert o["spec"]["resources"]["requests"]["storage"] == module.SIZES[name]
    if o["kind"] == "Service":
        assert o["spec"]["type"] == "ClusterIP"
    if o["kind"].endswith("Role"):
        for rule in o["rules"]:
            assert "*" not in json.dumps(rule)
            assert (
                "secrets" not in rule["resources"]
                and "nodes/proxy" not in rule["resources"]
            )
assert sum(v[1] for v in module.BUDGETS.values()) == 1056
assert sum(module.BUDGETS[n][1] for n in module.LAPTOP) == 672
assert len([o for o in items if o["kind"] == "PersistentVolume"]) == 3
assert sum(v[2] for v in module.BUDGETS.values()) == 3584
for name, lock in json.loads((ROOT / "argocd/release.json").read_text())[
    "files"
].items():
    assert (
        hashlib.sha256((ROOT / "argocd/vendor" / name).read_bytes()).hexdigest()
        == lock["sha256"]
    )
    if name != "namespace-install.yaml":
        assert (ROOT / "argocd/crds" / name).read_bytes() == (
            ROOT / "argocd/vendor" / name
        ).read_bytes()
verify_nonroot(
    yaml.safe_load_all((ROOT / "argocd/vendor/namespace-install.yaml").read_text())
)
argocd = list(
    yaml.safe_load_all(
        subprocess.check_output([KUBECTL, "kustomize", str(ROOT / "argocd")], text=True)
    )
)
verify_nonroot(argocd)
configs = {
    o["metadata"]["name"]: o.get("data", {}) for o in argocd if o["kind"] == "ConfigMap"
}
assert configs["argocd-cmd-params-cm"]["reposerver.enable.git.submodule"] == "false"
assert configs["argocd-cm"]["application.resourceTrackingMethod"] == "annotation"
assert configs["argocd-cm"]["users.anonymous.enabled"] == "false"
assert configs["argocd-cm"]["accounts.dashboard"] == "login"
assert configs["argocd-cm"]["accounts.release-ci"] == "apiKey"
assert {
    o["metadata"]["name"]
    for o in argocd
    if o["kind"] in {"Deployment", "StatefulSet"} and o["spec"].get("replicas", 1)
} == {
    "argocd-server",
    "argocd-application-controller",
    "argocd-redis",
    "argocd-repo-server",
}
for o in argocd:
    assert o["kind"] not in [
        "Application",
        "ClusterRole",
        "ClusterRoleBinding",
        "Ingress",
    ]
    assert "pilot" not in json.dumps(o)
    if o["kind"] == "AppProject" and o["metadata"]["name"] == "homelab-apps":
        assert o["spec"]["sourceRepos"] == [
            "https://github.com/TusharSariya/aws-account-infra.git"
        ]
        assert o["spec"]["destinations"] == [
            {
                "server": "https://kubernetes.default.svc",
                "namespace": "homelab-services",
            }
        ]
        assert not o["spec"]["clusterResourceWhitelist"]
        continue
    if o["kind"] == "AppProject":
        assert not o["spec"]["sourceRepos"] and not o["spec"]["destinations"]
    if o["kind"] in ["Deployment", "StatefulSet"] and o["spec"].get("replicas", 1):
        pod = o["spec"]["template"]["spec"]
        assert pod["nodeSelector"] == {
            "kubernetes.io/hostname": "talos-cp-01",
            "node-role.kubernetes.io/control-plane": "",
        }
        assert pod["tolerations"] == [
            {
                "key": "node-role.kubernetes.io/control-plane",
                "operator": "Exists",
                "effect": "NoSchedule",
            }
        ]
        assert all("resources" in c for c in pod["containers"])
        assert (
            pod["containers"][0]["resources"]["requests"]["memory"]
            == {
                "argocd-redis": "32Mi",
                "argocd-server": "96Mi",
                "argocd-repo-server": "96Mi",
                "argocd-application-controller": "256Mi",
            }[o["metadata"]["name"]]
        )
print(
    "Main manifests: placement, storage, RBAC, budgets, isolation and vendor checks passed"
)

# Bind the narrowly scoped KSV-0056 exception to the reviewed routing surface.
destination = list(yaml.safe_load_all((ROOT / "argocd/destination.yaml").read_text()))
assert [o["kind"] for o in destination] == [
    "Secret",
    "Role",
    "RoleBinding",
    "Role",
    "RoleBinding",
]
_, observe, observe_binding, adopt, binding = destination
for o in destination[1:]:
    assert o["metadata"]["namespace"] == "homelab-services"
for r in observe["rules"]:
    assert set(r["verbs"]) <= {"get", "list", "watch"}
assert binding["roleRef"] == {
    "apiGroup": "rbac.authorization.k8s.io",
    "kind": "Role",
    "name": "argocd-adopt",
}
assert binding["subjects"] == [
    {
        "kind": "ServiceAccount",
        "name": "argocd-application-controller",
        "namespace": "argocd",
    }
]
assert (
    observe_binding["roleRef"]["name"]
    == observe["metadata"]["name"]
    == "argocd-observe"
)
assert adopt["metadata"]["name"] == "argocd-adopt"
apps = {
    "gemini-studio",
    "gemini-compression",
    "gemini-sync",
    "gemini-backup-monitor",
    "litellm",
    "open-webui",
}
expected_patches = {
    ("apps", "deployments"): apps,
    ("", "services"): apps - {"gemini-compression"},
    ("", "configmaps"): {"litellm-config", "open-webui-activity", "gemini-full-backup"},
    ("", "serviceaccounts"): {"gemini-studio"},
    ("", "persistentvolumeclaims"): {
        "gemini-catalog",
        "gemini-data",
        "open-webui-data",
    },
    ("networking.k8s.io", "ingresses"): {"gemini", "llm-chat"},
    ("networking.k8s.io", "networkpolicies"): apps,
}
assert len(adopt["rules"]) == len(expected_patches)
for rule in adopt["rules"]:
    assert rule["verbs"] == ["patch"]
    (group,) = rule["apiGroups"]
    (resource,) = rule["resources"]
    assert set(rule["resourceNames"]) == expected_patches.pop((group, resource))
assert not expected_patches

# Guard the named Argo patch grants even before the separate portal bootstrap.
runpy.run_path(str(ROOT / "argocd/portal/validate.py"))["check"]()
