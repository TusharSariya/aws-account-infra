"""Prove worker-scoped, UID-bound quota protection in a disposable kind cluster."""

import argparse
import json
import subprocess
import time

API = "kueue.x-k8s.io/v1beta2"
NAMESPACE = "homelab-jobs"
QUEUE = "kueue.x-k8s.io/queue-name"
PRIORITY = "kueue.x-k8s.io/priority-class"
GATE = "kueue.x-k8s.io/admission-gated-by"
CONTROLLER = "homelab.tfdraw.dev/batch-aging"
WORKER = "aging.fixture/worker"
IMAGE = (
    "registry.k8s.io/kueue/kueue:v0.19.6@"
    "sha256:b0f5a48116f3576d8f23189a183123a63ea4d6ea2bc41250aa43750508b064c8"
)
RESOURCES = ("cpu", "memory", "ephemeral-storage", "pods")
CAPACITY = {
    "aging-02": ("30", "64Gi", "80Gi", "70"),
    "aging-01": ("16", "80Gi", "100Gi", "100"),
}
PROTECTION = ("24", "40Gi", "20Gi", "1")
STANDARD_REMAINDER = ("6", "24Gi", "60Gi", "69")
INTERACTIVE = ("2", "4Gi", "4Gi", "4")
ZERO = ("0",) * 4


def resource_group(flavor_quotas, **limits):
    return [
        {
            "coveredResources": list(RESOURCES),
            "flavors": [
                {
                    "name": flavor,
                    "resources": [
                        {
                            "name": resource,
                            "nominalQuota": nominal,
                            **{
                                k: by_flavor[flavor][i]
                                for k, by_flavor in limits.items()
                            },
                        }
                        for i, (resource, nominal) in enumerate(
                            zip(RESOURCES, quantities)
                        )
                    ],
                }
                for flavor, quantities in flavor_quotas.items()
            ],
        }
    ]


def manifest(kind, name, spec, *, api=API, namespace=None):
    return {
        "apiVersion": api,
        "kind": kind,
        "spec": spec,
        "metadata": {"name": name, **({"namespace": namespace} if namespace else {})},
    }


def queue(name, nominals, borrowing, *, lending=None):
    return manifest(
        "ClusterQueue",
        name,
        {
            "cohortName": "aging-trial",
            "queueingStrategy": "BestEffortFIFO",
            "namespaceSelector": {
                "matchLabels": {"kubernetes.io/metadata.name": NAMESPACE}
            },
            "preemption": {
                "withinClusterQueue": "Never",
                "reclaimWithinCohort": "Never",
                "borrowWithinCohort": {"policy": "Never"},
            },
            "resourceGroups": resource_group(
                nominals,
                borrowingLimit=borrowing,
                **({"lendingLimit": lending} if lending else {}),
            ),
        },
    )


class Cluster:
    def __init__(self, kubeconfig):
        self.command = [
            "kubectl",
            "--kubeconfig",
            kubeconfig,
            "--context",
            "kind-aging-464",
        ]

    def run(self, *args, data=None, check=True):
        return subprocess.run(
            self.command + list(args),
            input=json.dumps(data) if data is not None else None,
            capture_output=True,
            check=check,
            timeout=30,
            text=True,
        )

    def apply(self, *objects):
        self.run(
            "apply",
            "-f",
            "-",
            data={"apiVersion": "v1", "kind": "List", "items": objects},
        )

    def get(self, *args):
        return json.loads(self.run("get", *args, "-o", "json").stdout)

    def wait(self, predicate, description):
        end = time.monotonic() + 30
        while time.monotonic() < end:
            result = predicate()
            if result:
                return result
            time.sleep(0.2)
        raise RuntimeError(description)

    def workload(self, pod):
        return next(
            (
                wl
                for wl in self.get("workloads", "-n", NAMESPACE)["items"]
                if any(
                    ref["name"] == pod
                    for ref in wl["metadata"].get("ownerReferences", [])
                )
            ),
            {},
        )

    def reserved(self, pod, cq, flavor):
        wl = self.workload(pod)
        admission = wl.get("status", {}).get("admission", {})
        return admission.get("clusterQueue") == cq and admission["podSetAssignments"][
            0
        ]["flavors"] == dict.fromkeys(RESOURCES, flavor)

    def expect_reserved(self, pod, cq, flavor):
        self.wait(
            lambda: self.reserved(pod, cq, flavor),
            f"{pod} did not reserve {cq}/{flavor}",
        )

    def expect_pending(self, pod):
        self.wait(lambda: self.workload(pod), f"{pod} has no Workload")
        assert not self.workload(pod).get("status", {}).get("admission")

    def pod(
        self,
        name,
        worker,
        cpu,
        *,
        lane="standard",
        gate=False,
        memory="1Gi",
        scratch="1Gi",
    ):
        pod = manifest(
            "Pod",
            name,
            {
                "nodeSelector": {WORKER: worker},
                "containers": [
                    {
                        "name": "fixture",
                        "image": "registry.k8s.io/pause:3.10",
                        "resources": {
                            "requests": {
                                "cpu": cpu,
                                "memory": memory,
                                "ephemeral-storage": scratch,
                            }
                        },
                    }
                ],
            },
            api="v1",
            namespace=NAMESPACE,
        )
        pod["metadata"]["labels"] = {
            QUEUE: lane,
            PRIORITY: "interactive" if lane == "interactive" else "standard",
        }
        if gate:
            pod["metadata"]["annotations"] = {GATE: CONTROLLER}
        return pod

    def guarded_pod_patch(self, name, uid, path, value, *, check=True):
        pod = self.get("pod", name, "-n", NAMESPACE)
        operations = [
            {"op": "test", "path": "/metadata/uid", "value": uid},
            {
                "op": "test",
                "path": "/metadata/resourceVersion",
                "value": pod["metadata"]["resourceVersion"],
            },
            {"op": "replace" if value is not None else "remove", "path": path},
        ]
        if value is not None:
            operations[-1]["value"] = value
        return self.run(
            "patch",
            "pod",
            name,
            "-n",
            NAMESPACE,
            "--type=json",
            "-p",
            json.dumps(operations),
            check=check,
        )

    def finish(self, pod):
        self.run(
            "patch",
            "pod",
            pod,
            "-n",
            NAMESPACE,
            "--subresource=status",
            "--type=merge",
            "-p",
            '{"status":{"phase":"Succeeded"}}',
        )
        self.wait(
            lambda: any(
                c["type"] == "Finished" and c["status"] == "True"
                for c in self.workload(pod).get("status", {}).get("conditions", [])
            ),
            f"{pod} did not release its reservation",
        )


