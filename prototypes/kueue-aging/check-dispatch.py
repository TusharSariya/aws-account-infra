import argparse
import hashlib
import json
import subprocess
import time
import yaml
from datetime import UTC, datetime
from pathlib import Path
from homelab_capacity import gemini_dispatch as d
from homelab_capacity.aging import Thresholds, observe_batch_protection
from homelab_capacity.aging_quota import reconcile_native_aging
from homelab_capacity.journal import Journal
from homelab_capacity.kube import Kube
from homelab_capacity.kueue import admission_patch


parser = argparse.ArgumentParser(
    description="Test native Gemini dispatch on a fresh disposable Kind cluster"
)
parser.add_argument("--kubeconfig", required=True)
parser.add_argument("--manifest", required=True, type=Path)
parser.add_argument("--templates", required=True, type=Path)
parser.add_argument("--journal", required=True, type=Path)
args = parser.parse_args()
cfg = args.kubeconfig
assert not args.journal.exists(), "Use a new local journal directory"
context = "kind-gs-native-dispatch"


def cmd(*args, body=None, actor=None):
    command = ["kubectl", "--kubeconfig", cfg, "--context", context, *args]
    if actor:
        command.extend(["--as", actor])
    p = subprocess.run(
        command,
        input=json.dumps(body) if body else None,
        text=True,
        capture_output=True,
        timeout=20,
    )
    if p.returncode:
        raise RuntimeError(p.stderr)
    return p.stdout


def get(*args):
    return json.loads(cmd("get", *args, "-o", "json"))


def apply(docs):
    cmd("apply", "-f", "-", body={"apiVersion": "v1", "kind": "List", "items": docs})


def wait(fn):
    end = time.time() + 35
    while time.time() < end:
        if result := fn():
            return result
        time.sleep(0.2)
    raise RuntimeError("fixture timeout")


def obj(kind, name, api="v1", ns=None, **fields):
    return {
        "kind": kind,
        "apiVersion": api,
        "metadata": {"name": name, **({"namespace": ns} if ns else {})},
        **fields,
    }


node = "gs-native-dispatch-control-plane"
assert get("nodes")["items"][0]["metadata"]["name"] == node
ns = d.NAMESPACE
apply(
    [
        obj("Namespace", n)
        for n in (ns, d.CONTROL, "homelab-models", "homelab-jobs", "arc-runners")
    ]
)
cmd("label", "node", node, "homelab.tfdraw.dev/stateless-compute=true", "--overwrite")
objects = [x for x in yaml.safe_load_all(args.manifest.read_text()) if x]
kinds = {
    "AdmissionCheck",
    "ValidatingAdmissionPolicy",
    "ValidatingAdmissionPolicyBinding",
    "ResourceFlavor",
    "ClusterQueue",
    "Cohort",
    "LocalQueue",
    "PriorityClass",
    "WorkloadPriorityClass",
}
selected = [
    x
    for x in objects
    if x["kind"] in kinds
    and (
        not x["kind"].startswith("ValidatingAdmission")
        or x["metadata"]["name"]
        in ("homelab-gemini-job-admission", "homelab-gemini-job-pod-admission")
    )
]
selected += [
    x for x in objects if x["metadata"]["name"] == "homelab-native-aging-grant"
]
for x in selected:
    if x["kind"] == "ResourceFlavor" and x["metadata"]["name"].startswith(
        "homelab-secondary"
    ):
        x["spec"]["nodeLabels"]["kubernetes.io/hostname"] = node
apply(selected)
cmd(
    "patch",
    "admissioncheck",
    "homelab-host-ready",
    "--subresource=status",
    "--type=merge",
    "-p",
    json.dumps(
        {
            "status": {
                "conditions": [
                    {
                        "type": "Active",
                        "status": "True",
                        "reason": "Ready",
                        "message": "isolated fixture",
                        "lastTransitionTime": datetime.now(UTC).isoformat(),
                    }
                ]
            }
        }
    ),
)
for role in d.ROLES:
    apply([obj("ServiceAccount", "gemini-" + role, ns=ns)])
