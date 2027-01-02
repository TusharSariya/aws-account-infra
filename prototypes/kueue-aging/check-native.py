import argparse
import json
import subprocess
import time
from pathlib import Path

import yaml
from homelab_capacity.aging_native import native_handoff, reserve_native_grant
from homelab_capacity.kube import Kube


def main():
    parser = argparse.ArgumentParser(
        description="Run native aging admission in the disposable Kind cluster"
    )
    parser.add_argument("--kubeconfig", required=True)
    parser.add_argument("--manifest", required=True)
    args = parser.parse_args()

    ns = "homelab-services"
    cfg = args.kubeconfig
    cmd = ["kubectl", "--kubeconfig", cfg, "--context", "kind-aging-464"]

    def call(*args, data=None, ok=True, actor=None):
        p = subprocess.run(
            cmd + list(args) + (["--as", actor] if actor else []),
            input=json.dumps(data) if data is not None else None,
            capture_output=True,
            check=False,
            timeout=30,
            text=True,
        )
        if ok and p.returncode:
            raise RuntimeError(p.stderr)
        return p

    def obj(kind, name, api, spec=None, namespaced=True, **fields):
        return {
            "apiVersion": api,
            "kind": kind,
            "metadata": {"name": name, **({"namespace": ns} if namespaced else {})},
            **({"spec": spec} if spec is not None else {}),
            **fields,
        }

    def apply(*objs):
        call(
            "apply",
            "-f",
            "-",
            data={"apiVersion": "v1", "kind": "List", "items": list(objs)},
        )

    def get(*args):
        return json.loads(call("get", *args, "-o", "json").stdout)

    def wait(fn):
        end = time.monotonic() + 30
        while time.monotonic() < end:
            if result := fn():
                return result
            time.sleep(0.2)
        raise RuntimeError("timed out")

    api = "kueue.x-k8s.io/v1beta2"
    dispatcher = "system:serviceaccount:homelab-platform:gemini-dispatcher"
    coordinator = "system:serviceaccount:homelab-platform:retained-host-coordinator"
    peer = "system:serviceaccount:homelab-platform:aging-peer"
    usernames = (dispatcher, peer)
    apply(obj("Namespace", ns, "v1", namespaced=False))
    policies = [
        d
        for d in yaml.safe_load_all(Path(args.manifest).read_text())
        if d
        and (
            "headroom" in d["metadata"]["name"]
            or d["metadata"]["name"]
            in (
                "homelab-gemini-job-admission",
                "homelab-native-aging-grant",
                "retained-host-native-aging",
            )
        )
    ]
    assert len(policies) >= 5, len(policies)
    apply(*policies)
    rbac = "rbac.authorization.k8s.io/v1"
    apply(
        obj(
            "Role",
            "native-aging-kind",
            rbac,
            rules=[
                {
                    "apiGroups": ["batch"],
                    "resources": ["jobs"],
                    "verbs": ["create", "get", "patch"],
                }
            ],
        ),
        obj(
            "RoleBinding",
            "native-aging-kind",
            rbac,
            roleRef={
                "apiGroup": "rbac.authorization.k8s.io",
                "kind": "Role",
                "name": "native-aging-kind",
            },
            subjects=[
                {"kind": "User", "name": u, "apiGroup": "rbac.authorization.k8s.io"}
                for u in usernames
            ],
        ),
    )
    resources = ("cpu", "memory", "ephemeral-storage", "pods")
    apply(
        obj(
            "ResourceFlavor",
            "native-aging",
            api,
            {"nodeLabels": {"aging.fixture/worker": "native"}},
            namespaced=False,
        )
    )
    for key, quota, local in (
        ("native-aging-standard", "0", "homelab-background"),
        ("native-aging-protected", "2", "homelab-aging-secondary"),
    ):
        apply(
            obj(
                "ClusterQueue",
                key,
                api,
                {
                    "queueingStrategy": "BestEffortFIFO",
                    "namespaceSelector": {
                        "matchLabels": {"kubernetes.io/metadata.name": ns}
                    },
                    "resourceGroups": [
                        {
                            "coveredResources": list(resources),
                            "flavors": [
                                {
                                    "name": "native-aging",
                                    "resources": [
                                        {"name": r, "nominalQuota": n}
                                        for r, n in zip(
                                            resources, (quota, "8Gi", "8Gi", "16")
                                        )
                                    ],
                                }
                            ],
                        }
                    ],
                },
                namespaced=False,
            ),
            obj("LocalQueue", local, api, {"clusterQueue": key}),
        )
    apply(
        obj(
            "PriorityClass",
            "homelab-nonpreempting",
            "scheduling.k8s.io/v1",
            namespaced=False,
            value=0,
            preemptionPolicy="Never",
        ),
        obj("WorkloadPriorityClass", "homelab-compute", api, namespaced=False, value=0),
    )
    role = "gemini-compression"
    apply(obj("ServiceAccount", role, "v1"))
    job = obj(
        "Job",
        "gemini-compression-native-aging-kind",
        "batch/v1",
        {
            "suspend": True,
            "parallelism": 1,
            "completions": 1,
            "backoffLimit": 0,
            "activeDeadlineSeconds": 600,
            "ttlSecondsAfterFinished": 900,
            "template": {
                "metadata": {"labels": {"app": role}},
                "spec": {
                    "serviceAccountName": role,
                    "nodeSelector": {"homelab.tfdraw.dev/stateless-compute": "true"},
                    "priorityClassName": "homelab-nonpreempting",
                    "automountServiceAccountToken": False,
                    "restartPolicy": "Never",
                    "containers": [
                        {
                            "name": "job",
                            "image": "registry.k8s.io/pause:3.10",
                            "resources": {
                                "requests": {
                                    "cpu": "1",
                                    "memory": "1Gi",
                                    "ephemeral-storage": "1Gi",
                                }
                            },
                        }
                    ],
                },
            },
        },
    )
    job["metadata"]["labels"] = {
        "app": role,
        "kueue.x-k8s.io/queue-name": "homelab-background",
        "kueue.x-k8s.io/priority-class": "homelab-compute",
    }
    job["metadata"]["annotations"] = {
        "kueue.x-k8s.io/admission-gated-by": "homelab.tfdraw.dev/batch-aging"
    }
    call("create", "-f", "-", data=job, actor=dispatcher)
    name = job["metadata"]["name"]

    def workload():
        return next(
            (
                w
                for w in get("workloads", "-n", ns)["items"]
                if any(
                    o["name"] == name for o in w["metadata"].get("ownerReferences", [])
                )
            ),
            None,
        )

    class ActingKube(Kube):
        def __init__(self):
            super().__init__({"kubectl": "kubectl", "kubeconfig": cfg})
            self.command += ["--context", "kind-aging-464", "--as", coordinator]

    kube = ActingKube()
    w = wait(workload)
    job_uid = get("job", name, "-n", ns)["metadata"]["uid"]
    grant = {
        "jobUID": job_uid,
        "workloadUID": w["metadata"]["uid"],
        "queue": "homelab-aging-secondary",
    }
    assert reserve_native_grant(kube, w, "secondary") == grant
    assert reserve_native_grant(kube, w, "secondary") == grant
    assert not w.get("status", {}).get("admission")
    route = json.dumps(
        {"metadata": {"labels": {"kueue.x-k8s.io/queue-name": grant["queue"]}}}
    )
    denied = call(
        "patch",
        "job",
        name,
        "-n",
        ns,
        "--type=merge",
        "-p",
        route,
        actor=peer,
        ok=False,
    )
    assert denied.returncode and "homelab-gemini-job-admission" in denied.stderr, (
        denied.stderr
    )

    assert native_handoff(kube, w, grant, "secondary") == "routed"
    assert native_handoff(kube, w, grant, "secondary") is None
    w = wait(
        lambda: (
            (observed := workload())
            and observed["spec"]["queueName"] == grant["queue"]
            and observed
        )
    )
    assert (
        w["metadata"]["annotations"]["kueue.x-k8s.io/admission-gated-by"]
        == "homelab.tfdraw.dev/batch-aging"
    )
    gate = json.dumps(
        {"metadata": {"annotations": {"kueue.x-k8s.io/admission-gated-by": None}}}
    )
    denied = call(
        "patch", "job", name, "-n", ns, "--type=merge", "-p", gate, actor=peer, ok=False
    )
    assert denied.returncode and "homelab-gemini-job-admission" in denied.stderr, (
        denied.stderr
    )
    assert native_handoff(kube, w, grant, "secondary") == "released"
    wait(
        lambda: (
            workload().get("status", {}).get("admission", {}).get("clusterQueue")
            == "native-aging-protected"
        )
    )
    wait(lambda: not get("job", name, "-n", ns)["spec"]["suspend"])
    print(
        "verified native Job admission gate, UID-fenced two-phase route, non-coordinator denial and actual protected reservation with #516 policies"
    )


if __name__ == "__main__":
    main()
