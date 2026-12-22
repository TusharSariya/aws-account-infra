"""Guards and isolated, short-lived worker for the one-time Chat release."""

import copy
import json
import os
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NS = "homelab-services"
POOL = "homelab.tfdraw.dev/stateless-compute"
OWNER = "homelab.tfdraw.dev/llm-chat-owner"
SELECTOR = {POOL: "true", OWNER: "true"}
GATEWAY = "llm-chat-gateway"
FENCE = {"app": GATEWAY, "homelab.tfdraw.dev/chat-maintenance": "true"}
SOURCE = "talos-worker-01"
TARGET = "talos-worker-02"
CLAIM = "open-webui-data"
VOLUME = "pvc-b00b4463-0fff-4b34-bfa8-ee3302e6837c"
RECEIPT = "llm-chat-frozen-backup"


def check(condition, message):
    if not condition:
        raise ValueError(message)


def portable(docs):
    specs = [docs["Deployment", name]["spec"] for name in ("litellm", "open-webui")]
    pods = [s["template"]["spec"] for s in specs]
    if not any(OWNER in p["nodeSelector"] for p in pods):
        return False
    check(
        all(
            s.get("replicas") == 1 and s["strategy"]["type"] == "Recreate"
            for s in specs
        )
        and all(
            p["nodeSelector"] == SELECTOR
            and not p.get("nodeName")
            and not p.get("affinity")
            and not p.get("automountServiceAccountToken", True)
            and not any("persistentVolumeClaim" in v for v in p["volumes"])
            for p in pods
        ),
        "Incomplete portable release",
    )
    env = {e["name"]: e for e in pods[1]["containers"][0]["env"]}
    check(
        env["DATABASE_URL"]["value"]
        == (
            "postgresql://chat_runtime.mbodjqdemlvzhbjzzjhv:$(CHAT_DB_PASSWORD)"
            "@aws-2-us-east-1.pooler.supabase.com:5432/postgres?sslmode=verify-full&sslrootcert=/identity/ca.crt"
        )
        and env["WEBUI_SECRET_KEY"]["valueFrom"]["secretKeyRef"]
        == {"name": "llm-chat-secrets", "key": "WEBUI_SECRET_KEY"}
        and env["S3_BUCKET_NAME"]["value"]
        == "homelab-llm-chat-992382747916-us-east-1-an"
        and env["DATABASE_SCHEMA"]["value"] == "chat"
        and env["VECTOR_DB"]["value"] == "pgvector"
        and env["STORAGE_PROVIDER"]["value"] == "s3",
        "Unapproved storage target",
    )
    return True


def ready(node):
    return (
        node["metadata"]["labels"].get(POOL) == "true"
        and not node["spec"].get("unschedulable")
        and not any(
            t["effect"] in ("NoSchedule", "NoExecute")
            for t in node["spec"].get("taints", [])
        )
        and any(
            c["type"] == "Ready" and c["status"] == "True"
            for c in node["status"]["conditions"]
        )
    )


def owner(kube):
    nodes = kube("get", "nodes")["items"]
    marked = [n for n in nodes if n["metadata"]["labels"].get(OWNER) == "true"]
    if not marked:
        return None
    check(
        len(marked) == 1
        and marked[0]["metadata"]["name"] in (SOURCE, TARGET)
        and ready(marked[0]),
        "Invalid Chat assignment",
    )
    return marked[0]["metadata"]["name"]


