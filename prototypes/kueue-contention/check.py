"""Run real Kueue contention scenarios against a fresh local kind cluster."""

import argparse
from copy import copy, deepcopy
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.parse import urlsplit

import yaml

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
NS = "homelab-services"
RELEASE = "system:serviceaccount:argocd:argocd-application-controller"
COMPUTE = "homelab.tfdraw.dev/stateless-compute"
HOSTNAME = "kubernetes.io/hostname"
PROTECTED = "homelab.tfdraw.dev/interactive-headroom"
DISPATCHER = "system:serviceaccount:homelab-platform:gemini-dispatcher"
SERVERS = {
    "primary": "talos-worker-01",
    "secondary": "talos-worker-02",
}
IMAGE = "python:3.14-slim@sha256:cad9a2c871761c413caa6fdd6441c783451e740a48aaeba60ae62a8b53525ef6"
MANAGER = (
    "registry.k8s.io/kueue/kueue:v0.19.6@"
    "sha256:b0f5a48116f3576d8f23189a183123a63ea4d6ea2bc41250aa43750508b064c8"
)
PROVIDER = (HERE / "provider.py").read_text()
RESOURCES = ("cpu", "memory", "ephemeral-storage", "pods")
SCENARIOS = (
    "priority-only",
    "worker-02-saturated",
    "worker-01-only",
    "both-awake-overflow",
    "both-asleep",
    "scratch-pressure",
    "bounded-image-burst",
)
BLOCKED = {
    "production-sizing": "Synthetic budgets and providers do not measure startup or workload peaks of the production images",
    "real-gateway-and-fencing": "The actual gateway, journal and provider adapters are not deployed in this fixture",
    "physical-wake": "The power simulation does not boot VMs, Talos or hardware",
    "production-provider-idempotency": "The repeat check covers the fixture's in-memory provider only",
    "production-aging": "The separate aging fixture does not exercise the production producer handoff",
    "production-producer-activation": "The interactive producer flags are enabled only by this isolated run",
}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def command(args, *, data=None, check=True, timeout=45):
    result = subprocess.run(
        args, input=data, text=True, capture_output=True, check=False, timeout=timeout
    )
    if check and result.returncode:
        raise RuntimeError(result.stderr.strip() or f"{args[0]} failed")
    return result


def condition(obj, name):
    return any(
        c["type"] == name and c["status"] == "True"
        for c in obj.get("status", {}).get("conditions", [])
    )


def manifest(api, kind, name, namespace=None, **fields):
    metadata = {"name": name}
    if namespace:
        metadata["namespace"] = namespace
    return {"apiVersion": api, "kind": kind, "metadata": metadata, **fields}


def startup_container(original, *, port=None, dependency=""):
    role = original["name"]
    args = ["python3", "-B", "-c", PROVIDER, role]
    out = {
        "name": role,
        "image": IMAGE,
        "command": args,
        "resources": original["resources"],
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        },
        "volumeMounts": [{"name": "scratch", "mountPath": "/tmp"}],
    }
    if port:
        args.extend((str(port), dependency))
        out["readinessProbe"] = {
            "httpGet": {"port": port, "path": "/ready"},
            "periodSeconds": 1,
        }
    return out


