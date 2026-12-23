#!/usr/bin/env python3
"""Review and run one deny-all, digest-pinned startup fixture."""

import argparse
import hashlib
import json
import re
import runpy
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import yaml
from kueue_capacity import quantity, requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "controllers/homelab-capacity/src"))
EXEC = runpy.run_path(str(ROOT / "scripts/gemini-physical-storage-execution.py"))
CANARY = EXEC["CANARY"]
NS = "homelab-services"
LABEL = "homelab.tfdraw.dev/headroom-measurement"
HOSTS = {"talos-worker-01": "primary", "talos-worker-02": "secondary"}
RESOURCES = ("cpu", "memory", "ephemeral-storage")
STUDIO = CANARY["PINNED_IMAGE"]
ROLES = ("chat-web", "litellm", "studio-web", "mock-generation")

PROVIDER = """
const http=require('node:http');
http.createServer((req,res)=>{
  const replies = {
    '/health': {synthetic:true},
    '/v1/models': {object:'list',data:[{id:'fixture',object:'model'}]},
  };
  if (req.url === '/v1/chat/completions' && req.method === 'POST') {
    let bytes=0;
    req.on('data', part=>{bytes+=part.length;if(bytes>32768)req.destroy()});
    req.on('end',()=>res.writeHead(200,{'content-type':'application/json'}).end(JSON.stringify(
      {id:'fixture',object:'chat.completion',model:'fixture',choices:[{index:0,message:{role:'assistant',content:'synthetic-headroom'},finish_reason:'stop'}]})));
  } else if (req.url in replies) {
    res.writeHead(200,{'content-type':'application/json'}).end(JSON.stringify(replies[req.url]));
  } else res.writeHead(404).end();
}).listen(3004,'127.0.0.1');
"""
LITELLM = """
import json, os
with open('/tmp/models.json','w') as config:
    json.dump({
        'model_list':[{'model_name':'fixture','litellm_params':{
            'model':'openai/fixture','api_base':'http://127.0.0.1:3004/v1',
            'api_key':'unused-synthetic',
        }}],
        'general_settings':{'master_key':'os.environ/LITELLM_MASTER_KEY'},
    },config)
os.execvp('litellm',['litellm','--config','/tmp/models.json','--host','127.0.0.1','--port','4000'])
"""
DRIVE = """
import json, os, urllib.request, time
def fetch(port,path,body=None):
    data=json.dumps(body).encode() if body else None
    headers={'Content-Type':'application/json'}
    if port == 4000:
        headers['Authorization']='Bearer '+os.environ['OPENAI_API_KEY']
    with urllib.request.urlopen(urllib.request.Request(f'http://127.0.0.1:{port}{path}',data,headers),timeout=3) as r:
        return r.read(32768)
for i in range(8):
    fetch(8080,'/health')
    fetch(3000,'/live')
    result=json.loads(fetch(4000,'/v1/chat/completions',{'model':'fixture','messages':[{'role':'user','content':'synthetic'}]}))
    assert result['choices'][0]['message']['content']=='synthetic-headroom'
    time.sleep(1)
print('eight local rounds')
"""


def need(condition, message):
    if not condition:
        raise ValueError(message)


def canonical_image(image):
    repository, digest = image.rsplit("@", 1)
    registry, name = repository.rsplit("/", 1)
    return f"{registry}/{name.split(':', 1)[0]}@{digest}"


def budget(section, resource):
    return {key: str(section[resource][key]) for key in RESOURCES}