def frozen(kube, head):
    service = kube("get", "service", GATEWAY)
    slices = kube(
        "get", "endpointslices", "-l", "kubernetes.io/service-name=" + GATEWAY
    )
    check(
        service["spec"]["selector"] == FENCE
        and not any(s.get("endpoints") for s in slices["items"]),
        "Chat ingress must remain closed",
    )
    receipt = kube("get", "secret", RECEIPT)
    info = receipt["metadata"]["annotations"]
    check(
        receipt.get("immutable")
        and info["head"] == head
        and 0 <= time.time() - float(info["at"]) < 3600
        and info["gateway"] == service["metadata"]["uid"]
        and info["claim"] == kube("get", "pvc", CLAIM)["metadata"]["uid"]
        and info["storage"]
        == kube("get", "secret", "llm-chat-storage")["metadata"]["uid"]
        and kube("get", "pvc", CLAIM)["spec"]["volumeName"] == VOLUME,
        "Stale backup or changed storage",
    )
    for name in ("open-webui", "litellm"):
        dep = kube("get", "deployment", name)
        check(
            dep["spec"]["replicas"] == 0
            and dep["metadata"]["uid"] == info[name]
            and not kube("get", "pods", "-l", "app=" + name)["items"],
            "Source still active",
        )
    return receipt["metadata"]["uid"]


def worker(docs, name, mode):
    check(mode in ("transfer", "probe") and portable(docs), "Invalid transfer mode")
    pod = copy.deepcopy(docs["Deployment", "open-webui"]["spec"]["template"]["spec"])
    (container,) = pod["containers"]
    (data,) = [v for v in pod["volumes"] if v["name"] == "data"]
    env = {
        "CHAT_DB_PASSWORD",
        "DATABASE_URL",
        "DATABASE_SCHEMA",
        "AWS_EC2_METADATA_DISABLED",
        "AWS_CONFIG_FILE",
        "OFFLINE_MODE",
        "HF_HUB_OFFLINE",
        "TRANSFORMERS_OFFLINE",
    }
    if mode == "transfer":
        env.add("WEBUI_SECRET_KEY")
        data.pop("emptyDir")
        data["persistentVolumeClaim"] = {"claimName": CLAIM, "readOnly": True}
        container["env"].append(
            {
                "name": "BACKUP_DIGEST",
                "valueFrom": {"secretKeyRef": {"name": RECEIPT, "key": "digest"}},
            }
        )
        env.add("BACKUP_DIGEST")
    container["env"] = [e for e in container["env"] if e["name"] in env]
    container["env"].extend(
        [
            {"name": "HOME", "value": "/tmp"},
            {"name": "PYTHONDONTWRITEBYTECODE", "value": "1"},
            {"name": "DATA_DIR", "value": "/tmp/webui"},
        ]
    )
    pod["volumes"] = [v for v in pod["volumes"] if v["name"] != "activity"]
    container["volumeMounts"] = [
        v for v in container["volumeMounts"] if v["name"] != "activity"
    ]
    for m in container["volumeMounts"]:
        if m["name"] == "data":
            m["readOnly"] = True
    for key in ("readinessProbe", "livenessProbe", "ports", "startupProbe"):
        container.pop(key, None)
    # Embed reviewed code only. No record, filename or credential enters CI.
    sources = {
        f: (ROOT / "apps/platform/llm-chat" / f).read_text()
        for f in ("snapshot.py", "transfer.py", "objects.py", "production.py")
    }
    code = (
        "import sys,runpy,pathlib\n"
        f"for name,src in {sources!r}.items(): (pathlib.Path('/tmp')/name).write_text(src)\n"
        "sys.path.insert(0,'/tmp')\nrunpy.run_path('/tmp/production.py',run_name='__main__')"
    )
    container.update(command=["python3", "-c"], args=[code, mode])
    pod.update(
        nodeSelector={
            "kubernetes.io/hostname": SOURCE if mode == "transfer" else TARGET
        },
        restartPolicy="Never",
        activeDeadlineSeconds=600,
    )
    labels = {"app": name}
    policy = copy.deepcopy(docs["NetworkPolicy", "open-webui"])
    policy["metadata"] = {"name": name, "namespace": NS}
    policy["spec"].update(podSelector={"matchLabels": labels}, ingress=[])
    policy["spec"]["egress"] = [
        e
        for e in policy["spec"]["egress"]
        if not any("podSelector" in t for t in e["to"])
    ]
    return policy, {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name, "namespace": NS, "labels": labels},
        "spec": pod,
    }