templates = next(
    item
    for item in yaml.safe_load_all(args.templates.read_text())
    if item
    and item["kind"] == "ConfigMap"
    and item["metadata"]["name"] == "gemini-background-jobs"
)
templates["metadata"]["namespace"] = ns
for role in d.ROLES:
    k = role + ".json"
    template = json.loads(templates["data"][k])
    c = template["spec"]["template"]["spec"]["containers"][0]
    c["resources"] = {
        "requests": {
            "cpu": "1" if role == "compression" else "2",
            "memory": "64Mi",
            "ephemeral-storage": "128Mi",
        }
    }
    templates["data"][k] = json.dumps(template)
assert not get("jobs", "-n", ns)["items"], "Refusing an existing workload namespace"
apply([templates, obj("ConfigMap", "gemini-dispatcher-state", ns=d.CONTROL)])
settings_fixture = {
    "nativeAging": True,
    "studioRevision": templates["metadata"]["annotations"][
        "homelab.tfdraw.dev/studio-source-revision"
    ],
    "templateUID": get("configmap", "gemini-background-jobs", "-n", ns)["metadata"][
        "uid"
    ],
    "templateSha256": {
        r: hashlib.sha256(templates["data"][r + ".json"].encode()).hexdigest()
        for r in d.ROLES
    },
    "maxOutstanding": {"compression": 2, "sync": 1},
    "potentialProfiles": {
        "talos-worker-02": {
            "cpu": "3",
            "memory": "1Gi",
            "pods": "6",
            "ephemeral-storage": "2Gi",
        }
    },
}
actor = "system:serviceaccount:homelab-platform:gemini-dispatcher"
coord = "system:serviceaccount:homelab-platform:retained-host-coordinator"
chart_cfg = settings_fixture | {
    "enabled": True,
    "image": "ghcr.io/example/coordinator@sha256:" + "a" * 64,
}
man = subprocess.check_output(
    [
        "helm",
        "template",
        "dispatcher",
        "charts/homelab-always-on",
        "--set-json",
        "geminiDispatcher=" + json.dumps(chart_cfg),
    ],
    text=True,
)
apply(
    [
        x
        for x in yaml.safe_load_all(man)
        if x
        and x["kind"] in ("Role", "RoleBinding", "ClusterRole", "ClusterRoleBinding")
        and x["metadata"]["name"].startswith("gemini-dispatcher")
    ]
)
apply(
    [
        x
        for x in objects
        if x["kind"] in ("Role", "RoleBinding")
        and x["metadata"]["name"] == "retained-host-native-aging"
    ]
)


class Driver:
    def request(self, path, method="GET", body=None):
        if method == "GET":
            return json.loads(cmd("get", "--raw", path, actor=actor))
        if method == "PUT":
            return json.loads(
                cmd("replace", "--raw", path, "-f", "-", body=body, actor=actor)
            )
        assert method == "POST"
        # Retain the reviewed Pod shape and use an offline fixture command instead of a private image run.
        pod = body["spec"]["template"]["spec"]
        container = pod["containers"][0]
        container.update(
            image="docker.io/library/busybox:1.37.0", command=["sh", "-c", "sleep 120"]
        )
        container.pop("env", None)
        pod.pop("imagePullSecrets", None)
        return json.loads(
            cmd("create", "--raw", path, "-f", "-", body=body, actor=actor)
        )


class Writer(Kube):
    def __init__(self):
        super().__init__({"kubectl": "kubectl", "kubeconfig": cfg})
        self.command.extend(["--context", context])

    def run(self, *args, data=None):
        if args[0:2] == ("patch", "jobs"):
            return cmd(*args, actor=coord)
        return super().run(*args, data=data)


kube = Writer()
budgets = {
    "secondary": {"cpu": "3", "memory": "1Gi", "pods": "6", "ephemeral-storage": "2Gi"}
}
headroom = {
    "secondary": {
        "cpu": "1",
        "memory": "128Mi",
        "pods": "1",
        "ephemeral-storage": "128Mi",
    }
}
ready = {"secondary"}
clock = time.time()