def objects(run, node):
    name = "headroom-459-" + run[:16]
    labels = {LABEL: run}
    obj = CANARY["obj"]
    chart = yaml.safe_load((ROOT / "charts/homelab-llm-chat/values.yaml").read_text())
    release = yaml.safe_load(
        (
            ROOT / "config/environments/kubernetes/homelab/llm-chat-values.yaml"
        ).read_text()
    )
    studio = yaml.safe_load(
        (ROOT / "charts/homelab-gemini-studio/values.yaml").read_text()
    )
    common = {
        "HOME": "/tmp",
        "PYTHONDONTWRITEBYTECODE": "1",
        "NO_PROXY": "127.0.0.1,localhost",
    }
    # This key only authorizes the disposable proxy on this Pod's loopback.
    proxy_key = "sk-headroom-fixture-" + run
    roles = [
        (
            "chat-web",
            release["openWebui"]["image"],
            1000,
            "/app/backend",
            [
                "python3",
                "-m",
                "uvicorn",
                "open_webui.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                "8080",
            ],
            common
            | {
                "DATA_DIR": "/app/backend/data",
                "DATABASE_URL": "sqlite:////app/backend/data/webui.db",
                "WEBUI_SECRET_KEY": "headroom-webui-fixture-" + run,
                "WEBUI_AUTH": "false",
                "ENABLE_SIGNUP": "false",
                "ENABLE_OLLAMA_API": "false",
                "OFFLINE_MODE": "true",
                "HF_HUB_OFFLINE": "1",
                "TRANSFORMERS_OFFLINE": "1",
                "SCARF_NO_ANALYTICS": "true",
                "RAG_EMBEDDING_ENGINE": "openai",
                "OPENAI_API_BASE_URL": "http://127.0.0.1:4000/v1",
                "OPENAI_API_KEY": proxy_key,
            },
            chart["openWebui"]["resources"],
        ),
        (
            "litellm",
            release["litellm"]["image"],
            65532,
            "/tmp",
            ["python3", "-B", "-c", LITELLM],
            common
            | {
                "LITELLM_TELEMETRY": "False",
                "LITELLM_LOCAL_MODEL_COST_MAP": "True",
                "LITELLM_MASTER_KEY": proxy_key,
                "XDG_CACHE_HOME": "/tmp/.cache",
                "TIKTOKEN_CACHE_DIR": "/tmp/tiktoken",
            },
            chart["litellm"]["resources"],
        ),
        (
            "studio-web",
            STUDIO,
            1000,
            "/app",
            ["node", "--import", "tsx", "cluster/server.ts"],
            common
            | {
                "STUDIO_CLUSTER": "1",
                "STUDIO_STATE_BACKEND": "legacy",
                "STUDIO_ORIGIN": "http://127.0.0.1:3000",
                "GOOGLE_CLOUD_PROJECT": "synthetic-fixture",
                "CODEC_TOKEN": "unused-synthetic",
                "SYNC_TOKEN": "unused-synthetic",
                "SYNC_URL": "http://127.0.0.1:3004",
                "NEXT_TELEMETRY_DISABLED": "1",
                "AWS_EC2_METADATA_DISABLED": "true",
                "TSX_DISABLE_CACHE": "1",
            },
            studio["portableRelease"]["resources"]["web"],
        ),
        (
            "mock-generation",
            STUDIO,
            1000,
            "/tmp",
            ["node", "-e", PROVIDER],
            common,
            studio["portableRelease"]["resources"]["generation"],
        ),
    ]
    roles[0][-1]["requests"].update(release["openWebui"]["resources"]["requests"])
    containers = []
    volumes = []
    for role, image, user, cwd, command, env, resources in roles:
        need(re.search(r"@sha256:[a-f0-9]{64}$", image), "Image pin must be immutable")
        mounts = [{"name": role, "mountPath": "/tmp"}]
        if role == "chat-web":
            volumes.append({"name": "chat-data", "emptyDir": {"sizeLimit": "128Mi"}})
            mounts.append({"name": "chat-data", "mountPath": "/app/backend/data"})
        if role == "studio-web":
            for volume, path in (
                ("images", "/app/generated-images"),
                ("chats", "/app/saved-chats"),
            ):
                volumes.append({"name": volume, "emptyDir": {"sizeLimit": "32Mi"}})
                mounts.append({"name": volume, "mountPath": path})
        volumes.append(
            {
                "name": role,
                "emptyDir": {
                    "sizeLimit": str(resources["limits"]["ephemeral-storage"])
                },
            }
        )
        containers.append(
            {
                "name": role,
                "image": canonical_image(image),
                "imagePullPolicy": "IfNotPresent"
                if role in {"studio-web", "mock-generation"}
                else "Never",
                "workingDir": cwd,
                "command": command,
                "env": [{"name": k, "value": v} for k, v in env.items()],
                "resources": {
                    key: budget(resources, key) for key in ("requests", "limits")
                },
                "volumeMounts": mounts,
                "securityContext": {
                    "runAsNonRoot": True,
                    "runAsUser": user,
                    "runAsGroup": user,
                    "allowPrivilegeEscalation": False,
                    "readOnlyRootFilesystem": True,
                    "capabilities": {"drop": ["ALL"]},
                },
            }
        )
    setup = [
        obj("v1", "ServiceAccount", name, NS, automountServiceAccountToken=False),
        obj(
            "networking.k8s.io/v1",
            "NetworkPolicy",
            name,
            NS,
            spec={
                "podSelector": {"matchLabels": labels},
                "policyTypes": ["Ingress", "Egress"],
            },
        ),
    ]
    pod = obj(
        "v1",
        "Pod",
        name,
        NS,
        spec={
            "serviceAccountName": name,
            "imagePullSecrets": [{"name": CANARY["PULL_SECRET"]}],
            "automountServiceAccountToken": False,
            "enableServiceLinks": False,
            "activeDeadlineSeconds": 150,
            "terminationGracePeriodSeconds": 3,
            "restartPolicy": "Never",
            "nodeSelector": {"kubernetes.io/hostname": node},
            "securityContext": {
                "fsGroup": 1000,
                "seccompProfile": {"type": "RuntimeDefault"},
            },
            "containers": containers,
            "volumes": volumes,
        },
    )
    for resource in [*setup, pod]:
        resource["metadata"]["labels"] = labels
    return setup, pod


