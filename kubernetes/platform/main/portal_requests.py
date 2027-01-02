"""Plan and reconcile three measured memory requests with resource-version checks."""

import argparse
import json
import os
import subprocess
import time

CHANGES = [
    ("argocd", "argocd-redis", "redis", "64Mi", "32Mi"),
    ("argocd", "argocd-repo-server", "argocd-repo-server", "128Mi", "96Mi"),
    ("monitoring", "prometheus", "prometheus", "288Mi", "224Mi"),
]


def check(ok):
    if not ok:
        raise RuntimeError("Unexpected platform state. Stop and inspect the rollout.")


def k(*args):
    return subprocess.check_output(
        [os.environ["KUBECTL"], *args], text=True, timeout=240
    )


def check_cluster():
    check(k("get", "--raw", "/readyz").strip() == "ok")
    apps = json.loads(
        k("-n", "argocd", "get", "applications.argoproj.io", "-o", "json")
    )["items"]
    check(
        {"homelab-llm-chat", "homelab-gemini-studio"}
        <= {a["metadata"]["name"] for a in apps}
    )
    for app in apps:
        check(
            not app.get("operation")
            and app["status"]["sync"]["status"] == "Synced"
            and app["status"]["health"]["status"] == "Healthy"
        )


def plan(change, rollback=False):
    ns, name, container, old, new = change
    if rollback:
        old, new = new, old
    obj = json.loads(k("-n", ns, "get", "deployment", name, "-o", "json"))
    meta = obj["metadata"]
    pod = obj["spec"]["template"]["spec"]
    check(
        obj["spec"]["replicas"] == 1
        and obj["status"].get("readyReplicas") == 1
        and obj["status"]["observedGeneration"] == meta["generation"]
        and pod["nodeSelector"]["kubernetes.io/hostname"] == "talos-cp-01"
    )
    (c,) = pod["containers"]
    check(c["name"] == container)
    current = c["resources"]["requests"]["memory"]
    check(current in (old, new))
    if current == new:
        return None
    path = "/spec/template/spec/containers/0/resources/requests/memory"
    patch = [
        {"op": "test", "path": "/metadata/uid", "value": meta["uid"]},
        {
            "op": "test",
            "path": "/metadata/resourceVersion",
            "value": meta["resourceVersion"],
        },
        {"op": "test", "path": path, "value": old},
        {"op": "replace", "path": path, "value": new},
    ]
    args = [
        "-n",
        ns,
        "patch",
        "deployment",
        name,
        "--type=json",
        "-p",
        json.dumps(patch),
        "-o",
        "json",
    ]
    preview = json.loads(k(*args, "--dry-run=server"))
    c["resources"]["requests"]["memory"] = new
    check(preview["spec"] == obj["spec"])
    print(name, current, "to", new, flush=True)
    return args


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=["plan", "apply", "rollback"])
    args = parser.parse_args()
    if args.operation != "plan":
        check(
            os.getenv("GITHUB_REF") == "refs/heads/main"
            and os.getenv("GITHUB_ACTIONS") == "true"
        )
    check_cluster()
    for change in CHANGES:
        ns, name, *_ = change
        command = plan(change, args.operation == "rollback")
        if args.operation == "plan" or not command:
            continue
        k(*command)
        k("-n", ns, "rollout", "status", "deployment/" + name, "--timeout=180s")
        time.sleep(10)
        check_cluster()
        check(plan(change, args.operation == "rollback") is None)


if __name__ == "__main__":
    main()
