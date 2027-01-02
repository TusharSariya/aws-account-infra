"""An idle grouped Chat Pod must not keep its worker awake, and nothing else may pass."""

import copy
import json
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from homelab_capacity import chat, kueue
from homelab_capacity import placement as p
from homelab_capacity.config import INVENTORY
from homelab_capacity.coordinator import Coordinator
from homelab_capacity.journal import Journal
from homelab_capacity.kube import RESOURCES
from homelab_capacity.policy import NODES, classify

FLAVOR = {"primary": "homelab-worker", "secondary": "homelab-secondary"}
READY = {"type": "Ready", "status": "True"}
ADMITTED = {"type": "Admitted", "status": "True"}
QUEUED = {p.QUEUE: p.INTERACTIVE}


def meta(name, uid=None, namespace=chat.NAMESPACE, **extra):
    return {"name": name, "uid": uid or name, "namespace": namespace, **extra}


def ref(kind, name, uid=None):
    return {"kind": kind, "name": name, "uid": uid or name, "controller": True}


def web_deployment(replicas):
    return {
        "metadata": meta("open-webui", labels=dict(QUEUED), generation=1),
        "spec": {
            "replicas": replicas,
            "strategy": {"type": "Recreate"},
            "selector": {"matchLabels": {"app": "open-webui"}},
            "template": {
                "metadata": {"labels": dict(QUEUED, app="open-webui")},
                "spec": {
                    "nodeSelector": dict(p.SELECTOR),
                    "containers": [
                        {
                            "name": n,
                            "resources": {
                                "requests": {
                                    "cpu": "100m",
                                    "memory": "512Mi",
                                    "ephemeral-storage": "256Mi",
                                }
                            },
                        }
                        for n in p.NAMES
                    ],
                },
            },
        },
        "status": {"observedGeneration": 1, "readyReplicas": replicas},
    }


def llm_deployment():
    return {
        "metadata": meta("litellm", generation=1),
        "spec": {
            "replicas": 0,
            "strategy": {"type": "Recreate"},
            "selector": {"matchLabels": {"app": "litellm"}},
            "template": {"spec": {"nodeSelector": dict(p.SELECTOR)}},
        },
        "status": {"observedGeneration": 1},
    }


def chat_pod(host):
    return {
        "metadata": meta(
            "open-webui-rs-x",
            "web-pod",
            labels=dict(QUEUED, app="open-webui"),
            ownerReferences=[ref("ReplicaSet", "open-webui-rs", "rs")],
        ),
        "spec": {"nodeName": NODES[host], "serviceAccountName": "open-webui"},
        "status": {"phase": "Running", "conditions": [dict(READY)]},
    }


def chat_workload(host):
    return {
        "metadata": meta(
            "pod-open-webui",
            "web-workload",
            ownerReferences=[ref("Pod", "open-webui-rs-x", "web-pod")],
        ),
        "spec": {"queueName": p.INTERACTIVE},
        "status": {
            "admission": {
                "clusterQueue": "homelab-compute",
                "podSetAssignments": [{"count": 1, "flavors": {"cpu": FLAVOR[host]}}],
            },
            "conditions": [dict(ADMITTED)],
        },
    }


def snapshot(host):
    objects = {key: [] for key in RESOURCES}
    objects["deployments"] = [web_deployment(1), llm_deployment()]
    objects["replicasets"] = [
        {
            "metadata": meta(
                "open-webui-rs",
                "rs",
                ownerReferences=[ref("Deployment", "open-webui")],
            )
        }
    ]
    objects["pods"] = [chat_pod(host)]
    objects["workloads"] = [chat_workload(host)]
    objects["deployments"][0]["spec"]["template"]["spec"]["nodeSelector"][
        p.HOSTNAME
    ] = NODES[host]
    objects["nodes"] = [
        {
            "metadata": {
                "name": v["node"],
                "uid": v["node_uid"],
                "labels": {p.POOL: "true"} | ({p.OWNER: "true"} if h == host else {}),
                "annotations": {},
            },
            "spec": {},
            "status": {"nodeInfo": {"systemUUID": v["system_uuid"]}, "conditions": []},
        }
        for h, v in INVENTORY.items()
    ]
    return objects


@pytest.mark.parametrize("host", ["primary", "secondary"])
def test_running_grouped_chat_is_not_demand(host):
    assert classify(host, snapshot(host)) == (False, [])