def all_items(kube, kind):
    return json.loads(kube.call("get", kind, "-A", "-o", "json"))["items"]


def ready(pod):
    return not pod["metadata"].get("deletionTimestamp") and any(
        c["type"] == "Ready" and c["status"] == "True"
        for c in pod.get("status", {}).get("conditions", [])
    )


def classified_commitment(pod):
    from homelab_capacity import chat, policy, studio

    meta = pod["metadata"]
    namespace = meta["namespace"]
    parent = policy.owner(pod) or {}
    kind, owner = parent.get("kind"), parent.get("name", "")
    if kind == "DaemonSet" and (namespace, owner) in policy.DAEMONSETS:
        return owner, None
    if kind == "Cluster" and (namespace, owner) == ("homelab-data", "apps-db"):
        return owner, None
    if kind == "ReplicaSet" and re.fullmatch(r".+-[a-z0-9]{8,10}", owner):
        name = owner.rsplit("-", 1)[0]
        if (namespace, name) not in policy.PLATFORM | {
            (NS, app) for app in studio.NAMES
        }:
            return None
        if namespace == NS:
            if meta.get("labels", {}).get("app") != name:
                return None
            return name, chat.GATEWAY if name in {
                "open-webui",
                "litellm",
            } else studio.GATEWAY
        return name, None
    return None


def idle_gateways(kube, pods, gateways):
    from homelab_capacity import chat, studio

    activity = {}
    for name in sorted(gateways):
        lease = kube.get("lease", name, NS)
        chat.gateway_lease({"leases": [lease], "pods": pods}, name)
        annotations = lease["metadata"]["annotations"]
        status = chat.read_status(annotations)
        last = float(annotations["homelab.tfdraw.dev/last-activity"])
        need(
            0 <= last <= time.time()
            and annotations["homelab.tfdraw.dev/active"] == "0"
            and status["runs"] == 0
            and status["pending"] == 0,
            "Application gateway is busy or its sample is unverified",
        )
        if name == studio.GATEWAY:
            need(
                type(status.get("background")) is int and status["background"] == 0,
                "Studio background work or idle state is unverified",
            )
            for key in ("foregroundGeneration", "foregroundSync"):
                if key in status:
                    need(
                        type(status[key]["pending"]) is int
                        and status[key]["pending"] == 0,
                        "Studio foreground role is busy or unverified",
                    )
        activity[name] = [
            lease["metadata"]["uid"],
            lease["spec"]["holderIdentity"],
            last,
        ]
    return activity


