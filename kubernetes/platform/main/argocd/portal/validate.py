"""Validate the dormant Backstage release against the namespace and Argo policies."""

import subprocess
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[4]


def check():
    app = yaml.safe_load((HERE.parent / "applications/backstage.yaml").read_text())
    assert app["metadata"] == {"name": "homelab-backstage", "namespace": "argocd"}
    spec = app["spec"]
    assert spec["syncPolicy"] == {
        "syncOptions": ["FailOnSharedResource=true", "Prune=false", "Delete=false"]
    }
    assert "operation" not in app and "ignoreDifferences" not in spec
    source = spec["source"]
    assert source["targetRevision"] == "REVIEWED_SHA"
    assert source["repoURL"] == "https://github.com/TusharSariya/aws-account-infra.git"
    assert source["path"] == "charts/homelab-backstage"
    settings = source["helm"]
    assert settings == {
        "releaseName": "homelab-backstage",
        "skipCrds": True,
        "valueFiles": [
            "../../config/environments/kubernetes/homelab/backstage-values.yaml"
        ],
    }
    chart = ROOT / source["path"]
    docs = list(
        yaml.safe_load_all(
            subprocess.check_output(
                [
                    "helm",
                    "template",
                    settings["releaseName"],
                    str(chart),
                    "-n",
                    "backstage",
                    "-f",
                    str(chart / settings["valueFiles"][0]),
                ]
            )
        )
    )
    resources = {
        "Deployment": "backstage-portal",
        "Service": "backstage-portal",
        "ServiceAccount": "backstage-portal",
        "Ingress": "backstage",
        "NetworkPolicy": "backstage-private",
    }
    assert len(docs) == len(resources)
    assert {o["kind"]: o["metadata"]["name"] for o in docs} == resources
    assert all(o["metadata"].get("namespace", "backstage") == "backstage" for o in docs)
    pod = next(o["spec"]["template"]["spec"] for o in docs if o["kind"] == "Deployment")
    assert pod["nodeSelector"] == {"kubernetes.io/hostname": "talos-cp-01"}
    assert (
        pod["serviceAccountName"] == "backstage-portal"
        and "imagePullSecrets" not in pod
    )
    assert pod["containers"][0]["resources"]["requests"]["memory"] == "352Mi"
    namespace, project, policy, *bindings = yaml.safe_load_all(
        (HERE / "bootstrap.yaml").read_text()
    )
    assert namespace["metadata"]["name"] == "backstage"
    assert project["metadata"]["name"] == spec["project"] == "homelab-portal"
    assert (
        project["spec"]["destinations"]
        == [spec["destination"]]
        == [{"server": "https://kubernetes.default.svc", "namespace": "backstage"}]
    )
    assert project["spec"]["sourceRepos"] == [source["repoURL"]]
    assert not project["spec"]["clusterResourceWhitelist"]
    assert {x["kind"] for x in project["spec"]["namespaceResourceWhitelist"]} == set(
        resources
    )
    assert policy["spec"]["egress"] == [
        {
            "toEntities": ["kube-apiserver"],
            "toPorts": [{"ports": [{"port": "6443", "protocol": "TCP"}]}],
        }
    ]
    assert len(bindings) == 8
    for item in bindings:
        assert item["metadata"]["namespace"] in {
            "backstage",
            "homelab-services",
            "monitoring",
            "argocd",
        }
        if item["kind"] == "Role":
            for rule in item["rules"]:
                assert set(rule["resources"]) <= {
                    "applications",
                    "pods",
                    "deployments",
                    "replicasets",
                    "services",
                    "ingresses",
                }
                assert set(rule["verbs"]) <= {"get", "list"}
                if item["metadata"]["namespace"] in {"argocd", "monitoring"}:
                    assert rule["verbs"] == ["get"] and rule["resourceNames"]
        else:
            assert (
                item["kind"] == "RoleBinding"
                and item["roleRef"]["name"] == "portal-observe"
            )
            assert item["subjects"] == [
                {
                    "kind": "ServiceAccount",
                    "namespace": "backstage",
                    "name": "backstage-portal",
                }
            ]
    role, binding = yaml.safe_load_all((HERE / "controller.yaml").read_text())
    assert role["kind"] == "Role" and binding["kind"] == "RoleBinding"
    assert (
        role["metadata"]
        == binding["metadata"]
        == {"name": "argocd-portal", "namespace": "backstage"}
    )
    assert binding["roleRef"] == {
        "apiGroup": "rbac.authorization.k8s.io",
        "kind": "Role",
        "name": "argocd-portal",
    }
    assert binding["subjects"] == [
        {
            "kind": "ServiceAccount",
            "namespace": "argocd",
            "name": "argocd-application-controller",
        }
    ]
    patches = set()
    groups = {
        "deployments": "apps",
        "replicasets": "apps",
        "ingresses": "networking.k8s.io",
        "networkpolicies": "networking.k8s.io",
    }
    for rule in role["rules"]:
        assert rule["resources"] and all(
            rule["apiGroups"] == [groups.get(resource, "")]
            for resource in rule["resources"]
        )
        assert set(rule["resources"]) <= {
            "pods",
            "events",
            "services",
            "serviceaccounts",
            "deployments",
            "replicasets",
            "ingresses",
            "networkpolicies",
        }
        if rule["verbs"] == ["patch"]:
            patches.update(
                (r, n) for r in rule["resources"] for n in rule["resourceNames"]
            )
        else:
            assert set(rule["verbs"]) <= {"get", "list", "watch"}
    assert patches == {
        ("deployments", "backstage-portal"),
        ("serviceaccounts", "backstage-portal"),
        ("services", "backstage-portal"),
        ("ingresses", "backstage"),
        ("networkpolicies", "backstage-private"),
    }
    print(
        "Backstage render, namespace, project, namespaced permissions and manual sync verified"
    )


if __name__ == "__main__":
    check()