def _second_workload(o):
    other = copy.deepcopy(o["workloads"][0])
    other["metadata"].update(uid="second", name="second")
    o["workloads"].append(other)


def _unrelated_workload(o):
    other = copy.deepcopy(o["workloads"][0])
    other["metadata"] = meta("ci", "ci", "arc-runners")
    o["workloads"].append(other)


BOUNDARIES = {
    "workload namespace": lambda o: o["workloads"][0]["metadata"].update(
        namespace="homelab-jobs"
    ),
    "workload queue": lambda o: o["workloads"][0]["spec"].update(
        queueName="homelab-background"
    ),
    "workload without owner": lambda o: o["workloads"][0]["metadata"].pop(
        "ownerReferences"
    ),
    "workload second owner": lambda o: o["workloads"][0]["metadata"][
        "ownerReferences"
    ].append({"kind": "Pod", "uid": "other"}),
    "workload non-controller": lambda o: o["workloads"][0]["metadata"][
        "ownerReferences"
    ][0].update(controller=False),
    "workload pod uid": lambda o: o["workloads"][0]["metadata"]["ownerReferences"][
        0
    ].update(uid="x"),
    "workload not admitted": lambda o: o["workloads"][0]["status"].pop("conditions"),
    "two workloads": _second_workload,
    "unrelated workload": _unrelated_workload,
    "pod namespace": lambda o: o["pods"][0]["metadata"].update(
        namespace="homelab-jobs"
    ),
    "pod app": lambda o: o["pods"][0]["metadata"]["labels"].update(app="other"),
    "pod queue": lambda o: o["pods"][0]["metadata"]["labels"].pop(p.QUEUE),
    "pod account": lambda o: o["pods"][0]["spec"].update(serviceAccountName="default"),
    "pod other node": lambda o: o["pods"][0]["spec"].update(nodeName="talos-cp-01"),
    "pod unready": lambda o: o["pods"][0]["status"].update(conditions=[]),
    "pod pending": lambda o: o["pods"][0]["status"].update(phase="Pending"),
    "pod terminating": lambda o: o["pods"][0]["metadata"].update(
        deletionTimestamp="now"
    ),
    "replicaset uid": lambda o: o["replicasets"][0]["metadata"].update(uid="x"),
    "replicaset owner": lambda o: o["replicasets"][0]["metadata"]["ownerReferences"][
        0
    ].update(uid="x"),
    "replicaset owner kind": lambda o: o["replicasets"][0]["metadata"][
        "ownerReferences"
    ][0].update(kind="StatefulSet"),
    "split layout": lambda o: (
        o["deployments"][0]["metadata"].pop("labels"),
        o["deployments"][0]["spec"]["template"]["spec"]["nodeSelector"].pop(p.HOSTNAME),
        o["deployments"][1]["spec"].update(replicas=1),
    ),
}


@pytest.mark.parametrize("fault", BOUNDARIES)
def test_anything_ambiguous_stays_demand(fault):
    objects = snapshot("secondary")
    BOUNDARIES[fault](objects)
    assert classify("secondary", objects)[0]


def test_malformed_reservation_still_blocks():
    objects = snapshot("secondary")
    flavors = objects["workloads"][0]["status"]["admission"]["podSetAssignments"][0]
    flavors["flavors"]["cpu"] = "unknown"
    assert classify("secondary", objects)[1]


@pytest.mark.parametrize("pod_present", [True, False])
def test_only_the_recorded_retiring_pod_is_exempt_while_stopped(pod_present):
    objects = snapshot("secondary")
    objects["deployments"][0]["spec"]["replicas"] = 0
    if pod_present:
        objects["pods"][0]["metadata"]["deletionTimestamp"] = "now"
        objects["pods"][0]["status"]["conditions"] = []
    else:
        objects["pods"] = []
    assert classify("secondary", objects)[0]
    assert classify("secondary", objects, retiring_chat={"another"})[0]
    assert not classify("secondary", objects, retiring_chat={"web-pod"})[0]
    objects["deployments"][0]["spec"]["replicas"] = 1
    assert classify("secondary", objects, retiring_chat={"web-pod"})[0]