def node_status(kube, worker, pod, held_uid=None):
    from homelab_capacity import kueue, policy

    node = kube.get("node", worker)
    CANARY["verify_node"](worker, node)
    need(
        not any(
            key in node["metadata"].get("annotations", {})
            for key in (
                "homelab.tfdraw.dev/power-operation",
                "homelab.tfdraw.dev/power-intent",
            )
        ),
        "Worker has a power transition in its Node record",
    )
    cached = {
        name for item in node["status"].get("images", []) for name in item["names"]
    }
    need(
        all(c["image"] in cached for c in pod["spec"]["containers"]),
        "Exact normalized image references are not confirmed in the kubelet cache",
    )
    pods = all_items(kube, "pods")
    commitments = []
    gateways = set()
    cilium_ready = False
    for other in pods:
        meta = other["metadata"]
        spec = other["spec"]
        if other.get("status", {}).get("phase") in ("Succeeded", "Failed"):
            continue
        assigned = spec.get("nodeName")
        if not assigned:
            selected = spec.get("nodeSelector", {}).get("kubernetes.io/hostname")
            owner = policy.owner(other) or {}
            need(
                selected != worker and (selected or owner.get("kind") != "Job"),
                "Pending Pod can introduce active work on the target",
            )
        if assigned != worker:
            continue
        if held_uid and meta["uid"] == held_uid:
            continue
        classification = classified_commitment(other)
        need(
            classification and ready(other) and not spec.get("resources"),
            "Unknown, active job, or unstable platform commitment on target",
        )
        role, gateway = classification
        if meta["namespace"] == "kube-system" and role == "cilium":
            cilium_ready = True
        if gateway:
            gateways.add(gateway)
        commitments.append(
            {
                "uid": meta["uid"],
                "role": role,
                "requests": {key: str(requests(other, key)) for key in RESOURCES},
                "restarts": {
                    c["name"]: c["restartCount"]
                    for key in ("initContainerStatuses", "containerStatuses")
                    for c in other["status"].get(key, [])
                },
            }
        )
    need(cilium_ready, "Cilium is not ready on the selected worker")
    registry_on_target = any(c["role"] == "nexus" for c in commitments)
    for job in all_items(kube, "workloads.kueue.x-k8s.io"):
        if kueue.finished(job):
            continue
        hosts = kueue.assigned_hosts(job)
        uses_target_registry = (
            registry_on_target and job["metadata"]["namespace"] == "arc-runners"
        )
        need(
            hosts and HOSTS[worker] not in hosts and not uses_target_registry,
            "Target worker has active or unassigned queue work",
        )
    activity = idle_gateways(kube, pods, gateways)
    policy_mode = (
        kube.get("configmap", "cilium-config", "kube-system")
        .get("data", {})
        .get("enable-policy")
    )
    need(
        policy_mode in {"default", "always"}, "Cilium policy enforcement is unverified"
    )
    holds = []
    for lease in kube.list(
        "leases", "homelab-platform", selector="homelab.tfdraw.dev/power-hold=true"
    ):
        meta = lease["metadata"]
        anno = meta.get("annotations", {})
        if (
            anno.get("homelab.tfdraw.dev/hold-mode") == "freeze"
            and HOSTS[worker] in anno.get("homelab.tfdraw.dev/hosts", "").split(",")
            and anno.get("homelab.tfdraw.dev/frozen-" + HOSTS[worker]) == meta["uid"]
        ):
            holds.append(meta["uid"])
    need(len(holds) == 1, "An exclusive acknowledged operator freeze is required")
    summary = json.loads(
        kube.call("get", "--raw", f"/api/v1/nodes/{worker}/proxy/stats/summary")
    )
    need(summary["node"]["nodeName"] == worker, "Worker summary identity changed")
    disk_limit = sum(
        quantity(c["resources"]["limits"]["ephemeral-storage"])
        for c in pod["spec"]["containers"]
    )
    for fs in (summary["node"]["fs"], summary["node"]["runtime"]["imageFs"]):
        when = datetime.fromisoformat(fs["time"])
        need(
            0 <= (datetime.now(UTC) - when).total_seconds() <= 30
            and quantity(fs["availableBytes"]) >= disk_limit + quantity("8Gi"),
            "Worker filesystem measurements are stale or too full",
        )
    allocatable = node["status"]["allocatable"]
    totals = {
        key: sum(quantity(c["requests"][key]) for c in commitments) for key in RESOURCES
    }
    limits = {
        key: sum(
            quantity(c["resources"]["limits"][key]) for c in pod["spec"]["containers"]
        )
        for key in RESOURCES
    }
    for key in RESOURCES:
        need(
            totals[key] + limits[key] <= quantity(allocatable[key]),
            f"Insufficient worker {key} envelope",
        )
    need(len(commitments) + 1 <= int(allocatable["pods"]), "Insufficient Pod slots")
    for metric in ("cpu", "memory"):
        when = datetime.fromisoformat(summary["node"][metric]["time"])
        need(
            0 <= (datetime.now(UTC) - when).total_seconds() <= 30,
            "Worker CPU or memory sample is stale",
        )
    cpu_used = quantity(summary["node"]["cpu"]["usageNanoCores"]) / 10**9
    need(
        cpu_used + limits["cpu"] <= quantity(allocatable["cpu"]),
        "Insufficient observed CPU margin",
    )
    need(
        quantity(summary["node"]["memory"]["availableBytes"])
        >= limits["memory"] + quantity("2Gi"),
        "Insufficient observed memory margin",
    )
    return {
        "uid": node["metadata"]["uid"],
        "hold_uid": holds[0],
        "commitments": sorted(commitments, key=lambda c: c["uid"]),
        "activity": activity,
        "allocatable": {key: allocatable[key] for key in (*RESOURCES, "pods")},
    }