def fix_protected_uid(cluster, uid):
    cluster.apply(
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "aging-winner", "namespace": NAMESPACE},
            "data": {"uid": uid},
        }
    )


def uid_policy():
    policy = manifest(
        "ValidatingAdmissionPolicy",
        "aging-winner",
        {
            "failurePolicy": "Fail",
            "paramKind": {"apiVersion": "v1", "kind": "ConfigMap"},
            "matchConstraints": {
                "namespaceSelector": {
                    "matchLabels": {"kubernetes.io/metadata.name": NAMESPACE}
                },
                "resourceRules": [
                    {
                        "apiGroups": [""],
                        "apiVersions": ["v1"],
                        "operations": ["CREATE", "UPDATE"],
                        "resources": ["pods"],
                    }
                ],
            },
            "validations": [
                {
                    "expression": (
                        f"!has(object.metadata.labels) || !('{QUEUE}' in object.metadata.labels) || "
                        f"object.metadata.labels['{QUEUE}'] != 'protected' || "
                        "(oldObject != null && has(oldObject.metadata.uid) && "
                        "oldObject.metadata.uid == params.data.uid)"
                    ),
                    "message": "protected queue is exclusive to the selected producer UID",
                }
            ],
        },
        api="admissionregistration.k8s.io/v1",
    )
    binding = manifest(
        "ValidatingAdmissionPolicyBinding",
        "aging-winner",
        {
            "policyName": "aging-winner",
            "paramRef": {
                "namespace": NAMESPACE,
                "name": "aging-winner",
                "parameterNotFoundAction": "Deny",
            },
            "validationActions": ["Deny"],
        },
        api="admissionregistration.k8s.io/v1",
    )
    return policy, binding