class World:
    """The coordinator's real tick against simulated Kubernetes, Kueue and power."""

    def __init__(self, tmp_path, monkeypatch, host):
        self.host, self.clock, self.wakes = host, 1000.0, 0
        monkeypatch.setattr(time, "monotonic", lambda: self.clock)
        self.power = {h: "on" if h == host else "off" for h in INVENTORY}
        self.vm = {h: "running" if h == host else "stopped" for h in INVENTORY}
        self.activity, self.runs, self.pending_runs = time.time() - 3600, 0, 0
        self.lease_fresh, self.linger, self.pod_number = True, 0, 0
        o = self.objects = snapshot(host)
        for node in o["nodes"]:
            node["status"]["allocatable"] = {
                "cpu": "16",
                "memory": "64Gi",
                "ephemeral-storage": "200Gi",
                "pods": "100",
            }
        for h in INVENTORY:
            for name in ("cilium", "kube-proxy"):
                o["pods"].append(
                    {
                        "metadata": meta(
                            name + h,
                            namespace="kube-system",
                            ownerReferences=[ref("DaemonSet", name)],
                        ),
                        "spec": {"nodeName": NODES[h]},
                        "status": {"phase": "Running", "conditions": [dict(READY)]},
                    }
                )
        o["pods"].append(
            {
                "metadata": meta("gateway", "gw", labels={"app": chat.GATEWAY}),
                "spec": {"nodeName": "talos-cp-01"},
                "status": {"phase": "Running", "conditions": [dict(READY)]},
            }
        )
        o["leases"] = [{"metadata": meta(chat.GATEWAY, annotations={}), "spec": {}}]
        o["clusters"] = [
            {
                "metadata": meta("apps-db", namespace="homelab-data", annotations={}),
                "spec": {},
                "status": {"conditions": [dict(READY)]},
            }
        ]
        self.queue = {
            "metadata": {"name": "homelab-compute", "generation": 1},
            "spec": {
                "resourceGroups": [
                    {
                        "flavors": [
                            {
                                "name": name,
                                "resources": [
                                    {"name": r, "nominalQuota": "0"}
                                    for r in (
                                        "cpu",
                                        "memory",
                                        "ephemeral-storage",
                                        "pods",
                                    )
                                ],
                            }
                            for name in FLAVOR.values()
                        ]
                    }
                ]
            },
        }
        self.check = {
            "metadata": {"name": kueue.CHECK, "generation": 1},
            "spec": {"controllerName": kueue.CONTROLLER},
            "status": {"conditions": [{"type": "Active", "status": "True"}]},
        }
        journal = Journal(tmp_path)
        journal.write(
            "acceptance.json",
            dict.fromkeys(
                ["always_on", "dns", "capacity", "storage", "wake", "independence"],
                True,
            )
            | {"shutdown_hosts": list(INVENTORY)},
        )
        self.controller = Coordinator(
            {
                "modes": dict.fromkeys(INVENTORY, "automatic"),
                "gateways": [
                    {
                        "host": "primary",
                        "activityPolicy": "open-webui",
                        "namespace": chat.NAMESPACE,
                        "name": chat.GATEWAY,
                    }
                ],
                "capacity": {"pool": {"dynamic": True}},
            },
            kube=self,
            management=self,
            journal=journal,
        )
        self.cluster()

    # Management plane.
    def power_of(self, host):
        return SimpleNamespace(power=self.power[host])

    def pve(self, host, action=None):
        if action == "start-worker":
            self.vm[host] = "running"
        if action == "poweroff":
            self.power[host] = "off"
        return {
            "status": self.vm[host],
            "other_running": [],
            "users": [],
            "active_tasks": [],
        }

    def storage(self, host):
        return {}

    def talos(self, host, *args):
        self.vm[host] = "stopped"

    # Kubernetes API.
    def inventory(self):
        return copy.deepcopy(self.objects)

    def stats(self, host):
        fs = {
            "time": datetime.now(UTC).isoformat(),
            "availableBytes": 100 * 1024**3,
            "usedBytes": 1024**3,
        }
        return {
            "node": {"nodeName": NODES[host], "fs": fs, "runtime": {"imageFs": fs}},
            "pods": [],
        }

    def find(self, resource, name):
        if resource.startswith("clusterqueues"):
            return self.queue
        if resource.startswith("admissionchecks"):
            return self.check
        return next(
            o
            for o in self.objects[resource.split(".")[0]]
            if o["metadata"]["name"] == name
        )

    def get(self, resource, name=None, namespace=None):
        return copy.deepcopy(self.find(resource, name))

    def guarded(self, resource, obj, operations, **_):
        target = self.find(resource, obj["metadata"]["name"])
        for op in operations:
            *parents, key = [
                part.replace("~1", "/").replace("~0", "~")
                for part in op["path"].split("/")[1:]
            ]
            node = target
            for part in parents:
                node = (
                    node[int(part)]
                    if isinstance(node, list)
                    else node.setdefault(part, {})
                )
            if op["op"] == "remove":
                del node[key]
            elif op["op"] != "test":
                node[int(key) if isinstance(node, list) else key] = copy.deepcopy(
                    op["value"]
                )

    patch = guarded

    def wait(self, *args):
        return True

    # Controllers and the gateway, advanced once between coordinator ticks.
    def cluster(self):
        o = self.objects
        for h, node in zip(INVENTORY, o["nodes"], strict=True):
            up = self.power[h] == "on" and self.vm[h] == "running"
            node["status"]["conditions"] = [dict(READY)] if up else []
        web = o["deployments"][0]
        pods = [
            x
            for x in o["pods"]
            if x["metadata"].get("labels", {}).get("app") == "open-webui"
        ]
        if not web["spec"]["replicas"]:
            web["status"]["readyReplicas"] = 0
            if pods and "deletionTimestamp" not in pods[0]["metadata"]:
                pods[0]["metadata"]["deletionTimestamp"] = "now"
                pods[0]["status"]["conditions"] = []
                self.linger = 2
            elif pods:
                o["pods"].remove(pods[0])
            elif self.linger:
                self.linger -= 1
            else:
                o["workloads"] = []
        elif not pods:
            self.pod_number += 1
            pod = chat_pod(self.host)
            pod["metadata"]["uid"] = f"web-pod-{self.pod_number}"
            pod["spec"].pop("nodeName")
            pod["status"] = {"phase": "Pending"}
            pod["spec"]["nodeSelector"] = dict(
                web["spec"]["template"]["spec"]["nodeSelector"]
            )
            o["pods"].append(pod)
            workload = chat_workload(self.host)
            workload["metadata"].update(
                uid=f"workload-{self.pod_number}",
                resourceVersion="1",
                ownerReferences=[ref("Pod", "open-webui-rs-x", pod["metadata"]["uid"])],
            )
            workload["spec"].update(
                priority=1000,
                priorityClassRef={
                    "name": p.INTERACTIVE,
                    "kind": "WorkloadPriorityClass",
                    "group": "kueue.x-k8s.io",
                },
                podSets=[{"count": 1, "template": web["spec"]["template"]}],
            )
            workload["status"] = {}
            o["workloads"] = [workload]
        else:
            self.schedule(web, pods[0])
        self.gateway()

    def schedule(self, web, pod):
        workload, status = (
            self.objects["workloads"][0],
            self.objects["workloads"][0]["status"],
        )
        pinned = web["spec"]["template"]["spec"]["nodeSelector"][p.HOSTNAME]
        host = next(h for h, node in NODES.items() if node == pinned)
        quota = self.queue["spec"]["resourceGroups"][0]["flavors"]
        open_quota = next(f for f in quota if f["name"] == FLAVOR[host])["resources"][0]
        if "admission" not in status:
            if kueue.quantity(open_quota["nominalQuota"]):
                workload["status"] = chat_workload(host)["status"] | {
                    "conditions": [],
                    "admissionChecks": [{"name": kueue.CHECK, "state": "Pending"}],
                }
            return
        if status.get("admissionChecks", [{}])[0].get("state") == "Ready":
            status["conditions"] = [dict(ADMITTED)]
        node = next(n for n in self.objects["nodes"] if n["metadata"]["name"] == pinned)
        if (
            dict(ADMITTED) in status["conditions"]
            and node["status"]["conditions"]
            and not node["spec"].get("unschedulable")
        ):
            pod["spec"]["nodeName"] = pinned
            pod["status"] = {"phase": "Running", "conditions": [dict(READY)]}
            web["status"]["readyReplicas"] = 1

    def gateway(self):
        lease = self.objects["leases"][0]
        a = lease["metadata"]["annotations"]
        drain = a.get(chat.DRAIN, "")
        ready = self.objects["deployments"][0]["status"]["readyReplicas"]
        a.update(
            {
                "homelab.tfdraw.dev/active": "0",
                p.ACTIVITY: str(self.activity),
                chat.STARTUP_ACK: drain
                if drain.startswith(chat.STARTUP_PREFIX)
                else "",
                chat.STATUS: json.dumps(
                    {
                        "at": time.time(),
                        "runs": self.runs,
                        "pending": self.pending_runs,
                        "drained": "" if self.runs or self.pending_runs else drain,
                    }
                )
                if ready
                else "",
            }
        )
        age = 0 if self.lease_fresh else 120
        lease["spec"] = {
            "holderIdentity": "gw",
            "renewTime": datetime.fromtimestamp(time.time() - age, UTC).isoformat(),
        }

    def run(self, ticks, until=lambda: False):
        for _ in range(ticks):
            if until():
                return True
            self.clock += 15
            self.controller.tick()
            self.cluster()
        return until()

    @property
    def state(self):
        return self.controller.states[self.host]

    def replicas(self):
        return self.objects["deployments"][0]["spec"]["replicas"]


