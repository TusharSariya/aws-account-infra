"""Exercise Kueue quota reservation in a fresh local kind cluster."""
import argparse
import json
from pathlib import Path
import subprocess
import time


API = "kueue.x-k8s.io/v1beta2"
NAMESPACE = "homelab-jobs"
RESOURCES = ("cpu", "memory", "ephemeral-storage", "pods")
MARKER = "homelab.tfdraw.dev/interactive-headroom"
PROTECTED = ("2", "4Gi", "4Gi", "4")
PROFILES = {
    "large": (("8", "16Gi", "16Gi", "16"), ("6", "12Gi", "12Gi", "12")),
    "small": (("6", "12Gi", "12Gi", "12"), ("4", "8Gi", "8Gi", "8")),
}
IMAGE = (
    "registry.k8s.io/kueue/kueue:v0.19.6@"
    "sha256:b0f5a48116f3576d8f23189a183123a63ea4d6ea2bc41250aa43750508b064c8"
)


def manifest(kind, name, spec, api=API, namespace=None):
    metadata = {"name": name}
    if namespace:
        metadata["namespace"] = namespace
    return dict(apiVersion=api, kind=kind, metadata=metadata, spec=spec)


class Fixture:
    def __init__(self, kubeconfig):
        self.command = ["kubectl", "--kubeconfig", kubeconfig, "--context", "kind-headroom-459"]

    def kubectl(self, *args, data=None, check=True):
        return subprocess.run(
            self.command + list(args), text=True, input=json.dumps(data) if data else None,
            capture_output=True, check=check, timeout=30,
        )

    def apply(self, *objects):
        self.kubectl("apply", "-f", "-", data=dict(apiVersion="v1", kind="List", items=objects))

    def get(self, *args):
        return json.loads(self.kubectl("get", *args, "-o", "json").stdout)

    def queue(self, split, closed=None):
        flavors = []
        if split:
            flavors.extend((f"{host}-protected", PROTECTED) for host in PROFILES)
        flavors.extend((host, quotas[split]) for host, quotas in PROFILES.items())
        if closed:
            flavors = [
                (name, ("0",) * 4 if name in (closed, f"{closed}-protected") else quotas)
                for name, quotas in flavors
            ]
        return manifest("ClusterQueue", "headroom", dict(
            queueingStrategy="StrictFIFO",
            namespaceSelector={"matchLabels": {"kubernetes.io/metadata.name": NAMESPACE}},
            preemption={"withinClusterQueue": "Never", "reclaimWithinCohort": "Never"},
            resourceGroups=[dict(coveredResources=list(RESOURCES), flavors=[
                dict(name=name, resources=[
                    dict(name=resource, nominalQuota=quota)
                    for resource, quota in zip(RESOURCES, quotas)
                ])
                for name, quotas in flavors
            ])],
        ))

    def pod(self, name, worker, requests, interactive=False, tolerations=None):
        pod = manifest("Pod", name, dict(
            nodeSelector={"headroom.fixture/worker": worker},
            containers=[dict(
                name="fixture", image="registry.k8s.io/pause:3.10",
                resources={"requests": dict(zip(RESOURCES[:3], requests))},
            )],
            tolerations=tolerations or [],
        ), api="v1", namespace=NAMESPACE)
        if interactive:
            pod["spec"]["tolerations"].append(
                dict(key=MARKER, operator="Equal", value="true", effect="NoSchedule")
            )
        queue = "interactive" if interactive else "standard"
        pod["metadata"]["labels"] = {
            "kueue.x-k8s.io/queue-name": queue,
            "kueue.x-k8s.io/workload-priority-class": queue,
        }
        return pod

    def observation(self, pod, priority):
        workloads = self.get("workloads", "-n", NAMESPACE)["items"]
        for workload in workloads:
            if any(ref["name"] == pod for ref in workload["metadata"].get("ownerReferences", [])):
                if priority is not None and workload["spec"].get("priority") != priority:
                    raise RuntimeError(f"{pod} did not get workload priority {priority}")
                status = workload["status"]
                admission = status.get("admission")
                if admission:
                    return admission["podSetAssignments"][0]["flavors"]
                if any(
                    condition["type"] == "QuotaReserved" and condition["status"] == "False"
                    and condition["reason"] == "Pending"
                    for condition in status.get("conditions", [])
                ):
                    return {}
        return None

    def expect(self, pod, flavor, *, priority=None):
        deadline = time.monotonic() + 30
        expected = dict.fromkeys(RESOURCES, flavor) if flavor else {}
        observed = None
        while time.monotonic() < deadline:
            observed = self.observation(pod, priority)
            if observed == expected:
                return
            time.sleep(0.5)
        raise RuntimeError(f"{pod} expected {expected}, observed {observed}")

    def delete_pods(self):
        self.kubectl("delete", "pod", "--all", "-n", NAMESPACE, "--timeout=45s")

    def producer(self, name):
        return f"--as=system:serviceaccount:{NAMESPACE}:{name}"

    def configure_producers(self):
        for name in ("standard", "interactive"):
            self.kubectl("create", "serviceaccount", name, "-n", NAMESPACE)
        self.kubectl("create", "role", "fixture-producer", "-n", NAMESPACE,
                     "--verb=create", "--resource=pods")
        self.kubectl("create", "rolebinding", "fixture-producers", "-n", NAMESPACE,
                     "--role=fixture-producer", f"--serviceaccount={NAMESPACE}:standard",
                     f"--serviceaccount={NAMESPACE}:interactive")
        self.kubectl("apply", "-f", str(Path(__file__).with_name("policy.yaml")))

    def expect_denied(self, pod, *messages):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            result = self.kubectl(
                self.producer("standard"), "create", "--dry-run=server", "-f", "-",
                data=pod, check=False,
            )
            if result.returncode and any(message in result.stderr for message in messages):
                return
            time.sleep(0.5)
        raise RuntimeError(f"Expected denial containing one of {messages!r}. Response: {result.stderr}")

    def run(self):
        manager = self.get("deployment", "kueue-controller-manager", "-n", "kueue-system")
        images = [container["image"] for container in manager["spec"]["template"]["spec"]["containers"]]
        if IMAGE not in images:
            raise RuntimeError("Run against the repo-pinned Kueue controller")
        self.kubectl("create", "namespace", NAMESPACE)
        for host in PROFILES:
            for protected in (False, True):
                taints = [dict(key=MARKER, effect="NoSchedule", value="true")] if protected else []
                self.apply(manifest("ResourceFlavor", f"{host}-protected" if protected else host,
                                    dict(nodeLabels={"headroom.fixture/worker": host}, nodeTaints=taints)))
        self.apply(self.queue(False))
        for name, priority in (("standard", 0), ("interactive", 1000)):
            self.apply(manifest("LocalQueue", name, {"clusterQueue": "headroom"}, namespace=NAMESPACE),
                       dict(apiVersion=API, kind="WorkloadPriorityClass",
                            metadata={"name": name}, value=priority))
        self.apply(self.pod("control-standard", "small", ("6", "12Gi", "12Gi")))
        self.expect("control-standard", "small", priority=0)
        self.apply(self.pod("control-interactive", "small", ("2", "4Gi", "4Gi"), interactive=True))
        self.expect("control-interactive", None, priority=1000)
        self.expect("control-standard", "small")
        print("Control: priority alone leaves interactive work pending at standard saturation.", flush=True)
        self.delete_pods()

        self.apply(self.queue(True))
        for host, (_, standard) in PROFILES.items():
            self.apply(self.pod(f"standard-{host}", host, standard[:3]))
            self.expect(f"standard-{host}", host)
            allowed_to_bypass = self.pod(
                f"wildcard-{host}", host, ("1m", "1Mi", "1Mi"),
                tolerations=[{"operator": "Exists"}],
            )
            self.apply(allowed_to_bypass)
            self.expect(f"wildcard-{host}", f"{host}-protected")
        print("Negative control: a standard wildcard toleration can consume protected quota.", flush=True)
        self.delete_pods()
        self.configure_producers()
        spoofed = self.pod("spoofed", "small", ("1", "1Gi", "1Gi"), interactive=True)
        self.expect_denied(spoofed, "Interactive class requires the interactive producer")
        prebound = self.pod("prebound", "small", ("1", "1Gi", "1Gi"))
        prebound["spec"]["nodeName"] = "headroom-459-control-plane"
        self.expect_denied(prebound, "Compute Pod cannot specify a node on creation",
                           "cannot be set until all schedulingGates have been cleared")
        for permissions in (("pods", "--subresource=binding"), ("workloads.kueue.x-k8s.io",)):
            result = self.kubectl(
                self.producer("standard"), "auth", "can-i", "create", *permissions, "-n", NAMESPACE,
                check=False,
            )
            if result.returncode != 1 or result.stdout.strip() != "no":
                raise RuntimeError(f"Standard producer may bypass admission via {permissions}")
        print("Authorization: ordinary producer cannot spoof class, prebind, bind or create Workloads.", flush=True)
        for host, (_, standard) in PROFILES.items():
            for tolerations in (
                [{"operator": "Exists"}],
                [dict(key=MARKER, operator="Exists", effect="NoSchedule")],
            ):
                self.expect_denied(
                    self.pod(f"denied-{host}", host, ("1m", "1Mi", "1Mi"), tolerations=tolerations),
                    "Protected flavor toleration",
                )
            self.apply(self.pod(f"standard-{host}", host, standard[:3]))
            self.expect(f"standard-{host}", host)
        for host in PROFILES:
            self.kubectl(
                self.producer("interactive"), "create", "-f", "-",
                data=self.pod(f"protected-{host}", host, PROTECTED[:3], interactive=True),
            )
        for host in PROFILES:
            self.expect(f"protected-{host}", f"{host}-protected")
            self.expect(f"standard-{host}", host)
            self.apply(self.pod(f"pending-{host}", host, ("1m", "1Mi", "1Mi")))
            self.expect(f"pending-{host}", None)
        print("Split: both protected startup fixtures reserve quota alongside saturated standard caps.", flush=True)

        self.apply(self.queue(True, closed="small"))
        self.expect("standard-small", "small")
        self.expect("protected-small", "small-protected")
        self.delete_pods()
        self.apply(self.pod("closed-standard", "small", ("1", "1Gi", "1Gi")))
        self.expect("closed-standard", None)
        self.kubectl(
            self.producer("interactive"), "create", "-f", "-",
            data=self.pod("closed-interactive", "small", ("1", "1Gi", "1Gi"), interactive=True),
        )
        self.expect("closed-interactive", None)
        self.apply(self.queue(True))
        self.expect("closed-standard", "small")
        self.expect("closed-interactive", "small-protected")
        print("Availability: zeroing both small-worker flavors blocks new work until recovery.", flush=True)

        self.delete_pods()
        self.apply(self.queue(False))
        self.apply(self.pod("rollback-standard", "small", PROFILES["small"][0][:3]))
        self.expect("rollback-standard", "small")
        self.kubectl(
            self.producer("interactive"), "create", "-f", "-",
            data=self.pod("rollback-interactive", "small", ("1", "1Gi", "1Gi"), interactive=True),
        )
        self.expect("rollback-interactive", None)
        print("Rollback: restored the initial shared, non-preemptive quota.", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kubeconfig", required=True)
    args = parser.parse_args()
    Fixture(args.kubeconfig).run()