def trial(cluster):
    manager = cluster.get(
        "deployment", "kueue-controller-manager", "-n", "kueue-system"
    )
    assert any(
        c["image"] == IMAGE for c in manager["spec"]["template"]["spec"]["containers"]
    )
    cluster.apply(manifest("Namespace", NAMESPACE, {}, api="v1"))
    fix_protected_uid(cluster, "")
    cluster.apply(*uid_policy())
    cluster.apply(
        *(
            {
                "apiVersion": API,
                "kind": "WorkloadPriorityClass",
                "metadata": {"name": name},
                "value": priority,
            }
            for name, priority in [("standard", 0), ("interactive", 1000)]
        ),
        *(
            manifest("ResourceFlavor", flavor, {"nodeLabels": {WORKER: flavor}})
            for flavor in CAPACITY
        ),
        manifest("Cohort", "aging-trial", {"resourceGroups": resource_group(CAPACITY)}),
        queue("standard", dict.fromkeys(CAPACITY, ZERO), CAPACITY),
        queue("protected", {"aging-02": ZERO}, {"aging-02": PROTECTION}),
        queue(
            "interactive",
            {"aging-02": INTERACTIVE},
            {"aging-02": ZERO},
            lending={"aging-02": ZERO},
        ),
        *(
            manifest("LocalQueue", lane, {"clusterQueue": lane}, namespace=NAMESPACE)
            for lane in ("standard", "protected", "interactive")
        ),
    )
    cluster.apply(cluster.pod("resident", "aging-02", "18"))
    cluster.expect_reserved("resident", "standard", "aging-02")
    cluster.apply(
        cluster.pod("large", "aging-02", "24", gate=True, memory="40Gi", scratch="20Gi")
    )
    cluster.expect_pending("large")
    for index, cpu in enumerate(("4", "2", "1", "2")):
        pod = f"initial-backfill-{index}"
        cluster.apply(cluster.pod(pod, "aging-02", cpu))
        cluster.expect_reserved(pod, "standard", "aging-02")

    cluster.apply(
        queue(
            "standard",
            dict.fromkeys(CAPACITY, ZERO),
            {**CAPACITY, "aging-02": STANDARD_REMAINDER},
        )
    )
    uid = cluster.get("pod", "large", "-n", NAMESPACE)["metadata"]["uid"]
    fix_protected_uid(cluster, uid)
    path = "/metadata/labels/" + QUEUE.replace("/", "~1")

    forged = cluster.run(
        "create",
        "-f",
        "-",
        data=cluster.pod("forged", "aging-02", "24", lane="protected"),
        check=False,
    )
    assert (
        forged.returncode and "exclusive to the selected producer UID" in forged.stderr
    )
    # A peer, including an equally sized gated producer, cannot use this lane.
    cluster.apply(
        cluster.pod("peer", "aging-02", "24", gate=True, memory="40Gi", scratch="20Gi")
    )
    peer_uid = cluster.get("pod", "peer", "-n", NAMESPACE)["metadata"]["uid"]
    denied = cluster.guarded_pod_patch("peer", peer_uid, path, "protected", check=False)
    assert (
        denied.returncode and "exclusive to the selected producer UID" in denied.stderr
    )

    cluster.guarded_pod_patch("large", uid, path, "protected")
    cluster.wait(
        lambda: (
            cluster.workload("large").get("spec", {}).get("queueName") == "protected"
        ),
        "gated workload did not follow its producer",
    )
    assert cluster.workload("large")["metadata"]["annotations"][GATE] == CONTROLLER
    cluster.guarded_pod_patch(
        "large", uid, "/metadata/annotations/" + GATE.replace("/", "~1"), None
    )
    cluster.wait(
        lambda: (
            GATE not in cluster.workload("large")["metadata"].get("annotations", {})
        ),
        "producer removed its gate but Workload remains gated",
    )

    for index in range(4):
        cluster.apply(
            cluster.pod(f"competition-{index}", "aging-02", "1"),
            cluster.pod(f"overflow-{index}", "aging-01", "2"),
        )
        cluster.expect_reserved(f"overflow-{index}", "standard", "aging-01")
        cluster.expect_pending(f"competition-{index}")
        assert cluster.reserved("resident", "standard", "aging-02")
        assert not cluster.reserved("large", "protected", "aging-02")

    cluster.apply(cluster.pod("interactive", "aging-02", "2", lane="interactive"))
    cluster.expect_reserved("interactive", "interactive", "aging-02")
    assert cluster.workload("interactive")["spec"]["priority"] == 1000

    # Release quota through normal Workload completion reconciliation. Since
    # fixture selectors match no node, we inject terminal Pod status locally.
    cluster.finish("resident")
    cluster.finish("initial-backfill-0")
    cluster.expect_reserved("large", "protected", "aging-02")
    assert cluster.workload("large")["spec"]["priority"] == 0

    def backfill_count():
        return sum(
            cluster.reserved(f"competition-{i}", "standard", "aging-02")
            for i in range(4)
        )

    cluster.wait(
        lambda: backfill_count() == 1,
        "exactly one standard request should fit above the protected amount",
    )
    assert cluster.reserved("initial-backfill-1", "standard", "aging-02")
    assert cluster.reserved("interactive", "interactive", "aging-02")

    # Restoring standard borrowing while the protected job still holds quota
    # cannot overcommit it. Both draw from the same Kueue flavor accounting.
    cluster.apply(queue("standard", dict.fromkeys(CAPACITY, ZERO), CAPACITY))
    cluster.apply(cluster.pod("overflow-after-restore", "aging-01", "2"))
    cluster.expect_reserved("overflow-after-restore", "standard", "aging-01")
    assert backfill_count() == 1
    assert cluster.reserved("large", "protected", "aging-02")
    cluster.finish("large")
    cluster.wait(
        lambda: backfill_count() == 4,
        "standard backfill did not resume after the protected reservation released",
    )
    assert not cluster.reserved("peer", "protected", "aging-02")
    print(
        "verified Kueue UID lane, worker-local drain, overflow, headroom and quota restoration"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kubeconfig", required=True)
    args = parser.parse_args()
    try:
        trial(Cluster(args.kubeconfig))
    except subprocess.CalledProcessError as exc:
        raise SystemExit(exc.stderr) from exc


if __name__ == "__main__":
    main()