@pytest.fixture
def world(tmp_path, monkeypatch, request):
    w = World(tmp_path, monkeypatch, getattr(request, "param", "secondary"))
    reads = {
        h: SimpleNamespace(
            get_power=lambda h=h: w.power_of(h),
            ensure_on=lambda h=h: (
                w.power.__setitem__(h, "on"),
                setattr(w, "wakes", w.wakes + 1),
            ),
        )
        for h in INVENTORY
    }
    w.controller.management = SimpleNamespace(
        power=reads.__getitem__, pve=w.pve, storage=w.storage, talos=w.talos
    )
    w.controller.platform.management = w.controller.management
    return w


@pytest.mark.parametrize("world", ["primary", "secondary"], indirect=True)
def test_idle_grouped_chat_sleeps_and_a_later_request_cold_starts_it(world):
    assert world.run(10, lambda: world.state.phase == "idle"), world.state.reason
    assert not world.run(100, lambda: world.state.phase != "idle")
    assert world.run(100, lambda: world.state.phase == "draining"), world.state.reason
    # The worker is not quiesced until the Pod and then its Workload are gone.
    record = world.host + "-platform.json"
    assert world.run(10, lambda: not world.replicas())
    while world.objects["workloads"]:
        assert world.controller.journal.read(record)["phase"] == "captured"
        world.run(1)
        assert world.state.phase == "draining", world.state.reason
    assert world.run(100, lambda: world.state.phase == "off"), world.state.reason
    assert not world.replicas() and not world.objects["workloads"]
    assert not world.run(20, lambda: world.state.phase != "off") and not world.wakes

    world.activity = time.time()
    world.cluster()
    assert world.run(
        100,
        lambda: (
            world.state.phase in {"ready", "idle"}
            and world.objects["deployments"][0]["status"]["readyReplicas"] == 1
            and not world.controller.journal.read(p.INTENT)
        ),
    ), world.state.reason
    assert world.wakes == 1 and p.owner(world.objects) == world.host


