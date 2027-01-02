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
ACTOR = "aging-coordinator"
PEER = "aging-peer"
WORKER = "aging.fixture/worker"
INTERACTIVE_TAINT = "homelab.tfdraw.dev/interactive-headroom"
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
INTERACTIVE_ALIASES = {f"{flavor}-protected": flavor for flavor in CAPACITY}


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


def standard_queue(protected=False):
    alias_quota = dict.fromkeys(INTERACTIVE_ALIASES, INTERACTIVE)
    base_limits = dict.fromkeys(INTERACTIVE_ALIASES, ZERO) | CAPACITY
    if protected:
        base_limits["aging-02"] = STANDARD_REMAINDER
    return queue(
        "standard",
        alias_quota | dict.fromkeys(CAPACITY, ZERO),
        base_limits,
        lending=dict.fromkeys(base_limits, ZERO),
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
        if lane == "interactive":
            pod["spec"]["tolerations"] = [
                {
                    "key": INTERACTIVE_TAINT,
                    "operator": "Equal",
                    "value": "true",
                    "effect": "NoSchedule",
                }
            ]
        if gate:
            pod["metadata"]["annotations"] = {GATE: CONTROLLER}
        return pod

    def guarded_pod_patch(self, name, uid, path, value, *, actor=ACTOR, check=True):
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
            "--as",
            f"system:serviceaccount:{NAMESPACE}:{actor}",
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
            "variables": [
                {
                    "name": "oldProtected",
                    "expression": (
                        f"oldObject != null && has(oldObject.metadata.labels) && "
                        f"'{QUEUE}' in oldObject.metadata.labels && "
                        f"oldObject.metadata.labels['{QUEUE}'] == 'protected'"
                    ),
                },
                {
                    "name": "newProtected",
                    "expression": (
                        f"has(object.metadata.labels) && '{QUEUE}' in object.metadata.labels && "
                        f"object.metadata.labels['{QUEUE}'] == 'protected'"
                    ),
                },
                {
                    "name": "selected",
                    "expression": (
                        "oldObject != null && has(oldObject.metadata.uid) && "
                        "oldObject.metadata.uid == params.data.uid"
                    ),
                },
                {
                    "name": "coordinator",
                    "expression": (
                        f"request.userInfo.username == 'system:serviceaccount:{NAMESPACE}:{ACTOR}'"
                    ),
                },
                {
                    "name": "oldGated",
                    "expression": (
                        f"oldObject != null && has(oldObject.metadata.annotations) && "
                        f"'{GATE}' in oldObject.metadata.annotations && "
                        f"oldObject.metadata.annotations['{GATE}'] == '{CONTROLLER}'"
                    ),
                },
                {
                    "name": "newGated",
                    "expression": (
                        f"has(object.metadata.annotations) && '{GATE}' in object.metadata.annotations && "
                        f"object.metadata.annotations['{GATE}'] == '{CONTROLLER}'"
                    ),
                },
            ],
            "validations": [
                {
                    "expression": (
                        "!variables.newProtected || (variables.selected && "
                        "(variables.oldProtected || (variables.coordinator && "
                        "variables.oldGated && variables.newGated)))"
                    ),
                    "message": "protected queue is exclusive to the selected producer UID and coordinator",
                },
                {
                    "expression": (
                        "!variables.oldGated || variables.newGated || "
                        "(variables.selected && variables.coordinator && variables.oldProtected && variables.newProtected)"
                    ),
                    "message": "only the coordinator can release the selected protected producer",
                },
                {
                    "expression": "!variables.oldProtected || variables.newProtected",
                    "message": "protected producer queue is fixed for its lifetime",
                },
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


def producer_rbac():
    # Both identities can patch fixture Pods. The policy restricts what they
    # may change even though this fixture grants the same API verbs.
    api = "rbac.authorization.k8s.io/v1"
    role = manifest("Role", "aging-pod-patch", {}, api=api, namespace=NAMESPACE)
    role.pop("spec")
    role["rules"] = [
        {"apiGroups": [""], "resources": ["pods"], "verbs": ["get", "patch"]}
    ]
    binding = manifest(
        "RoleBinding", "aging-pod-patch", {}, api=api, namespace=NAMESPACE
    )
    binding.pop("spec")
    binding["roleRef"] = {
        "apiGroup": "rbac.authorization.k8s.io",
        "kind": "Role",
        "name": "aging-pod-patch",
    }
    binding["subjects"] = [
        {"kind": "ServiceAccount", "name": name, "namespace": NAMESPACE}
        for name in (ACTOR, PEER)
    ]
    return (
        role,
        binding,
        *(
            {
                "apiVersion": "v1",
                "kind": "ServiceAccount",
                "metadata": {"name": name, "namespace": NAMESPACE},
            }
            for name in (ACTOR, PEER)
        ),
    )


def trial(cluster):
    manager = cluster.get(
        "deployment", "kueue-controller-manager", "-n", "kueue-system"
    )
    assert any(
        c["image"] == IMAGE for c in manager["spec"]["template"]["spec"]["containers"]
    )
    cluster.apply(manifest("Namespace", NAMESPACE, {}, api="v1"))
    fix_protected_uid(cluster, "")
    cluster.apply(*producer_rbac(), *uid_policy())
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
        *(
            manifest(
                "ResourceFlavor",
                alias,
                {
                    "nodeLabels": {WORKER: flavor},
                    "nodeTaints": [
                        {
                            "key": INTERACTIVE_TAINT,
                            "value": "true",
                            "effect": "NoSchedule",
                        }
                    ],
                },
            )
            for alias, flavor in INTERACTIVE_ALIASES.items()
        ),
        manifest("Cohort", "aging-trial", {"resourceGroups": resource_group(CAPACITY)}),
        standard_queue(),
        queue("protected", {"aging-02": ZERO}, {"aging-02": PROTECTION}),
        *(
            manifest(
                "LocalQueue",
                lane,
                {"clusterQueue": "standard" if lane == "interactive" else lane},
                namespace=NAMESPACE,
            )
            for lane in ("standard", "protected", "interactive")
        ),
    )
    for pod, cpu in (("resident-a", "10"), ("resident-b", "8")):
        cluster.apply(cluster.pod(pod, "aging-02", cpu))
        cluster.expect_reserved(pod, "standard", "aging-02")
    cluster.apply(
        cluster.pod("large", "aging-02", "24", gate=True, memory="40Gi", scratch="20Gi")
    )
    cluster.expect_pending("large")
    for index, cpu in enumerate(("4", "2", "1", "2")):
        pod = f"initial-backfill-{index}"
        cluster.apply(cluster.pod(pod, "aging-02", cpu))
        cluster.expect_reserved(pod, "standard", "aging-02")

    cluster.apply(standard_queue(protected=True))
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
    ), denied.stderr

    bypass = cluster.guarded_pod_patch(
        "large", uid, path, "protected", actor=PEER, check=False
    )
    assert (
        bypass.returncode and "exclusive to the selected producer UID" in bypass.stderr
    )
    cluster.guarded_pod_patch("large", uid, path, "protected")
    cluster.wait(
        lambda: (
            cluster.workload("large").get("spec", {}).get("queueName") == "protected"
        ),
        "gated workload did not follow its producer",
    )
    assert cluster.workload("large")["metadata"]["annotations"][GATE] == CONTROLLER
    gate_path = "/metadata/annotations/" + GATE.replace("/", "~1")
    early = cluster.guarded_pod_patch(
        "large", uid, gate_path, None, actor=PEER, check=False
    )
    assert early.returncode and "only the coordinator can release" in early.stderr
    cluster.guarded_pod_patch("large", uid, gate_path, None)
    reroute = cluster.guarded_pod_patch(
        "large", uid, path, "standard", actor=PEER, check=False
    )
    assert reroute.returncode and "queue is fixed" in reroute.stderr, reroute.stderr
    cluster.wait(
        lambda: (
            GATE not in cluster.workload("large")["metadata"].get("annotations", {})
        ),
        "producer removed its gate but Workload remains gated",
    )

    cluster.apply(cluster.pod("interactive", "aging-02", "2", lane="interactive"))
    cluster.expect_reserved("interactive", "standard", "aging-02-protected")
    assert cluster.workload("interactive")["spec"]["priority"] == 1000

    # Keep arriving in both workers while the retired standard quota drains.
    competitors = []
    for phase, completing in enumerate(
        ("resident-a", "resident-b", "initial-backfill-0")
    ):
        for index in range(4):
            ordinary = f"competition-{phase}-{index}"
            overflow = f"overflow-{phase}-{index}"
            competitors.append(ordinary)
            cluster.apply(
                cluster.pod(ordinary, "aging-02", "1"),
                cluster.pod(overflow, "aging-01", "2"),
            )
            cluster.expect_reserved(overflow, "standard", "aging-01")
            cluster.expect_pending(ordinary)
            assert cluster.reserved(completing, "standard", "aging-02")
            cluster.finish(overflow)
            assert not cluster.reserved("large", "protected", "aging-02")
        # Fixture selectors match no node. Terminal phase exercises the real
        # Kueue Workload completion path.
        cluster.finish(completing)
    cluster.expect_reserved("large", "protected", "aging-02")
    assert cluster.workload("large")["spec"]["priority"] == 0

    def backfill_count():
        return sum(cluster.reserved(pod, "standard", "aging-02") for pod in competitors)

    cluster.wait(
        lambda: backfill_count() == 1,
        "exactly one standard request should fit above the protected amount",
    )
    assert cluster.reserved("initial-backfill-1", "standard", "aging-02")
    assert cluster.reserved("interactive", "standard", "aging-02-protected")

    # Restoring standard borrowing while the protected job still holds quota
    # cannot overcommit it. Both draw from the same Kueue flavor accounting.
    cluster.apply(standard_queue())
    cluster.apply(cluster.pod("overflow-after-restore", "aging-01", "2"))
    cluster.expect_reserved("overflow-after-restore", "standard", "aging-01")
    assert backfill_count() == 1
    assert cluster.reserved("large", "protected", "aging-02")
    cluster.finish("large")
    cluster.wait(
        lambda: backfill_count() == len(competitors),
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
