#!/usr/bin/env python3
"""Review and initialize the first finite Gemini recovery ledger."""

import argparse
import base64
import copy
import hashlib
import json
import os
import re
import runpy
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

import argocd_release as ar
import gemini_legacy_release as studio
from main_cluster_guard import SERVICE_HOST, service_node

ROOT = Path(__file__).resolve().parent
STORAGE = runpy.run_path(str(ROOT / "gemini-physical-storage-execution.py"))
NAMESPACE = studio.NS
CLAIM = "gemini-catalog"
CLAIMS = (CLAIM, "gemini-data")
PULL_SECRET = "gemini-ghcr"
RUN_LABEL = "homelab.tfdraw.dev/gemini-ledger-run"
GATE = "homelab.tfdraw.dev/review-ledger-mount"
SOURCE = "bf3c3c630bcd3c6beba4419d542c288884fd9ffc"
IMAGE = "ghcr.io/tusharsariya/gemini-studio@sha256:3f56148eb8d3e8856322d177c1e537d00a407aa59403498e14bb0e19e8578d90"
LEDGER = "/recovery-budget"
CODE = ROOT / "gemini-recovery-ledger.cjs"
PHASE = "plan"
DEFAULT_POD = {
    "dnsPolicy": "None", "schedulerName": "default-scheduler",
    "priority": 0, "preemptionPolicy": "PreemptLowerPriority",
    "serviceAccount": "default",
    "tolerations": [
        {"key": "node.kubernetes.io/" + key, "operator": "Exists",
         "effect": "NoExecute", "tolerationSeconds": 300}
        for key in ("not-ready", "unreachable")
    ],
}


def require(ok):
    if not ok:
        raise ValueError("Protected ledger precondition did not verify")


def strict_object(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def timestamp(value):
    require(type(value) is str and re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,3})?Z",
        value,
    ))
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return (parsed - datetime(1970, 1, 1, tzinfo=timezone.utc)) // timedelta(milliseconds=1)