@pytest.mark.parametrize(
    "busy", ["runs", "pending_runs", "stale lease", "no lease", "startup"]
)
def test_activity_and_unverified_telemetry_still_prevent_sleep(world, busy):
    if busy in {"runs", "pending_runs"}:
        setattr(world, busy, 1)
    elif busy == "stale lease":
        world.lease_fresh = False
    elif busy == "no lease":
        world.objects["leases"] = []
        world.gateway = lambda: None
    world.cluster()
    if busy == "startup":
        world.controller.journal.write(p.INTENT, {"startup_token": "startup:x"})
    obs = world.controller.observation(world.host, world.inventory())
    assert obs.demand or obs.blockers
    if busy in {"runs", "pending_runs"}:
        assert not world.run(160, lambda: world.state.phase == "draining")


@pytest.mark.parametrize("stopped", [False, True])
def test_a_request_during_drain_cancels_and_restores(world, stopped):
    assert world.run(200, lambda: world.state.phase == "draining"), world.state.reason
    if stopped:
        assert world.run(10, lambda: not world.replicas())
    world.activity = time.time()
    world.cluster()
    assert world.run(
        60,
        lambda: (
            world.state.phase in {"ready", "idle"}
            and world.objects["deployments"][0]["status"]["readyReplicas"] == 1
        ),
    ), world.state.reason
    assert world.vm[world.host] == "running"