def review(kube, run, revision, worker):
    need(
        bool(CANARY["RUN"].fullmatch(run) and re.fullmatch(r"[a-f0-9]{40}", revision)),
        "Require a fresh run ID and immutable revision",
    )
    setup, pod = objects(run, worker)
    for item in [*setup, pod]:
        need(
            not kube.get(item["kind"], item["metadata"]["name"], NS, ignore=True),
            "Fixture name already exists",
        )
    EXEC["check_isolation"](kube, NS, (), smoke=[pod])
    state = node_status(kube, worker, pod)
    plan = {
        "run": run,
        "revision": revision,
        "worker": worker,
        "state": state,
        "setup": setup,
        "pod": pod,
    }
    return plan, hashlib.sha256(EXEC["canonical"](plan)).hexdigest()


def verified(actual, expected):
    meta = actual["metadata"]
    need(
        all(meta.get(k) == v for k, v in expected["metadata"].items())
        and not meta.get("ownerReferences")
        and not meta.get("finalizers"),
        "Fixture metadata or ownership changed",
    )
    if expected["kind"] == "ServiceAccount":
        need(
            actual.get("automountServiceAccountToken") is False
            and not actual.get("secrets")
            and not actual.get("imagePullSecrets"),
            "Disposable ServiceAccount contains credentials",
        )
        return
    spec = expected["spec"]
    if expected["kind"] == "NetworkPolicy":
        need(actual["spec"] == spec, "Network deny policy changed")
        return
    observed = actual["spec"]
    tolerations = [
        {
            "key": "node.kubernetes.io/" + key,
            "operator": "Exists",
            "effect": "NoExecute",
            "tolerationSeconds": 300,
        }
        for key in ("not-ready", "unreachable")
    ]
    need(
        all(entry in tolerations for entry in observed.get("tolerations", [])),
        "Unexpected fixture tolerations",
    )
    need(
        all(observed.get(k) == v for k, v in spec.items() if k != "containers"),
        "Fixture placement or runtime restrictions changed",
    )
    allowed = {
        *spec,
        "dnsPolicy",
        "serviceAccount",
        "schedulerName",
        "tolerations",
        "priority",
        "preemptionPolicy",
        "nodeName",
    }
    need(
        not set(observed) - allowed
        and observed.get("schedulerName") == "default-scheduler",
        "Unexpected admission-injected Pod settings",
    )
    need(
        not observed.get("nodeName")
        or observed["nodeName"] == spec["nodeSelector"]["kubernetes.io/hostname"],
        "Unexpected worker assignment",
    )
    need(
        len(observed["containers"]) == len(spec["containers"]),
        "Unexpected fixture containers",
    )
    for live, wanted in zip(observed["containers"], spec["containers"], strict=True):
        need(
            all(live.get(k) == v for k, v in wanted.items())
            and not set(live)
            - set(wanted)
            - {"terminationMessagePath", "terminationMessagePolicy"},
            "Unexpected fixture container command, mounts or credentials",
        )


ENDPOINTS = {
    "Pod": ("/api/v1", "pods"),
    "ServiceAccount": ("/api/v1", "serviceaccounts"),
    "NetworkPolicy": ("/apis/networking.k8s.io/v1", "networkpolicies"),
}


