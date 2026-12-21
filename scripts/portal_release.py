# /// script
# requires-python = ">=3.11"
# dependencies = ["PyYAML==6.0.3"]
# ///
"""First Backstage installation only. Run on protected main after capacity acceptance."""

import base64
import json
import os
import re
import sys
import time

import yaml

from argocd_release import ARGO, ROOT, api, github, healthy, kube, require, run

sys.path[:0] = [str(ARGO / "portal"), str(ARGO.parent)]
from argocd_capacity import quantity, requests  # noqa: E402
from validate import check  # noqa: E402

NAME = "homelab-backstage"
NS = "backstage"
ACCESS = [
    "p, dashboard, projects, get, homelab-portal, allow",
    "p, dashboard, applications, get, homelab-portal/homelab-backstage, allow",
    "p, release-ci, applications, get, homelab-portal/homelab-backstage, allow",
    "p, release-ci, applications, sync, homelab-portal/homelab-backstage, allow",
]


def objects(path):
    return list(yaml.safe_load_all((ARGO / path).read_text()))


def capacity(node, pods):
    require(
        node["metadata"]["name"] == "talos-cp-01"
        and not node["spec"].get("unschedulable"),
        "Wrong node or cordon",
    )
    conditions = {c["type"]: c["status"] for c in node["status"]["conditions"]}
    require(
        conditions["Ready"] == "True"
        and all(
            conditions[k] == "False"
            for k in ("MemoryPressure", "DiskPressure", "PIDPressure")
        ),
        "Node under pressure",
    )
    for resource, minimum in [("memory", 352 + 32 + 256), ("cpu", 150 + 10 + 200)]:
        available = quantity(node["status"]["allocatable"][resource], resource == "cpu")
        used = sum(
            requests(p, resource)
            for p in pods
            if p["status"]["phase"] not in ("Succeeded", "Failed")
        )
        require(
            available - used >= minimum, "Insufficient " + resource + " after reserve"
        )


def runtime(values):
    require(
        all(
            values.get(k) and values[k].strip() == values[k]
            for k in ("PGPASSWORD", "GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET")
        ),
        "Missing or malformed runtime credentials",
    )
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": "backstage-runtime", "namespace": NS},
        "type": "Opaque",
        "stringData": {
            "PGHOST": "aws-2-us-east-1.pooler.supabase.com",
            "PGUSER": "portal_runtime.bsgsghhqcveikeciqbgl",
            "PG_CA_PEM": (ROOT / "platform/databases/prod-ca-2021.crt").read_text(),
            **{
                key: values[key]
                for key in ("PGPASSWORD", "GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET")
            },
        },
    }


def changes(cluster, rbac, settings):
    target = objects("destination.yaml")[0]["stringData"]
    require(
        target["namespaces"] == "homelab-services,backstage"
        and target["clusterResources"] == "false",
        "Invalid cluster scope",
    )
    before = {k: base64.b64decode(v).decode() for k, v in cluster["data"].items()}
    require(before == {**target, "namespaces": "homelab-services"}, "Destination drift")
    policy = settings["policy.csv"].splitlines()
    require(
        policy[-4:] == ACCESS
        and policy[:-4] == rbac["data"]["policy.csv"].splitlines()
        and rbac["data"]["policy.default"] == settings["policy.default"],
        "RBAC drift",
    )
    return [
        (
            "secret",
            "homelab-services",
            cluster,
            "namespaces",
            base64.b64encode(target["namespaces"].encode()).decode(),
        ),
        ("configmap", "argocd-rbac-cm", rbac, "policy.csv", settings["policy.csv"]),
    ]


def patch(change, dry):
    kind, name, live, key, value = change
    body = [
        {
            "op": "test",
            "path": "/metadata/resourceVersion",
            "value": live["metadata"]["resourceVersion"],
        },
        {"op": "replace", "path": "/data/" + key, "value": value},
    ]
    kube(
        "patch",
        kind,
        name,
        "--type=json",
        "-p",
        json.dumps(body),
        "--dry-run=" + ("server" if dry else "none"),
        ns="argocd",
    )


def create(obj):
    # Suppress kubectl output, including admission diagnostics. No last-applied Secret.
    run(
        "kubectl",
        "create",
        "--request-timeout=30s",
        "-f",
        "-",
        "-o",
        "name",
        data=json.dumps(obj).encode(),
    )