def run_worker(kube, run, docs, mode):
    name = "chat-" + mode + "-" + os.urandom(5).hex()
    policy, pod = worker(docs, name, mode)
    created = []
    try:
        for obj in (policy, pod):
            current = kube("create", "-f", "-", obj=obj)
            created.append((obj["kind"], current["metadata"]["uid"]))
        for _ in range(160):
            current = kube("get", "pod", name)
            check(current["metadata"]["uid"] == created[-1][1], "Pod changed")
            if current["status"]["phase"] in ("Failed", "Succeeded"):
                break
            time.sleep(4)
        if current["status"]["phase"] != "Succeeded":
            # Only the reviewed wrapper emits frame numbers. Never forward raw logs.
            try:
                result = json.loads(
                    run("kubectl", "-n", NS, "logs", name, "-c", "open-webui")
                )
                lines = [
                    line
                    for file, line in result["frames"]
                    if file
                    in {"production.py", "objects.py", "snapshot.py", "transfer.py"}
                    and type(line) is int
                ]
                print(
                    "Private migration failure, reviewed code lines", lines, flush=True
                )
            except (ValueError, TypeError, KeyError):
                pass
            raise ValueError("Private migration worker failed")
        response = json.loads(
            run("kubectl", "-n", NS, "logs", name, "-c", "open-webui")
        )
        if mode == "probe":
            check(response == {"probe": "ok", "tables": 0}, "Target not empty")
        else:
            check(
                response.get("rows", 0) > 0 and response.get("files", 0) >= 3,
                "Incomplete import",
            )
        print("Verified Chat " + mode, flush=True)
    finally:
        for kind, uid in reversed(created):
            check(
                kube("get", kind, name)["metadata"]["uid"] == uid,
                "Unexpected resource identity",
            )
            run(
                "kubectl",
                "-n",
                NS,
                "delete",
                kind,
                name,
                "--wait=true",
                "--timeout=60s",
            )


def migrate(kube, run, docs):
    # Called only after the owner-approved deployment retained its reviewed SHA.
    head = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())[
        "pull_request"
    ]["head"]["sha"]
    receipt = frozen(kube, head)
    check(
        owner(kube) is None and ready(kube("get", "node", TARGET)), "Target unavailable"
    )
    dep = kube("get", "deployment", "retained-host-coordinator", ns="homelab-platform")
    check(
        dep["status"].get("readyReplicas") == 1
        and dep["spec"]["template"]["spec"]["containers"][0]["image"].endswith(
            "@sha256:c3887b9e8cbb5199b09c1759ee8ceffd3a15a905d20531440cb01a8d887176fd"
        ),
        "Unverified coordinator",
    )
    run_worker(kube, run, docs, "probe")
    check(frozen(kube, head) == receipt, "Fence changed")
    run_worker(kube, run, docs, "transfer")
    check(frozen(kube, head) == receipt, "Verify committed data before continuing")


def activate(kube, run):
    # The Argo application deliberately ignores replica counts. Generate real
    # demand from inside the fenced gateway and let the coordinator assign it.
    for name in ("open-webui", "litellm"):
        dep = kube("get", "deployment", name)
        check(
            dep["spec"]["template"]["spec"]["nodeSelector"] == SELECTOR,
            "Rollout incomplete",
        )
    run(
        "kubectl",
        "-n",
        NS,
        "exec",
        "deployment/" + GATEWAY,
        "--",
        "python",
        "-c",
        "import http.client; c=http.client.HTTPConnection('127.0.0.1',8080,timeout=60); "
        "c.request('GET','/',headers={'Connection':'close','Accept':'text/html'}); c.getresponse().close()",
    )
    for _ in range(140):
        if owner(kube) == TARGET and all(
            kube("get", "deployment", n)["status"].get("readyReplicas") == 1
            for n in ("litellm", "open-webui")
        ):
            return
        time.sleep(5)
    raise ValueError("Chat did not become ready on worker 02")