def clean(kube, item, uid):
    kind = item["kind"]
    name = item["metadata"]["name"]
    for attempt in range(3):
        current = kube.get(kind, name, NS, ignore=True)
        if not current:
            return
        meta = current["metadata"]
        need(
            uid
            and meta["uid"] == uid
            and meta["namespace"] == NS
            and meta["name"] == name
            and meta["labels"] == item["metadata"]["labels"],
            "Cleanup ownership changed; preserve the deny policy",
        )
        group, resource = ENDPOINTS[kind]
        try:
            kube.call(
                "delete",
                "--raw",
                f"{group}/namespaces/{NS}/{resource}/{name}",
                "-f",
                "-",
                document={
                    "apiVersion": "v1",
                    "kind": "DeleteOptions",
                    "preconditions": {
                        "uid": uid,
                        "resourceVersion": meta["resourceVersion"],
                    },
                },
            )
            if kind == "Pod":
                kube.call(
                    "wait",
                    "--for=delete",
                    f"pod/{name}",
                    "-n",
                    NS,
                    "--timeout=25s",
                    timeout=35,
                )
            return
        except RuntimeError:
            if attempt == 2:
                raise


def sample(kube, worker, name, uid):
    doc = json.loads(
        kube.call("get", "--raw", f"/api/v1/nodes/{worker}/proxy/stats/summary")
    )
    need(doc["node"]["nodeName"] == worker, "Kubelet identity changed")
    matches = [
        p
        for p in doc.get("pods", [])
        if p["podRef"] == {"name": name, "namespace": NS, "uid": uid}
    ]
    if len(matches) != 1:
        return None
    pod = matches[0]
    result = {}
    for key, section, field in (
        ("cpu_nanocores", "cpu", "usageNanoCores"),
        ("working_set_bytes", "memory", "workingSetBytes"),
        ("ephemeral_used_bytes", "ephemeral-storage", "usedBytes"),
    ):
        metric = pod.get(section, {})
        if "time" not in metric or field not in metric:
            continue
        when = datetime.fromisoformat(metric["time"])
        if 0 <= (datetime.now(UTC) - when).total_seconds() <= 30:
            result[key] = metric[field]
    return result or None


def startup_reasons(status):
    waiting_categories = {
        "ErrImageNeverPull": "image-unavailable-under-pull-policy",
        "ErrImagePull": "image-pull-failed",
        "ImagePullBackOff": "image-pull-backoff",
        "InvalidImageName": "invalid-image-reference",
        "CreateContainerConfigError": "container-config-error",
        "CreateContainerError": "container-create-error",
        "RunContainerError": "container-run-error",
    }
    results = []
    for container in status.get("containerStatuses", []):
        name = container.get("name")
        if name not in ROLES:
            continue
        state = container.get("state", {})
        waiting = state.get("waiting", {})
        if "terminated" in state:
            terminated = state["terminated"]
            if terminated.get("reason") == "OOMKilled":
                category = "container-out-of-memory"
            elif terminated.get("exitCode") == 0:
                category = "unexpected-process-completion"
            else:
                category = "nonzero-process-exit"
        else:
            category = waiting_categories.get(waiting.get("reason"))
        if category:
            results.append(f"{name}={category}")
    return ", ".join(sorted(results))


def verify_runtime_pins(statuses, containers):
    pinned = {c["name"]: c["image"].rsplit("@", 1)[-1] for c in containers}
    actual = {s["name"]: s.get("imageID", "").rsplit("@", 1)[-1] for s in statuses}
    need(actual == pinned, "Runtime image IDs do not match the reviewed pins")