def check_access():
    for namespace in (NS, "homelab-services", "monitoring", "argocd"):
        for resource, verb in (
            ("secrets", "get"),
            ("secrets", "list"),
            ("pods/log", "get"),
            ("pods/exec", "create"),
            ("services/proxy", "get"),
            ("deployments", "patch"),
        ):
            name, _, sub = resource.partition("/")
            attrs = {
                "namespace": namespace,
                "group": "apps" if name == "deployments" else "",
                "resource": name,
                "subresource": sub,
                "verb": verb,
            }
            obj = {
                "apiVersion": "authorization.k8s.io/v1",
                "kind": "SubjectAccessReview",
                "spec": {
                    "user": "system:serviceaccount:backstage:backstage-portal",
                    "groups": [
                        "system:authenticated",
                        "system:serviceaccounts",
                        "system:serviceaccounts:backstage",
                    ],
                    "resourceAttributes": attrs,
                },
            }
            result = json.loads(
                run(
                    "kubectl",
                    "create",
                    "-f",
                    "-",
                    "-o",
                    "json",
                    data=json.dumps(obj).encode(),
                )
            )["status"]
            require(
                result["allowed"] is False and not result.get("evaluationError"),
                "Unsafe portal access",
            )


def retain_main(token, sha):
    rules = [
        github(token, "rulesets/" + str(r["id"]))
        for r in github(token, "rulesets")
        if r["target"] == "tag" and r["enforcement"] == "active"
    ]
    require(
        any(
            r["conditions"].get("ref_name")
            == {"include": ["refs/tags/homelab-release-*"], "exclude": []}
            and {"update", "deletion"} <= {x["type"] for x in r["rules"]}
            and not r.get("bypass_actors")
            for r in rules
        ),
        "Missing release tag protection",
    )
    ref = "tags/homelab-release-" + sha
    if not github(token, "git/matching-refs/" + ref):
        github(token, "git/refs", "-f", "ref=refs/" + ref, "-f", "sha=" + sha)
    require(github(token, "git/ref/" + ref)["object"]["sha"] == sha, "Tag mismatch")


def verify_trial(issue):
    require(
        issue["state"] == "closed" and issue["state_reason"] == "completed",
        "Capacity and pressure acceptance is outstanding",
    )


def verify_plan(plan, sha):
    require(
        plan["event"] == "workflow_dispatch"
        and plan["conclusion"] == "success"
        and plan["path"] == ".github/workflows/portal-release.yml"
        and plan["head_branch"] == "main"
        and plan["head_sha"] == sha
        and plan["display_title"] == "Portal plan at " + sha
        and plan["actor"]["login"] == "TusharSariya",
        "Wrong or unsuccessful plan",
    )