def submit(compression, sync):
    global clock
    clock += 61
    records = [
        dict(
            role=role,
            sampled_at=datetime.fromtimestamp(clock, UTC).isoformat(),
            runnable=n,
            active_leases=0,
            delayed=0,
            pending_retries=0,
            oldest_pending_seconds=120 if n else 0,
        )
        for role, n in zip(d.ROLES, (compression, sync))
    ]
    return d.dispatch(Driver(), records, settings_fixture, clock)


def snapshot():
    nodes = get("nodes")["items"]
    nodes[0]["metadata"]["name"] = "talos-worker-02"
    nodes[0]["spec"]["unschedulable"] = False
    return {
        "nodes": nodes,
        "jobs": get("jobs", "-n", ns)["items"],
        "workloads": get("workloads", "-n", ns)["items"],
    }


def job(role=None):
    return next(
        (x for x in snapshot()["jobs"] if x["metadata"]["labels"].get(d.ROLE) == role),
        None,
    )


def workload(j):
    uid = j["metadata"]["uid"]
    return next(
        (
            w
            for w in snapshot()["workloads"]
            if any(
                o.get("uid") == uid for o in w["metadata"].get("ownerReferences", [])
            )
        ),
        None,
    )


def tick(plan=None):
    objects = snapshot()
    result = reconcile_native_aging(kube, objects, budgets, headroom, plan, ready)
    for w in objects["workloads"]:
        patch = admission_patch(w, ready)
        if patch:
            kube.run(
                "patch",
                "workloads.kueue.x-k8s.io",
                w["metadata"]["name"],
                "-n",
                ns,
                "--subresource=status",
                "--type=json",
                "-p",
                json.dumps(patch),
            )
    return result


wait(
    lambda: (
        get("localqueue", "homelab-background", "-n", ns)
        .get("status", {})
        .get("conditions")
        and d.active(get("localqueue", "homelab-background", "-n", ns))
    )
)
assert submit(100, 0)["reason"] == "submitted_or_existing"
small = wait(lambda: job("compression"))
wait(lambda: workload(small))
assert submit(100, 0)["reason"] == "previous_submission_observed"
assert submit(100, 0)["reason"] == "no_eligible_demand"
assert len(snapshot()["jobs"]) == 1
wait(lambda: tick() == "ordinary-released")
wait(lambda: (tick() is None) and not job("compression")["spec"]["suspend"])
assert submit(0, 100)["reason"] == "submitted_or_existing"
big = wait(lambda: job("sync"))
wait(lambda: workload(big))
assert submit(0, 100)["reason"] == "previous_submission_observed"
journal = Journal(args.journal)


def plan(at):
    return observe_batch_protection(
        journal,
        snapshot(),
        budgets,
        registry_ready=True,
        headroom=headroom,
        now=at,
        native_only=True,
        thresholds=Thresholds(1, 2, 3),
    )


now = time.time()
plan(now)
aged = plan(now + 3)
assert aged and aged.protected and not aged.ready, aged
wait(lambda: tick(aged) == "routed")
wait(lambda: workload(big)["spec"]["queueName"] == "homelab-aging-secondary")
wait(lambda: tick(aged) == "released")
assert job("sync")["spec"]["suspend"]
assert submit(100, 100)["reason"] == "no_eligible_demand"
cmd("delete", "job", small["metadata"]["name"], "-n", ns, "--wait=true")
wait(lambda: (tick(aged) is None) and not job("sync")["spec"]["suspend"])
assert workload(big)["status"]["admission"]["clusterQueue"] == "homelab-aging-secondary"
cmd("delete", "job", big["metadata"]["name"], "-n", ns, "--wait=true")
wait(
    lambda: (
        (tick() is None)
        and not get("configmap", "homelab-native-aging-grant", "-n", ns)["data"][
            "jobUID"
        ]
    )
)
assert submit(0, 100)["reason"] == "no_eligible_demand"
assert submit(0, 100)["reason"] == "submitted_or_existing"
assert wait(lambda: job("sync"))["metadata"]["uid"] != big["metadata"]["uid"]
print(
    "native dispatch, standard release, bounded aging wait, grant routing, no duplicate, cancellation and recovery passed"
)