def execute(kube, plan, digest, expected):
    EXEC["require_reviewed_digest"](digest, expected)
    worker, pod = plan["worker"], plan["pod"]
    name = pod["metadata"]["name"]
    created = []
    policies = {}

    def check_boundary(uid=None):
        need(
            node_status(kube, worker, pod, uid) == plan["state"],
            "Reviewed worker or freeze changed",
        )
        EXEC["check_isolation"](kube, NS, (), policies, smoke=[pod])

    def create(item):
        # The policy is installed before anything can start a workload.
        dry = kube.create(item, dry_run=True)
        verified(dry, item)
        actual = kube.create(item)
        created.append((item, actual["metadata"]["uid"]))
        verified(actual, item)
        return actual

    check_boundary()
    try:
        sa, deny = plan["setup"]
        create(sa)
        actual_deny = create(deny)
        policies[name] = actual_deny
        check_boundary()
        actual = create(pod)
        uid = actual["metadata"]["uid"]
        start = time.monotonic()
        samples = {"startup": [], "active": []}
        commands = (
            "exec",
            "-n",
            NS,
            name,
            "-c",
            "chat-web",
            "--",
            "python3",
            "-B",
            "-c",
        )
        # All checks use loopback from the credential-free workload network namespace.
        readiness = (
            "import urllib.request;"
            " [urllib.request.urlopen('http://127.0.0.1:'+p,timeout=1).close()"
            " for p in ('8080/health','4000/health/liveliness','3000/live','3004/health')]"
        )
        while time.monotonic() - start < 90:
            check_boundary(uid)
            current = kube.get("pod", name, NS)
            verified(current, pod)
            need(current["metadata"]["uid"] == uid, "Fixture UID changed")
            status = current.get("status", {})
            need(
                status.get("phase") not in {"Failed", "Succeeded"},
                startup_reasons(status) or "fixture-terminated",
            )
            measured = sample(kube, worker, name, uid)
            if measured:
                samples["startup"].append(measured)
            statuses = status.get("containerStatuses", [])
            if len(statuses) == len(pod["spec"]["containers"]) and all(
                stat["ready"] and stat["restartCount"] == 0 for stat in statuses
            ):
                verify_runtime_pins(statuses, pod["spec"]["containers"])
                try:
                    kube.call(*commands, readiness, timeout=10)
                except RuntimeError:
                    pass
                else:
                    break
            time.sleep(1)
        else:
            raise ValueError(
                startup_reasons(status) or "fixture-loopback-readiness-timeout"
            )
        ready_seconds = round(time.monotonic() - start, 3)
        with ThreadPoolExecutor(max_workers=1) as pool:
            load = pool.submit(kube.call, *commands, DRIVE, timeout=40)
            while not load.done():
                check_boundary(uid)
                measured = sample(kube, worker, name, uid)
                if measured:
                    samples["active"].append(measured)
                time.sleep(1)
            need(
                load.result().strip() == b"eight local rounds",
                "Loopback fixture receipts did not verify",
            )
        check_boundary(uid)
        for phase in samples.values():
            need(
                any(len(frame) == 3 for frame in phase),
                "No fresh complete kubelet sample in a measurement phase",
            )
        peak = {
            stage: {
                key: max((frame[key] for frame in rows if key in frame), default=None)
                for key in (
                    "cpu_nanocores",
                    "working_set_bytes",
                    "ephemeral_used_bytes",
                )
            }
            for stage, rows in samples.items()
        }
        return {
            "digest": digest,
            "worker": worker,
            "ready_seconds": ready_seconds,
            "peak_sampled": peak,
            "frames": {key: len(value) for key, value in samples.items()},
            "verified_local_rounds": 8,
            "source": "disposable single-Pod exact-image fixture",
        }
    finally:
        # Any ownership or cleanup failure leaves the deny policy in place.
        for item, uid in reversed(created):
            clean(kube, item, uid)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("plan", "apply"))
    parser.add_argument("--run", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--worker", choices=HOSTS, required=True)
    parser.add_argument("--kubeconfig", required=True)
    parser.add_argument("--kubectl", required=True)
    parser.add_argument("--reviewed-digest", default="")
    args = parser.parse_args()
    try:
        kube = EXEC["Kube"](args.kubectl, args.kubeconfig)
        plan, digest = review(kube, args.run, args.revision, args.worker)
        if args.operation == "plan":
            result = {
                "digest": digest,
                "worker": args.worker,
                "revision": args.revision,
                "run": args.run,
                "images": {
                    c["name"]: c["image"] for c in plan["pod"]["spec"]["containers"]
                },
                "fixture_pod_requests": {
                    key: str(requests(plan["pod"], key)) for key in RESOURCES
                },
                "known_platform_roles": sorted(
                    c["role"] for c in plan["state"]["commitments"]
                ),
                "worker_allocatable": plan["state"]["allocatable"],
            }
        else:
            result = execute(kube, plan, digest, args.reviewed_digest)
        print(json.dumps(result))
    except (
        ValueError,
        KeyError,
        OSError,
        TypeError,
        RuntimeError,
        subprocess.SubprocessError,
    ) as error:
        # Kubernetes callers suppress response bodies. Emit only explicit gate messages.
        print(
            f"Protected physical headroom fixture stopped ({error})",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