def main():
    env = os.environ
    secret = runtime(
        {
            "PGPASSWORD": env.pop("PGPASSWORD"),
            "GITHUB_CLIENT_ID": env.pop("PORTAL_CLIENT_ID"),
            "GITHUB_CLIENT_SECRET": env.pop("PORTAL_CLIENT_SECRET"),
        }
    )
    token, argo = env.pop("GH_TOKEN"), env.pop("ARGOCD_AUTH_TOKEN")
    sha = env["GITHUB_SHA"]
    operation = env["OPERATION"]
    require(
        operation in ("plan", "bootstrap")
        and env["GITHUB_REF"] == "refs/heads/main"
        and env["GITHUB_EVENT_NAME"] == "workflow_dispatch"
        and env["GITHUB_ACTOR"] == "TusharSariya",
        "Protected dispatch only",
    )
    require(
        re.fullmatch("[0-9a-f]{40}", sha)
        and sha
        == env["REVIEWED_SHA"]
        == github(token, "git/ref/heads/main")["object"]["sha"],
        "Stale revision",
    )
    verify_trial(github(token, "issues/378"))
    require(sys.flags.optimize == 0, "Validation requires assertions")
    check()
    capacity(
        kube("get", "node", "talos-cp-01"),
        kube("get", "pods", "-A", "--field-selector=spec.nodeName=talos-cp-01", ns="")[
            "items"
        ],
    )
    require(
        not kube("get", "ns", NS, "--ignore-not-found"), "Namespace already present"
    )
    apps = kube("get", "applications.argoproj.io", ns="argocd")["items"]
    require(
        {a["metadata"]["name"] for a in apps}
        == {"homelab-gemini-studio", "homelab-llm-chat"}
        and all(healthy(a, a["spec"]["source"]["targetRevision"]) for a in apps),
        "Unexpected applications or drift",
    )
    user = api(argo)
    require(
        user.get("loggedIn") and user.get("username") == "release-ci",
        "Invalid Argo identity",
    )
    app = objects("applications/backstage.yaml")[0]
    app["spec"]["source"]["targetRevision"] = sha
    settings = next(
        x["data"]
        for x in yaml.safe_load_all(run("kubectl", "kustomize", str(ARGO)))
        if x["kind"] == "ConfigMap" and x["metadata"]["name"] == "argocd-rbac-cm"
    )
    updates = changes(
        kube("get", "secret", "homelab-services", ns="argocd"),
        kube("get", "configmap", "argocd-rbac-cm", ns="argocd"),
        settings,
    )
    for update in updates:
        patch(update, True)
    base = objects("portal/bootstrap.yaml") + objects("portal/controller.yaml")
    for obj in base:
        if obj["metadata"].get("namespace") != NS:
            run(
                "kubectl",
                "create",
                "--dry-run=server",
                "-f",
                "-",
                data=json.dumps(obj).encode(),
            )
    workload = list(
        yaml.safe_load_all(
            run(
                "helm",
                "template",
                NAME,
                str(ROOT / "charts/homelab-backstage"),
                "-n",
                NS,
                "-f",
                str(
                    ROOT
                    / "config/environments/kubernetes/homelab/backstage-values.yaml"
                ),
            )
        )
    )
    print(
        "Create dedicated portal namespace, project, isolation, observer and controller grants. Extend Argo namespace and four grants."
    )
    for obj in workload:
        require(
            obj["metadata"].setdefault("namespace", NS) == NS,
            "Unexpected chart namespace",
        )
        print("Create", NS, obj["kind"], obj["metadata"]["name"])
    if operation == "plan":
        return
    plan_id = env["PLAN_ID"]
    require(re.fullmatch(r"[0-9]+", plan_id), "Missing plan run")
    verify_plan(github(token, "actions/runs/" + plan_id), sha)
    require(
        github(token, "git/ref/heads/main")["object"]["sha"] == sha,
        "Main changed during preflight",
    )
    retain_main(token, sha)
    for obj in base:
        create(obj)
    check_access()
    for update in updates:
        patch(update, False)
    create(secret)
    for kind in ("NetworkPolicy", "ServiceAccount", "Service", "Deployment", "Ingress"):
        create(next(o for o in workload if o["kind"] == kind))
    create(app)
    deadline = time.monotonic() + 480
    while time.monotonic() < deadline:
        live = kube("get", "applications.argoproj.io", NAME, ns="argocd")
        require(
            live["spec"] == app["spec"]
            and not live.get("operation")
            and not live["metadata"].get("finalizers"),
            "Unsafe Application drift",
        )
        if live.get("status", {}).get("sync", {}).get("revision") == sha:
            break
        time.sleep(5)
    else:
        raise RuntimeError("Argo comparison timeout")
    api(
        argo,
        NAME,
        {
            "revision": sha,
            "prune": False,
            "dryRun": False,
            "syncOptions": {"items": app["spec"]["syncPolicy"]["syncOptions"]},
        },
    )
    while time.monotonic() < deadline:
        live = kube("get", "applications.argoproj.io", NAME, ns="argocd")
        if healthy(live, sha):
            print("Portal synchronized and healthy at", sha)
            return
        require(
            live.get("status", {}).get("operationState", {}).get("phase")
            not in ("Error", "Failed"),
            "Argo sync failed",
        )
        time.sleep(5)
    raise RuntimeError("Portal readiness timeout")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        import traceback

        print(
            [
                (frame.name, frame.lineno)
                for frame in traceback.extract_tb(error.__traceback__)
            ]
        )
        raise SystemExit(
            "Protected portal release failed: " + type(error).__name__
        ) from None