def safe_template(template, host=None, service=None):
    """Project only scheduling fields from candidate charts; use no runtime identities or volumes."""
    original = template["spec"]
    keys = (
        "nodeSelector",
        "priorityClassName",
        "serviceAccountName",
        "schedulingGates",
        "tolerations",
    )
    spec = {key: original[key] for key in keys if key in original}
    selector = dict(spec.get("nodeSelector", {}))
    if host:
        selector[HOSTNAME] = SERVERS[host]
    spec.update(
        automountServiceAccountToken=False,
        restartPolicy="Always" if service else "Never",
        terminationGracePeriodSeconds=1,
        nodeSelector=selector,
        securityContext={
            "runAsUser": 1000,
            "runAsGroup": 1000,
            "fsGroup": 1000,
            "runAsNonRoot": True,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        volumes=[{"name": "scratch", "emptyDir": {"sizeLimit": "8Mi"}}],
    )
    ports = {"open-webui": 7071, "litellm": 7072, "web": 7071, "generation": 7071}
    deps = {
        "open-webui": "http://127.0.0.1:7072",
        "web": "http://gemini-generation:7071",
    }
    spec["containers"] = [
        startup_container(
            c,
            port=ports[c["name"]] if service else None,
            dependency=deps.get(c["name"], ""),
        )
        for c in original["containers"]
    ]
    if service:
        require(
            spec.get("tolerations")
            == [
                {
                    "key": PROTECTED,
                    "operator": "Equal",
                    "value": "true",
                    "effect": "NoSchedule",
                }
            ],
            f"{service} did not render its protected toleration",
        )
    if "initContainers" in original:
        spec["initContainers"] = [
            {**startup_container(c), "command": ["python3", "-B", "-c", "pass"]}
            for c in original["initContainers"]
        ]
    return {"metadata": template.get("metadata", {}), "spec": spec}


class Fixture:
    def __init__(self, args, scheduler, quantity, requests, kubernetes, retryable):
        self.args = args
        self.scheduler = scheduler
        self.quantity = quantity
        self.requests = requests
        self.coordinator_kube = kubernetes
        self.retryable = retryable
        self.kube = [
            "kubectl",
            "--kubeconfig",
            str(args.kubeconfig),
            "--context",
            f"kind-{args.cluster}",
        ]
        self.node_names = {
            "primary": args.cluster + "-worker",
            "secondary": args.cluster + "-worker2",
        }
        self.start = time.monotonic()
        self.events = {}
        self.owners = {}
        self.pressure = {}
        self.usage = {}
        self.roles = {}
        self.wakes = []
        self.eligible = set()
        self.ready = set()
        self.recovering = set()
        self.budgets = {}
        self.headroom = {}

    def run(self, *args, data=None, check=True):
        return command(
            [*self.kube, *args],
            data=json.dumps(data) if data is not None else None,
            check=check,
        )

    def get(self, *args):
        return json.loads(self.run("get", *args, "-o", "json").stdout)

    def apply(self, *objects):
        self.run(
            "apply",
            "-f",
            "-",
            data={"apiVersion": "v1", "kind": "List", "items": objects},
        )

    def guarded(self, resource, obj, operations, status=False):
        try:
            self.coordinator_kube.guarded(resource, obj, operations, status=status)
        except self.retryable:
            # Kueue can update the Workload concurrently. The next poll takes a fresh sample.
            return

    def render(self, name, values=None, *extra, namespace=NS):
        flags = ["-f", str(values)] if values else []
        output = command(
            [
                "helm",
                "template",
                name,
                str(self.args.source / "charts" / name),
                "-n",
                namespace,
                *flags,
                *extra,
            ]
        ).stdout
        return {
            (obj["kind"], obj["metadata"]["name"]): obj
            for obj in yaml.safe_load_all(output)
            if obj
        }

    def prepare(self):
        require(
            re.fullmatch(r"contention-461(?:-[a-z0-9]+)?", self.args.cluster),
            "Wrong kind fixture name",
        )
        expected = command(
            ["kind", "get", "kubeconfig", "--name", self.args.cluster]
        ).stdout
        supplied = self.args.kubeconfig.read_text()
        require(
            yaml.safe_load(expected) == yaml.safe_load(supplied),
            "Kubeconfig differs from the local kind fixture",
        )
        endpoint = yaml.safe_load(supplied)["clusters"][0]["cluster"]["server"]
        require(
            urlsplit(endpoint).hostname == "127.0.0.1",
            "Expected a loopback API endpoint",
        )
        manager = self.get(
            "deployment", "kueue-controller-manager", "-n", "kueue-system"
        )
        require(
            any(
                c["image"] == MANAGER
                for c in manager["spec"]["template"]["spec"]["containers"]
            ),
            "Expected the repo-pinned Kueue manager",
        )
        require(
            not self.get("clusterqueues")["items"],
            "Use a fresh cluster without any queues",
        )
        for host, name in self.node_names.items():
            self.run(
                "label",
                "node",
                name,
                f"{HOSTNAME}={SERVERS[host]}",
                f"{COMPUTE}=true",
                "--overwrite",
            )
        for ns in (NS, "homelab-models", "homelab-jobs", "homelab-platform", "argocd"):
            self.apply(manifest("v1", "Namespace", ns))
        config = self.args.source / "config/environments/kubernetes"
        queue = self.render(
            "homelab-queue",
            config / "homelab-ci/pool-values.yaml",
            "--set",
            "interactiveHeadroom.flavorsEnabled=true",
            "--set",
            "geminiJobs.enabled=true",
            namespace="kueue-system",
        )
        require(
            ("ResourceFlavor", "homelab-secondary-protected") in queue,
            "Missing protected flavor from #500",
        )
        require(
            ("ValidatingAdmissionPolicy", "homelab-gemini-job-admission") in queue,
            "Missing native Job admission policy from #507",
        )
        chat = self.render(
            "homelab-llm-chat",
            config / "homelab/llm-chat-values.yaml",
            "--set",
            "portable=true,groupedAdmission=true,interactiveHeadroom=true",
        )
        deployment = chat[("Deployment", "open-webui")]
        require(
            {c["name"] for c in deployment["spec"]["template"]["spec"]["containers"]}
            == {"open-webui", "litellm"},
            "Missing grouped Chat producer from #501",
        )
        self.roles["open-webui"] = deployment
        pins = [
            f"portableRelease.images.{role}=ghcr.io/tusharsariya/gemini-studio@sha256:{digit * 64}"
            for role, digit in zip(
                ("web", "generation", "compression", "sync"), "1234", strict=True
            )
        ]
        studio = self.render(
            "homelab-gemini-studio",
            config / "homelab/gemini-values.yaml",
            "--set",
            ",".join(
                (
                    "enabled=true,portable=true,migration=false,compact=false,interactiveHeadroom=true",
                    "expose=false,syncEnabled=false,megaCmd=false",
                    "fullBackup.enabled=false,fullBackup.incremental=false",
                    "portableRelease.sourceRevision=" + "1" * 40,
                    *pins,
                )
            ),
        )
        for role in ("gemini-studio", "gemini-generation"):
            require(
                ("Deployment", role) in studio,
                f"Missing portable Gemini Deployment {role}; include #506 in the candidate",
            )
            self.roles[role] = studio[("Deployment", role)]
        require(
            ("ConfigMap", "gemini-background-jobs") in studio,
            "Missing portable Gemini Job templates; include #506 in the candidate",
        )
        jobs = studio[("ConfigMap", "gemini-background-jobs")]["data"]
        for key in ("compression", "sync"):
            self.roles["gemini-" + key] = yaml.safe_load(jobs[key + ".yaml"])
        self.headroom_authorization = {
            ("ValidatingAdmissionPolicy", f"homelab-interactive-headroom-{kind}")
            for kind in ("pods", "deployments", "replicasets", "jobs")
        } <= queue.keys()
        self.apply(*queue.values())
        for role in ("gemini-studio", "gemini-sync-owner"):
            self.apply(
                manifest(
                    "v1", "ServiceAccount", role, NS, automountServiceAccountToken=False
                )
            )
        self.apply(
            manifest("v1", "ServiceAccount", "gemini-dispatcher", "homelab-platform")
        )
        self.apply(
            manifest(
                "rbac.authorization.k8s.io/v1",
                "Role",
                "fixture-dispatch",
                NS,
                rules=[
                    {"apiGroups": ["batch"], "resources": ["jobs"], "verbs": ["create"]}
                ],
            ),
            manifest(
                "rbac.authorization.k8s.io/v1",
                "RoleBinding",
                "fixture-dispatch",
                NS,
                roleRef={
                    "apiGroup": "rbac.authorization.k8s.io",
                    "kind": "Role",
                    "name": "fixture-dispatch",
                },
                subjects=[
                    {
                        "kind": "ServiceAccount",
                        "name": "gemini-dispatcher",
                        "namespace": "homelab-platform",
                    }
                ],
            ),
        )
        self.apply(
            manifest("v1", "ServiceAccount", "argocd-application-controller", "argocd"),
            manifest(
                "rbac.authorization.k8s.io/v1",
                "Role",
                "fixture-release",
                NS,
                rules=[
                    {
                        "apiGroups": ["apps"],
                        "resources": ["deployments"],
                        "verbs": ["create"],
                    }
                ],
            ),
            manifest(
                "rbac.authorization.k8s.io/v1",
                "RoleBinding",
                "fixture-release",
                NS,
                roleRef={
                    "apiGroup": "rbac.authorization.k8s.io",
                    "kind": "Role",
                    "name": "fixture-release",
                },
                subjects=[
                    {
                        "kind": "ServiceAccount",
                        "namespace": "argocd",
                        "name": "argocd-application-controller",
                    }
                ],
            ),
        )
        self.run(
            "patch",
            "admissioncheck",
            self.scheduler.CHECK,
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
                                "reason": "Fixture",
                                "message": "Simulated host readiness",
                                "lastTransitionTime": time.strftime(
                                    "%Y-%m-%dT%H:%M:%SZ", time.gmtime()
                                ),
                            }
                        ]
                    }
                }
            ),
        )
        self.run(
            "wait",
            "clusterqueue/homelab-compute",
            "--for=condition=Active",
            "--timeout=60s",
        )
        self.catalog = json.loads(
            (config / "homelab-ci/runner-catalog.json").read_text()
        )

    def workloads(self):
        return self.get("workloads", "-A")["items"]

    def key(self, workload):
        meta = workload["metadata"]
        [owner] = [o for o in meta["ownerReferences"] if o.get("controller")]
        return self.owners.get(meta["uid"], f"{meta['namespace']}/{owner['name']}")

    def link(self, workload, role):
        pod_key = self.key(workload)
        app_key = f"{NS}/{role}"
        if pod_key != app_key:
            self.events.setdefault(app_key, {}).update(self.events.pop(pod_key, {}))
            self.owners[workload["metadata"]["uid"]] = app_key

    def mark(self, key, transition):
        self.events.setdefault(key, {}).setdefault(
            transition, round(time.monotonic() - self.start, 3)
        )

    def tick(self):
        workloads = self.workloads()
        nodes = self.get("nodes")["items"]
        simulated = []
        for host, name in self.node_names.items():
            node = next(n for n in nodes if n["metadata"]["name"] == name)
            node["metadata"]["name"] = SERVERS[host]
            simulated.append(node)
        wake = self.scheduler.unreserved_demand(
            {"nodes": simulated, "workloads": workloads},
            self.budgets,
            awake=self.ready,
            recovering=self.recovering,
            unavailable=set(SERVERS) - self.eligible,
            headroom=self.headroom,
        )
        for host in sorted(wake - (self.ready | self.recovering)):
            self.wakes.append(host)
            self.mark(host, "simulated_wake_requested")
            self.recovering.add(host)
        self.scheduler.reconcile_quotas(
            self,
            {host: self.budgets[host] for host in self.ready},
            headroom=self.headroom,
        )
        allowed = self.scheduler.admission_budget(
            workloads,
            self.budgets,
            self.ready,
            registry_ready="secondary" in self.ready,
        )
        usage = {host: dict.fromkeys(RESOURCES, Decimal(0)) for host in SERVERS}
        for workload in workloads:
            key = self.key(workload)
            self.mark(key, "queued")
            require(not condition(workload, "Evicted"), "Fixture Workload was evicted")
            if self.scheduler.finished(workload):
                self.mark(key, "released")
                continue
            status = workload.get("status", {})
            hosts = self.scheduler.assigned_hosts(workload)
            if hosts:
                require(len(hosts) == 1, "A fixture reservation spans multiple workers")
                host = next(iter(hosts))
                self.mark(key, "reserved")
                for assignment in status["admission"]["podSetAssignments"]:
                    for resource in RESOURCES:
                        used = assignment.get("resourceUsage", {}).get(resource, 0)
                        usage[host][resource] += Decimal(self.quantity(used))
            if condition(workload, "Admitted"):
                self.mark(key, "admitted")
            operations = self.scheduler.admission_patch(
                workload,
                self.ready if workload["metadata"]["uid"] in allowed else set(),
                registry_ready="secondary" in self.ready,
            )
            if operations:
                self.guarded("workload", workload, operations, status=True)
        for host, totals in usage.items():
            peak = self.pressure.setdefault(host, {})
            for r, used in totals.items():
                quota = Decimal(self.quantity(self.budgets.get(host, {}).get(r, 0)))
                require(used <= quota, f"Reservation exceeds {host} {r} fixture budget")
                peak[r] = max(peak.get(r, 0), float(used))
        return workloads

    def wait(self, predicate, message, timeout=95):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = predicate(self.tick())
            if value:
                return value
            time.sleep(0.3)
        raise RuntimeError(message)

    def workload(self, name, admitted=True):
        def match(workloads):
            for w in workloads:
                if any(
                    owner["name"] == name
                    for owner in w["metadata"].get("ownerReferences", [])
                ):
                    if admitted and condition(w, "Admitted"):
                        return w
                    if not admitted and any(
                        c["type"] == "QuotaReserved"
                        and c["status"] == "False"
                        and c.get("reason") == "Pending"
                        for c in w.get("status", {}).get("conditions", [])
                    ):
                        return w
            return None

        return self.wait(
            match, f"{name} did not become {'admitted' if admitted else 'pending'}"
        )

    def runner(self, name, host=None):
        entry = self.catalog["homelab-talos-light"]
        requests = {
            "cpu": f"{entry['cpu'] * 500}m",
            "memory": f"{entry['memory']}Mi",
            "ephemeral-storage": f"{entry['scratch']}Mi",
        }
        template = {
            "spec": {
                "priorityClassName": "homelab-nonpreempting",
                "nodeSelector": {COMPUTE: "true"},
                "schedulingGates": [{"name": "kueue.x-k8s.io/admission"}],
                "containers": [
                    {
                        "name": name,
                        "resources": {"requests": requests, "limits": requests},
                    }
                ],
            }
        }
        pod = manifest(
            "v1", "Pod", name, "arc-runners", spec=safe_template(template, host)["spec"]
        )
        pod["metadata"]["labels"] = {
            "kueue.x-k8s.io/queue-name": "ci",
            "kueue.x-k8s.io/priority-class": "homelab-compute",
        }
        return pod

    def job(self, role, suffix):
        job = deepcopy(self.roles[role])
        if role == "gemini-compression":
            # Leave room for protected startup on a four-core hosted runner.
            job["spec"]["template"]["spec"]["containers"][0]["resources"]["requests"][
                "cpu"
            ] = "1500m"
        return {
            "apiVersion": job["apiVersion"],
            "kind": "Job",
            "metadata": {
                **job["metadata"],
                "name": f"{role}-{suffix}",
                "namespace": NS,
            },
            "spec": {**job["spec"], "template": safe_template(job["spec"]["template"])},
        }

    def interactive(self, role, host):
        app = self.roles[role]
        dep = {
            "apiVersion": app["apiVersion"],
            "kind": "Deployment",
            "metadata": {**app["metadata"], "namespace": NS},
            "spec": {
                **app["spec"],
                "replicas": 1,
                "template": safe_template(app["spec"]["template"], host, service=role),
            },
        }
        selector = dep["spec"]["template"]["spec"]["nodeSelector"]
        for label in (
            "homelab.tfdraw.dev/llm-chat-owner",
            "homelab.tfdraw.dev/gemini-studio-owner",
        ):
            if selector.get(label) == "true":
                for worker, node in self.node_names.items():
                    value = "=true" if worker == host else "-"
                    self.run("label", "node", node, label + value, "--overwrite")
        self.mark(f"{NS}/{role}", "submitted")
        self.run(f"--as={RELEASE}", "create", "-f", "-", data=dep)
        self.apply(
            manifest(
                "v1",
                "Service",
                role,
                NS,
                spec={"selector": {"app": role}, "ports": [{"port": 7071}]},
            ),
        )

    def submit(self, obj, *, dispatcher=False, check=True):
        meta = obj["metadata"]
        self.mark(f"{meta['namespace']}/{meta['name']}", "submitted")
        flags = [f"--as={DISPATCHER}"] if dispatcher else []
        return self.run(*flags, "create", "-f", "-", data=obj, check=check)

    def pods(self, namespace, selector=None):
        flags = ["-l", selector] if selector else []
        return self.get("pods", "-n", namespace, *flags)["items"]

    def pod(self, namespace, name=None, selector=None, ready=False):
        def match(_):
            pods = self.pods(namespace, selector)
            matches = [
                p
                for p in pods
                if (not name or p["metadata"]["name"] == name)
                and (not ready or condition(p, "Ready"))
            ]
            require(len(matches) <= 1, "Duplicate live fixture Pods")
            return matches[0] if matches else None

        return self.wait(
            match, f"{name or selector} fixture Pod did not become visible/ready"
        )

    def release(self, pod):
        meta = pod["metadata"]
        name, ns, uid = meta["name"], meta["namespace"], meta["uid"]
        self.run("exec", "-n", ns, name, "--", "touch", "/tmp/finish")
        retired = self.wait(
            lambda _: (
                p
                if (p := self.get("pod", name, "-n", ns))["status"]["phase"]
                == "Succeeded"
                else None
            ),
            f"{name} did not complete",
        )
        require(retired["metadata"]["uid"] == uid, "Runner replaced before completion")
        digest = next(c["name"] for c in pod["spec"]["containers"])
        payload = (digest.encode() * (2**21 // len(digest) + 1))[: 2**21]
        require(
            "complete " + hashlib.sha256(payload).hexdigest()
            in self.run("logs", "-n", ns, name).stdout,
            f"{name} lost its output",
        )
        owner = meta.get("labels", {}).get("batch.kubernetes.io/job-name", name)
        workload_key = f"{ns}/{owner}"
        self.wait(
            lambda workloads: all(
                self.key(w) != workload_key or self.scheduler.finished(w)
                for w in workloads
            ),
            f"{name} completed without releasing quota",
        )
        self.mark(workload_key, "released")

    def totals(self, pods):
        values = dict.fromkeys(RESOURCES, Decimal(0))
        for pod in pods:
            values["pods"] += 1
            for r in RESOURCES[:3]:
                values[r] += Decimal(self.requests(pod, r))
        return values

    def budgets_for(self, standard, active_headroom, *, reserve=None):
        reserve = reserve or dict(zip(RESOURCES, ("2", "4Gi", "6Gi", "4"), strict=True))
        for host, jobs in standard.items():
            totals = self.totals(jobs)
            self.budgets[host] = {
                r: format(
                    totals[r] + (self.quantity(reserve[r]) if active_headroom else 0),
                    "f",
                )
                for r in RESOURCES
            }
        self.headroom = dict.fromkeys(standard, reserve) if active_headroom else {}

    def request(self, pod, container, url):
        result = self.run(
            "exec",
            "-n",
            NS,
            pod,
            "-c",
            container,
            "--",
            "python3",
            "-B",
            "-c",
            "import urllib.request,sys; print(urllib.request.urlopen(sys.argv[1],timeout=3).read().decode())",
            url,
        )
        return json.loads(result.stdout)

    def interactive_ready(self, host):
        for role, container in (
            ("open-webui", "open-webui"),
            ("gemini-generation", "generation"),
            ("gemini-studio", "web"),
        ):
            pod = self.pod(NS, selector=f"app={role}", ready=True)
            self.mark(f"{NS}/{role}", "ready")
            require(
                pod["spec"]["nodeName"] == self.node_names[host],
                "Interactive Pod on wrong worker",
            )
            workloads = [
                w
                for w in self.workloads()
                if condition(w, "Admitted")
                and any(
                    o["uid"] == pod["metadata"]["uid"]
                    for o in w["metadata"].get("ownerReferences", [])
                )
            ]
            require(len(workloads) == 1, f"{role} must own one admitted Workload")
            self.link(workloads[0], role)
            require(
                self.scheduler.interactive_priority(workloads[0]),
                f"{role} lost interactive priority",
            )
            flavors = {
                f
                for a in workloads[0]["status"]["admission"]["podSetAssignments"]
                for f in a["flavors"].values()
            }
            require(
                len(flavors) == 1 and next(iter(flavors)).endswith("-protected"),
                f"{role} lost protected headroom",
            )
            path = "http://127.0.0.1:7071/fixture/contention"
            first = self.request(pod["metadata"]["name"], container, path)
            self.mark(f"{NS}/{role}", "first_response")
            second = self.request(pod["metadata"]["name"], container, path)
            require(
                first
                == second
                == {
                    "result": hashlib.sha256(b"contention").hexdigest(),
                    "executions": 1,
                },
                "Fake provider replay or response mismatch",
            )

    def cleanup(self):
        for namespace, kinds in ((NS, "deployment,job"), ("arc-runners", "pod")):
            self.run(
                "delete",
                kinds,
                "--all",
                "-n",
                namespace,
                "--wait=true",
                "--timeout=45s",
            )

        self.ready = set()

        def clear(workloads):
            if workloads:
                return False
            queue = self.get("clusterqueue", "homelab-compute")
            observed = any(
                active["type"] == "Active"
                and active.get("observedGeneration") == queue["metadata"]["generation"]
                for active in queue["status"]["conditions"]
            )
            quotas = (
                r["nominalQuota"]
                for g in queue["spec"]["resourceGroups"]
                for f in g["flavors"]
                for r in f["resources"]
            )
            return (
                observed
                and not queue["status"].get("reservingWorkloads", 0)
                and all(not self.quantity(quota) for quota in quotas)
            )

        self.wait(clear, "Kueue workload or reservation leaked")
        for key, times in self.events.items():
            if "reserved" in times:
                self.mark(key, "released")

    def observe_runtime(self, host):
        node = self.node_names[host]
        fields = {
            "working_set_bytes": ("memory", "workingSetBytes"),
            "ephemeral_used_bytes": ("ephemeral-storage", "usedBytes"),
            "cpu_nanocores": ("cpu", "usageNanoCores"),
        }
        metrics = self.usage.setdefault(host, dict.fromkeys(fields))
        for _ in range(3):
            self.tick()
            summary = json.loads(
                self.run(
                    "get", "--raw", f"/api/v1/nodes/{node}/proxy/stats/summary"
                ).stdout
            )
            pods = [
                pod
                for pod in summary.get("pods", [])
                if pod["podRef"]["namespace"] in (NS, "arc-runners")
            ]
            for name, (metric, field) in fields.items():
                sample = [
                    pod[metric][field] for pod in pods if field in pod.get(metric, {})
                ]
                if sample:
                    metrics[name] = max(metrics[name] or 0, sum(sample))
            time.sleep(2)

    def start_standard(self, runner, jobs):
        self.submit(runner)
        name = runner["metadata"]["name"]
        self.workload(name)
        running = [self.pod("arc-runners", name=name, ready=True)]
        for job in jobs:
            self.submit(job, dispatcher=True)
            name = job["metadata"]["name"]
            self.workload(name)
            running.append(self.pod(NS, selector=f"job-name={name}", ready=True))
        return running

    def check_denial(self):
        target = self.job("gemini-sync", "spoof")
        target["metadata"]["labels"]["kueue.x-k8s.io/priority-class"] = (
            "homelab-interactive"
        )
        self.expect_denial(target, "standard priority", dispatcher=True)

    def expect_denial(self, obj, reason, *, dispatcher=False):
        flags = [f"--as={DISPATCHER}"] if dispatcher else []
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            denied = self.run(
                *flags,
                "create",
                "--dry-run=server",
                "-f",
                "-",
                data=obj,
                check=False,
            )
            if denied.returncode and reason in denied.stderr:
                return
            time.sleep(0.3)
        raise RuntimeError(
            f"Expected denial for {obj['metadata']['name']}: {reason}. {denied.stderr.strip()}"
        )

    def check_protected_boundary(self):
        if not self.headroom_authorization:
            return {
                "status": "blocked",
                "reason": "Candidate lacks the protected headroom admission policies",
            }
        exact = {
            "key": PROTECTED,
            "operator": "Equal",
            "value": "true",
            "effect": "NoSchedule",
        }
        for toleration in (exact, {"operator": "Exists"}):
            runner = self.runner("fixture-arc-protected-spoof")
            runner["spec"]["tolerations"] = [toleration]
            reason = "Protected headroom requires an authorized interactive producer and exact toleration"
            self.expect_denial(runner, reason)
            job = self.job("gemini-sync", "protected-spoof")
            job["spec"]["template"]["spec"]["tolerations"] = [toleration]
            self.expect_denial(job, reason, dispatcher=True)
        return {"status": "pass", "denials": 4}

    def run_saturation(self, split, both):
        host = "secondary"
        runner = self.runner("fixture-arc-02", host)
        jobs = [
            self.job("gemini-compression", "filler"),
            self.job("gemini-sync", "filler"),
        ]
        standard = {
            host: [{"spec": runner["spec"]}, *[job["spec"]["template"] for job in jobs]]
        }
        if both:
            overflow = self.runner("fixture-arc-overflow")
            standard["primary"] = [overflow]
        self.budgets_for(standard, split)
        self.eligible = self.ready = set(standard)
        running = self.start_standard(runner, jobs)
        if both:
            self.submit(overflow)
            workload = self.workload("fixture-arc-overflow")
            require(
                self.scheduler.assigned_hosts(workload) == {"primary"},
                "Unpinned ARC fixture did not spill to the eligible worker",
            )
            running.append(
                self.pod("arc-runners", name="fixture-arc-overflow", ready=True)
            )
        waiter = self.job("gemini-sync", "waiting")
        self.submit(waiter, dispatcher=True)
        self.workload("gemini-sync-waiting", admitted=False)
        if split:
            for role in self.roles:
                if role in ("open-webui", "gemini-studio", "gemini-generation"):
                    self.interactive(role, host)
            self.interactive_ready(host)
            self.workload("gemini-sync-waiting", admitted=False)
            self.observe_runtime(host)
        else:
            self.interactive("open-webui", host)
            pod = self.pod(NS, selector="app=open-webui")
            pending = self.workload(pod["metadata"]["name"], admitted=False)
            self.link(pending, "open-webui")
            require(
                not condition(pod, "Ready"),
                "Priority-only control unexpectedly started",
            )
        for pod in running:
            self.release(pod)
        waiter_pod = self.pod(NS, selector="job-name=gemini-sync-waiting", ready=True)
        self.release(waiter_pod)

    def run_primary(self):
        host = "primary"
        jobs = [
            self.job("gemini-compression", "primary"),
            self.job("gemini-sync", "primary"),
        ]
        self.budgets_for({host: [job["spec"]["template"] for job in jobs]}, True)
        self.eligible = self.ready = {host}
        for job in jobs:
            self.submit(job, dispatcher=True)
            self.workload(job["metadata"]["name"])
        for role in ("open-webui", "gemini-generation", "gemini-studio"):
            self.interactive(role, host)
        self.interactive_ready(host)
        self.observe_runtime(host)
        require(not self.wakes, "A paused or unavailable peer was woken")
        for job in jobs:
            pod = self.pod(
                NS, selector=f"job-name={job['metadata']['name']}", ready=True
            )
            self.release(pod)

    def run_asleep(self):
        jobs = [self.job("gemini-sync", "cold")]
        standard = {h: [jobs[0]["spec"]["template"]] for h in SERVERS}
        self.budgets_for(standard, True)
        self.eligible = set(SERVERS)
        self.ready = set()
        self.submit(jobs[0], dispatcher=True)
        for role in ("open-webui", "gemini-generation", "gemini-studio"):
            self.interactive(role, "secondary")
        self.wait(
            lambda _: self.wakes == ["secondary"], "Cold demand did not select 02 first"
        )
        for _ in range(3):
            require(
                not any(condition(w, "Admitted") for w in self.tick()),
                "A workload entered admission before simulated wake completed",
            )
            time.sleep(0.3)
        from homelab_capacity.journal import Journal

        # Restart the observer with the durable simulated wake intent, keeping Kueue alive.
        with TemporaryDirectory() as private:
            Journal(private).write("fixture-wake.json", sorted(self.recovering))
            restart = copy(self)
            restart.events, restart.pressure, restart.wakes = {}, {}, []
            restart.recovering = set(Journal(private).read("fixture-wake.json"))
            restart.tick()
        require(restart.wakes == [], "Wake repeated after restart replay")
        self.ready = restart.recovering
        self.mark("secondary", "simulated_wake_ready")
        self.interactive_ready("secondary")
        self.observe_runtime("secondary")
        pod = self.pod(NS, selector="job-name=gemini-sync-cold", ready=True)
        self.release(pod)
        require(
            self.wakes == ["secondary"], "Cold startup unnecessarily woke worker 01"
        )

    def run_scratch_pressure(self):
        self.eligible = set(SERVERS)
        profile = dict(zip(RESOURCES, ("4", "6Gi", "7Gi", "5"), strict=True))
        self.budgets = {host: profile.copy() for host in SERVERS}
        self.headroom = dict.fromkeys(
            SERVERS,
            {
                "cpu": "2",
                "memory": "4Gi",
                "ephemeral-storage": "6Gi",
                "pods": "4",
            },
        )
        impossible = self.job("gemini-compression", "impossible")
        request = impossible["spec"]["template"]["spec"]["containers"][0]["resources"]
        request["requests"] = {**request["requests"], "ephemeral-storage": "2Ti"}
        request["limits"] = {**request["limits"], "ephemeral-storage": "2Ti"}
        denial = self.submit(impossible, dispatcher=True, check=False)
        require(
            denial.returncode
            and "homelab-compute-feasibility-job" in denial.stderr
            and "Requested ephemeral-storage" in denial.stderr,
            "The Job feasibility policy did not report the impossible scratch request",
        )
        self.submit(self.job("gemini-compression", "pressure"), dispatcher=True)
        self.workload("gemini-compression-pressure", admitted=False)
        require(not self.wakes, "Temporarily oversized scratch work caused a wake")
        self.budgets["secondary"]["ephemeral-storage"] = "8Gi"
        self.wait(
            lambda _: self.wakes == ["secondary"],
            "Increased scratch did not make 02 usable",
        )
        self.ready = {"secondary"}
        self.mark("secondary", "simulated_wake_ready")
        pod = self.pod(NS, selector="job-name=gemini-compression-pressure", ready=True)
        self.release(pod)

    def scenario(self, name):
        self.start = time.monotonic()
        self.events, self.owners, self.pressure, self.usage = {}, {}, {}, {}
        self.eligible, self.ready, self.recovering = set(), set(), set()
        self.budgets, self.headroom, self.wakes = {}, {}, []
        burst = None
        try:
            if name == "priority-only":
                self.run_saturation(False, False)
            elif name == "worker-02-saturated":
                self.run_saturation(True, False)
            elif name == "both-awake-overflow":
                self.run_saturation(True, True)
            elif name == "worker-01-only":
                self.run_primary()
            elif name == "both-asleep":
                self.run_asleep()
            elif name == "bounded-image-burst":
                from burst import run_burst

                burst = run_burst(self)
            else:
                self.run_scratch_pressure()
        finally:
            self.cleanup()
        return {
            "status": "pass",
            "elapsed_seconds": round(time.monotonic() - self.start, 3),
            "events_seconds": self.events,
            "peak_reserved": self.pressure,
            "sampled_runtime_max": self.usage,
            "simulated_wakes": self.wakes,
            **({"burst": burst} if burst else {}),
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cluster", required=True)
    parser.add_argument("--kubeconfig", type=Path, required=True)
    parser.add_argument("--source", type=Path, default=ROOT)
    parser.add_argument("--scenario", action="append", choices=SCENARIOS)
    args = parser.parse_args()
    require(
        (args.source / "charts/homelab-queue").is_dir(),
        "Expected a candidate repository checkout",
    )
    args.source = args.source.resolve()
    os.environ["HOMELAB_SERVICE_HOST"] = "secondary"
    sys.path.insert(0, str(args.source / "controllers/homelab-capacity/src"))
    from homelab_capacity import kueue
    from homelab_capacity.capacity import quantity, requests

    from homelab_capacity.errors import RetryObservation
    from homelab_capacity.kube import Kube

    kubernetes = Kube({"kubectl": "kubectl", "kubeconfig": str(args.kubeconfig)})
    kubernetes.command += ["--context", f"kind-{args.cluster}"]
    fixture = Fixture(args, kueue, quantity, requests, kubernetes, RetryObservation)
    revision = command(
        ["git", "-C", str(args.source), "rev-parse", "HEAD"]
    ).stdout.strip()
    selected = args.scenario or SCENARIOS
    results = {
        name: {"status": "blocked", "reason": "Scenario was not reached"}
        for name in selected
    }
    boundary = {"status": "blocked", "reason": "Preparation did not complete"}
    try:
        fixture.prepare()
        fixture.check_denial()
        try:
            boundary = fixture.check_protected_boundary()
        except RuntimeError as error:
            boundary = {"status": "fail", "reason": str(error)}
            raise
        for name in selected:
            print(f"Running {name}", file=sys.stderr, flush=True)
            try:
                results[name] = fixture.scenario(name)
            except RuntimeError as error:
                results[name] = {"status": "fail", "reason": str(error)}
                raise
    finally:
        print(
            json.dumps(
                {
                    "candidate_revision": revision,
                    "scenarios": results,
                    "protected_authorization": boundary,
                    "blocked": BLOCKED,
                },
                sort_keys=True,
                indent=2,
            )
        )


if __name__ == "__main__":
    main()