def budget(raw, now):
    require(0 < len(raw) <= 4096)
    plan = json.loads(raw.decode("utf-8"), object_pairs_hook=strict_object)
    counters = {"retainedBytes", "usedAndReservedPutClass", "generationBytes", "generationAttempts", "stateAttempts"}
    require(type(plan) is dict and set(plan) == counters | {"startsAt", "endsAt", "incremental"})
    incremental = plan["incremental"]
    require(type(incremental) is dict and set(incremental) == {"chunkBytes", "chunkPuts"})
    require(all(type(plan[k]) is int and plan[k] >= 0 for k in counters))
    require(all(type(v) is int and v > 0 for v in incremental.values()))
    starts, ends = timestamp(plan["startsAt"]), timestamp(plan["endsAt"])
    lifetime = ends - starts
    hour = 3600000
    require(now < ends and starts - now <= 24 * hour and 0 < lifetime <= 7 * 24 * hour)
    generations, states = plan["generationAttempts"], plan["stateAttempts"]
    require(0 < plan["generationBytes"] <= 2_000_000_000 and states >= 2 and
            generations >= (lifetime + 12 * hour - 1) // (12 * hour) + 1)
    manifest, marker = 4 * 1024**2, 4096
    storage = manifest * generations + marker * states + incremental["chunkBytes"]
    puts = generations + states + incremental["chunkPuts"]
    reads = 384 * (2 * generations + (lifetime + 6 * hour - 1) // (6 * hour) + 2)
    reads += 2 * ((lifetime + hour // 2 - 1) // (hour // 2)) + 1
    require(storage <= 2_000_000_000 and plan["retainedBytes"] + storage <= 10_000_000_000 and
            plan["usedAndReservedPutClass"] + puts + 2 * 48 * 31 <= 10_000 and reads <= 20_000)
    return plan, {"starts": starts, "ends": ends, "bytes": storage, "puts": puts,
                  "generation": {"bytes": manifest, "puts": 1}, "getClass": reads}


def sha(data):
    return hashlib.sha256(STORAGE["canonical"](data)).hexdigest()


def name(run):
    return "gemini-ledger-" + run


def resources(run, node, payload):
    def obj(api, kind, body):
        return {"apiVersion": api, "kind": kind, "metadata": {
            "name": name(run), "namespace": NAMESPACE, "labels": {RUN_LABEL: run},
        }, **body}

    policy = obj("networking.k8s.io/v1", "NetworkPolicy", {"spec": {
        "podSelector": {"matchLabels": {RUN_LABEL: run}},
        "policyTypes": ["Ingress", "Egress"],
    }})
    encoded = base64.b64encode(STORAGE["canonical"](payload)).decode("ascii")
    pod = obj("v1", "Pod", {"spec": {
        "schedulingGates": [{"name": GATE}], "nodeSelector": {
            "kubernetes.io/hostname": node, "homelab.tfdraw.dev/worker-role": SERVICE_HOST,
            "homelab.tfdraw.dev/storage": "local-primary",
        },
        "restartPolicy": "Never", "activeDeadlineSeconds": 90, "terminationGracePeriodSeconds": 5,
        "automountServiceAccountToken": False, "enableServiceLinks": False, "serviceAccountName": "default",
        "dnsPolicy": "None", "dnsConfig": {"nameservers": ["127.0.0.1"]},
        "securityContext": {"runAsNonRoot": True, "runAsUser": 1000, "runAsGroup": 1000,
                            "seccompProfile": {"type": "RuntimeDefault"}},
        "imagePullSecrets": [{"name": PULL_SECRET}],
        "containers": [{
            "name": "initialize", "image": IMAGE, "imagePullPolicy": "IfNotPresent",
            "workingDir": "/app", "command": ["node", "--import", "tsx", "-e", CODE.read_text() + "\nmain();"],
            "env": [{"name": "TSX_DISABLE_CACHE", "value": "1"}],
            "args": [encoded, sha(payload)], "terminationMessagePath": "/dev/termination-log",
            "terminationMessagePolicy": "File",
            "resources": {"requests": {"cpu": "25m", "memory": "64Mi"},
                          "limits": {"cpu": "250m", "memory": "256Mi"}},
            "securityContext": {"readOnlyRootFilesystem": True, "allowPrivilegeEscalation": False,
                                "capabilities": {"drop": ["ALL"]}},
            "volumeMounts": [{"name": "budget", "mountPath": LEDGER, "subPath": "recovery-budget"}],
        }],
        "volumes": [{"name": "budget", "persistentVolumeClaim": {"claimName": CLAIM}}],
    }})
    return policy, pod


def legacy_query(kube, _get, kind, *args):
    if len(args) == 2 and args[0] == "-l":
        return {"items": kube.list(kind, NAMESPACE, selector=args[1])}
    require(len(args) == 1)
    return kube.get(kind, args[0], NAMESPACE)


def binding(kube, claim, node):
    pvc = kube.get("pvc", claim, NAMESPACE)
    meta, spec = pvc["metadata"], pvc["spec"]
    pv = kube.get("pv", spec["volumeName"])
    pmeta, pspec = pv["metadata"], pv["spec"]
    ref = pspec["claimRef"]
    terms = pspec["nodeAffinity"]["required"]["nodeSelectorTerms"]
    annotations = meta.get("annotations", {})
    require(meta["name"] == claim and meta["namespace"] == NAMESPACE and meta["uid"] and pmeta["uid"] and
            not meta.get("deletionTimestamp") and not pmeta.get("deletionTimestamp") and
            (ref["namespace"], ref["name"], ref["uid"]) == (NAMESPACE, claim, meta["uid"]) and
            annotations.get("helm.sh/resource-policy") == "keep" and
            {"Prune=false", "Delete=false"} <= set(annotations.get("argocd.argoproj.io/sync-options", "").split(",")) and
            pvc["status"]["phase"] == pv["status"]["phase"] == "Bound" and
            spec["storageClassName"] == pspec["storageClassName"] == "worker-local-retain" and
            spec["accessModes"] == pspec["accessModes"] == ["ReadWriteOnce"] and
            pspec["persistentVolumeReclaimPolicy"] == "Retain" and terms and all(
                {"key": "kubernetes.io/hostname", "operator": "In", "values": [node]}
                in term.get("matchExpressions", []) for term in terms))
    location = (pspec.get("local") or pspec.get("hostPath") or {})["path"]
    require(re.fullmatch(r"/var/mnt/local-path-provisioner/[a-z0-9][a-z0-9_-]{0,190}", location))
    return {"pvc": meta["uid"], "pv": pmeta["uid"], "volume": pmeta["name"], "path": location}


def observations(kube, *, own_pod=None):
    node, _ = service_node()
    actual_node = kube.get("node", node)
    meta, status = actual_node["metadata"], actual_node["status"]
    STORAGE["CANARY"]["verify_node"](node, actual_node)
    require(meta["uid"] and status["nodeInfo"]["systemUUID"] and
            meta["labels"]["homelab.tfdraw.dev/worker-role"] == SERVICE_HOST and
            meta["labels"]["homelab.tfdraw.dev/storage"] == "local-primary" and
            not {"homelab.tfdraw.dev/power-operation", "homelab.tfdraw.dev/power-intent"} &
            meta.get("annotations", {}).keys())
    claims = {claim: binding(kube, claim, node) for claim in CLAIMS}
    require(claims[CLAIM]["path"] != claims["gemini-data"]["path"])

    app = kube.get("applications.argoproj.io", "homelab-gemini-studio", "argocd")
    revision = app["spec"]["source"]["targetRevision"]
    require(re.fullmatch(r"[0-9a-f]{40}", revision) and app["metadata"]["uid"] and
            not app["metadata"].get("deletionTimestamp") and
            app["spec"] == ar.application("gemini", revision)["spec"] and ar.healthy(app, revision))
    chart = yaml.safe_load(ar.gemini_values().read_text())
    require(chart["sourceRevision"] == SOURCE and chart["images"]["web"] == IMAGE and chart["compact"] is True and
            chart["node"] == node and chart["fullBackup"]["enabled"] is False and
            not chart["migration"] and not chart.get("portable"))
    roles = {}
    for deployment, role in zip(studio.NAMES, ("web", "compression", "sync"), strict=True):
        live = kube.get("deployment", deployment, NAMESPACE)
        expected = {"web": 1, "sync": 1, "compression": chart["compressionReplicas"]}[role]
        spec = live["spec"]
        roles[deployment] = studio.role_snapshot(live, live, after=True)
        require(spec["replicas"] == expected and roles[deployment]["node"] == node and
                roles[deployment]["images"] == {role: chart["images"][role]} and
                not live["metadata"].get("deletionTimestamp") and
                not any(env["name"].startswith(("STUDIO_FULL_BACKUP_", "STUDIO_BACKUP_", "STUDIO_INCREMENTAL_BACKUP"))
                        for container in spec["template"]["spec"]["containers"]
                        for env in container.get("env", [])))
    query = lambda *args: legacy_query(kube, *args)
    studio.verify_pods(query, roles)
    require(kube.get("deployment", "gemini-backup-monitor", NAMESPACE, ignore=True) is None)
    pods = studio.nonterminal_pods(kube.list("pods", NAMESPACE))
    consumers = []
    for pod in pods:
        spec = pod["spec"]
        if own_pod and pod["metadata"]["uid"] == own_pod:
            continue
        require(pod["metadata"].get("labels", {}).get("app") != "gemini-backup-monitor")
        volume_names = {v["name"]: v["persistentVolumeClaim"]["claimName"] for v in spec.get("volumes", [])
                        if v.get("persistentVolumeClaim", {}).get("claimName") in CLAIMS}
        if volume_names:
            require(set(volume_names.values()) == {CLAIM} and
                    pod["metadata"].get("labels", {}).get("app") == "gemini-studio" and
                    spec.get("nodeName") == node and not spec.get("initContainers") and
                    not spec.get("ephemeralContainers"))
            mounts = {(m.get("mountPath"), m.get("subPath")) for c in spec["containers"]
                      for m in c.get("volumeMounts", []) if m["name"] in volume_names and not m.get("subPathExpr")}
            raw_mounts = [m for c in spec["containers"] for m in c.get("volumeMounts", []) if m["name"] in volume_names]
            require(len(raw_mounts) == 2 and not any(c.get("volumeDevices") for c in spec["containers"]) and
                    mounts == {("/app/generated-images", "generated-images"), ("/app/saved-chats", "saved-chats")})
            consumers.append(pod["metadata"]["uid"])
    require(len(consumers) == 1)
    lease, gateway, owner = studio.observe(query)
    a = lease["metadata"]["annotations"]
    sample = json.loads(a[studio.STATUS])
    now = time.time()
    at = sample["at"]
    renew = studio.renewed(lease, now)
    require(not a.get(studio.DRAIN) and a.get(studio.ACTIVE) == "0" and not sample.get("drained") and
            type(at) in (int, float) and renew is not None and now - 20 <= at <= renew and
            all(type(sample.get(k)) is int and sample[k] == 0 for k in ("runs", "pending", "background")) and
            gateway["spec"]["selector"] == studio.OPEN and studio.serving_endpoints(query, studio.GATEWAY) == [owner])
    return {"node": node, "nodeUID": meta["uid"], "nodeSystem": status["nodeInfo"]["systemUUID"],
            "claims": claims, "application": (app["metadata"]["uid"], revision),
            "workloads": roles, "webPod": consumers[0], "gateway": studio.identity(lease, gateway, owner)}


def review(kube, run, revision, raw):
    require(re.fullmatch(r"[0-9a-f]{32}", run) and re.fullmatch(r"[0-9a-f]{40}", revision))
    trial, limits = budget(raw, time.time_ns() // 1_000_000)
    evidence = observations(kube)
    volume_directory = Path(evidence["claims"][CLAIM]["path"]).name
    payload = {"volumeDirectory": volume_directory, "budget": trial, "limits": limits}
    policy, pod = resources(run, evidence["node"], payload)
    require(not kube.get("networkpolicy", name(run), NAMESPACE, ignore=True) and
            not kube.get("pod", name(run), NAMESPACE, ignore=True) and
            not kube.list("pods", NAMESPACE, selector=f"{RUN_LABEL}={run}"))
    STORAGE["check_isolation"](kube, NAMESPACE, (), smoke=[pod])
    return {"source": SOURCE, "revision": revision, "run": run, "evidence": evidence,
            "payloadDigest": sha(payload), "policy": policy, "pod": pod}


def metadata_matches(actual, expected):
    meta = actual["metadata"]
    require(all(meta.get(k) == v for k, v in expected["metadata"].items()) and
            not meta.get("deletionTimestamp") and not meta.get("ownerReferences") and
            not meta.get("finalizers"))


def inspect_pod(actual, expected, *, scheduled=False):
    metadata_matches(actual, expected)
    require(not actual["metadata"].get("annotations"))
    spec = copy.deepcopy(actual["spec"])
    target = copy.deepcopy(expected["spec"])
    if scheduled:
        require(spec.pop("nodeName") == target["nodeSelector"]["kubernetes.io/hostname"])
        target.pop("schedulingGates")
    for key, value in DEFAULT_POD.items():
        if key in spec and key not in target:
            require(spec.pop(key) == value)
    require(spec == target)


def inspect_policy(actual, expected):
    metadata_matches(actual, expected)
    require(actual["spec"] == expected["spec"])


def delete_owned(kube, run, kind, uid):
    endpoint = {
        "pod": f"/api/v1/namespaces/{NAMESPACE}/pods",
        "networkpolicy": f"/apis/networking.k8s.io/v1/namespaces/{NAMESPACE}/networkpolicies",
    }[kind]
    n = name(run)
    for attempt in range(3):
        obj = kube.get(kind, n, NAMESPACE, ignore=True)
        if not obj:
            return
        meta = obj["metadata"]
        require(meta["name"] == n and meta["namespace"] == NAMESPACE and meta["uid"] == uid and
                meta["labels"][RUN_LABEL] == run and meta["resourceVersion"] and uid)
        try:
            kube.call("delete", "--raw", f"{endpoint}/{n}", "-f", "-", document={
                "apiVersion": "v1", "kind": "DeleteOptions",
                "preconditions": {"uid": uid, "resourceVersion": meta["resourceVersion"]},
            })
        except RuntimeError:
            if attempt == 2:
                raise
        else:
            break
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        obj = kube.get(kind, n, NAMESPACE, ignore=True)
        if not obj:
            return
        require(obj["metadata"]["uid"] == uid)
        time.sleep(1)
    raise ValueError("Owned resource cleanup did not verify")


def activate(kube, pod, uid):
    n = pod["metadata"]["name"]
    result = kube.get("pod", n, NAMESPACE)
    inspect_pod(result, pod)
    meta = result["metadata"]
    require(meta["uid"] == uid and meta["resourceVersion"])
    kube.call("patch", "pod", n, "-n", NAMESPACE, "--type=json", "-p", json.dumps([
        {"op": "test", "path": "/metadata/uid", "value": uid},
        {"op": "test", "path": "/metadata/resourceVersion", "value": meta["resourceVersion"]},
        {"op": "test", "path": "/spec/schedulingGates", "value": [{"name": GATE}]},
        {"op": "remove", "path": "/spec/schedulingGates"},
    ]))


def wait_for_receipt(kube, plan, uid):
    deadline = time.monotonic() + 125
    expected = plan["pod"]
    while time.monotonic() < deadline:
        pod = kube.get("pod", expected["metadata"]["name"], NAMESPACE)
        require(pod["metadata"]["uid"] == uid)
        phase = pod["status"].get("phase")
        if phase == "Failed":
            raise ValueError("Initializer failed; inspect the isolated path before retrying")
        if phase == "Succeeded":
            inspect_pod(pod, expected, scheduled=True)
            [container] = pod["status"]["containerStatuses"]
            stopped = container["state"]["terminated"]
            require(container["name"] == "initialize" and container["restartCount"] == 0 and
                    container["imageID"].rsplit("@", 1)[-1] == IMAGE.rsplit("@", 1)[1] and stopped["exitCode"] == 0 and
                    stopped["message"] == "ledger-installed:" + plan["payloadDigest"])
            return
        time.sleep(2)
    raise ValueError("Initializer did not verify within its deadline")


def require_hold(kube, hold, ci_run):
    lease = kube.get("lease", hold["name"], "homelab-platform")
    metadata = lease["metadata"]
    require(lease["spec"]["holderIdentity"] == f"github-{ci_run}" and metadata["uid"] == hold["uid"] and
            hold["hosts"] == SERVICE_HOST and
            metadata["labels"]["homelab.tfdraw.dev/power-hold"] == "true" and
            metadata["annotations"]["homelab.tfdraw.dev/hosts"] == SERVICE_HOST)


def execute(kube, plan, expected_digest, manage_hold, run_id):
    global PHASE
    STORAGE["require_reviewed_digest"](sha(plan), expected_digest)
    run, policy, pod = plan["run"], plan["policy"], plan["pod"]
    PHASE = "admission-review"
    inspect_policy(kube.create(policy, dry_run=True), policy)
    inspect_pod(kube.create(pod, dry_run=True), pod)
    PHASE = "power-hold"
    hold = manage_hold("acquire")
    require_hold(kube, hold, run_id)
    prior = plan["evidence"]
    uid = None
    policy_uid = None
    create_attempted = False
    try:
        PHASE = "isolated-staging"
        require(observations(kube) == prior)
        actual = kube.create(policy)
        policy_uid = actual["metadata"]["uid"]
        inspect_policy(actual, policy)
        policies = {name(run): actual}
        STORAGE["check_isolation"](kube, NAMESPACE, (), policies, smoke=[pod])
        create_attempted = True
        actual = kube.create(pod)
        uid = actual["metadata"]["uid"]
        require(uid)
        inspect_pod(actual, pod)
        require(observations(kube, own_pod=uid) == prior)
        require_hold(kube, hold, run_id)
        STORAGE["check_isolation"](kube, NAMESPACE, (), policies, smoke=[pod])
        PHASE = "initialize"
        activate(kube, pod, uid)
        wait_for_receipt(kube, plan, uid)
        PHASE = "post-install-verification"
        require(observations(kube, own_pod=uid) == prior)
        require_hold(kube, hold, run_id)
        STORAGE["check_isolation"](kube, NAMESPACE, (), policies, smoke=[pod])
    finally:
        # Never remove isolation for a Pod that might have been created by a
        # request whose outcome is unknown. Keep the worker hold on every failure.
        if uid:
            delete_owned(kube, run, "pod", uid)
        if policy_uid and (not create_attempted or uid):
            delete_owned(kube, run, "networkpolicy", policy_uid)
    PHASE = "release-hold"
    require_hold(kube, hold, run_id)
    manage_hold("release")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("plan", "apply"))
    parser.add_argument("--run", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--reviewed-digest", default="")
    parser.add_argument("--budget", type=Path, required=True)
    parser.add_argument("--kubeconfig", type=Path, required=True)
    parser.add_argument("--kubectl", type=Path, required=True)
    args = parser.parse_args()
    try:
        os.umask(0o077)
        require(os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("GITHUB_REF") == "refs/heads/main" and
                os.environ.get("GITHUB_SHA") == args.revision and
                os.environ.get("GITHUB_REPOSITORY") == "TusharSariya/aws-account-infra" and
                os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch")
        ci_run = os.environ["GITHUB_RUN_ID"]
        require(ci_run.isascii() and ci_run.isdecimal() and not args.budget.is_symlink() and
                args.budget.is_file() and args.budget.stat().st_mode & 0o077 == 0)
        kube = STORAGE["Kube"](str(args.kubectl), str(args.kubeconfig))
        with args.budget.open("rb") as stream:
            plan = review(kube, args.run, args.revision, stream.read(4097))
        if args.operation == "plan":
            require(not args.reviewed_digest)
            print(json.dumps({"digest": sha(plan), "image": IMAGE, "source": SOURCE,
                              "scope": "first finite incremental ledger only"}))
            return

        def manage_hold(action):
            import subprocess
            receipt = args.kubeconfig.with_name("ledger-power-hold.json")
            env = {**os.environ, "PATH": str(args.kubectl.parent) + os.pathsep + os.environ["PATH"]}
            cmd = [sys.executable, str(ROOT / "homelab-power-hold.py"), action,
                   "--kubeconfig", str(args.kubeconfig), "--receipt", str(receipt)]
            if action == "acquire":
                cmd += ["--hosts", "services", "--wait"]
            result = subprocess.run(cmd, env=env, capture_output=True, timeout=1230)
            require(result.returncode == 0)
            return json.loads(receipt.read_text()) if action == "acquire" else None

        execute(kube, plan, args.reviewed_digest, manage_hold, ci_run)
        print("PASS: first finite recovery ledger installed and verified")
    except Exception:
        print(f"Recovery ledger operation blocked at {PHASE}; inspect before retrying", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
