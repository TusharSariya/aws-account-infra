"""Private workstation operations for the protected portable Chat release."""

import argparse
import base64
import json
import os
import re
import sys
import time
from pathlib import Path

import backup
from snapshot import fingerprint, require

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "scripts"))
import chat_cutover as cut

NS = cut.NS
PRIVATE = Path.home() / ".local/share/homelab-portal"
SSH = [
    "ssh",
    "-o",
    "BatchMode=yes",
    "-o",
    "StrictHostKeyChecking=yes",
    "tushar@10.0.0.181",
]
REMOTE = """set -eu
p="$HOME/.local/share/main-control-plane/private"
export KUBECONFIG="$p/kubeconfig"
k="$p/kubectl"
test "$("$k" config view --minify -o jsonpath='{.clusters[0].cluster.server}')" = https://10.0.0.231:6443
"""


def kube(*args, obj=None, ns=NS):
    import shlex

    data = json.dumps(obj).encode() if obj is not None else None
    command = shlex.join(["-n", ns, *args, "-o", "json"])
    raw = backup.run([*SSH, REMOTE + 'exec "$k" ' + command], data)
    return json.loads(raw) if raw.strip() else None


def patch(kind, name, obj, path, before, after):
    guard = [
        {"op": "test", "path": "/metadata/uid", "value": obj["metadata"]["uid"]},
        {"op": "test", "path": path, "value": before},
        {"op": "replace", "path": path, "value": after},
    ]
    kube("patch", kind, name, "--type=json", "--patch-file=/dev/stdin", obj=guard)


def create(name, files, annotations=None):
    manifest = {
        "apiVersion": "v1",
        "kind": "Secret",
        "type": "Opaque",
        "metadata": {"name": name, "namespace": NS, "annotations": annotations or {}},
        "immutable": name == cut.RECEIPT,
        "data": {k: base64.b64encode(v).decode() for k, v in files.items()},
    }
    require(
        kube("create", "-f", "-", "--dry-run=server", obj=manifest)["data"]
        == manifest["data"],
        "Secret validation failed",
    )
    require(
        kube("create", "-f", "-", obj=manifest)["data"] == manifest["data"],
        "Enrollment failed",
    )


def enroll():
    ca = ROOT / "live/aws/staging/workloads/llm-chat/ca.pem"
    pki = PRIVATE / "chat-pki"
    cert, key = pki / "tls.crt", pki / "tls.key"
    backup.run(["openssl", "verify", "-CAfile", str(ca), str(cert)])
    backup.run(["openssl", "x509", "-in", str(cert), "-noout", "-checkend", "2592000"])
    require(
        backup.run(["openssl", "x509", "-in", str(cert), "-noout", "-pubkey"])
        == backup.run(["openssl", "pkey", "-in", str(key), "-pubout"]),
        "Client mismatch",
    )
    password = (PRIVATE / "llm-chat.runtime").read_bytes().strip()
    require(
        re.fullmatch(rb"[a-zA-Z0-9_-]{32,128}", password), "Unsafe database password"
    )
    create(
        "llm-chat-storage",
        {
            "tls.crt": cert.read_bytes(),
            "tls.key": key.read_bytes(),
            "password": password,
            "ca.crt": (ROOT / "platform/databases/prod-ca-2021.crt").read_bytes(),
        },
    )


def idle():
    lease = kube("get", "lease", cut.GATEWAY)
    a = lease["metadata"]["annotations"]
    sample = json.loads(a["homelab.tfdraw.dev/chat-status"])
    require(
        a["homelab.tfdraw.dev/active"] == "0"
        and not a.get("homelab.tfdraw.dev/chat-drain")
        and 0 <= time.time() - sample["at"] < 20
        and sample["runs"] == sample["pending"] == sample.get("background", 0) == 0,
        "Active Chat or stale telemetry",
    )
    return a["homelab.tfdraw.dev/last-activity"]


def freeze(head):
    require(
        re.fullmatch("[a-f0-9]{40}", head)
        and backup.run(["git", "rev-parse", "HEAD"]).decode().strip() == head,
        "Check reviewed PR head",
    )
    require(
        not kube("get", "secret", cut.RECEIPT, "--ignore-not-found"),
        "Resolve old receipt first",
    )
    svc = kube("get", "service", cut.GATEWAY)
    info = {
        "head": head,
        "gateway": svc["metadata"]["uid"],
        "storage": kube("get", "secret", "llm-chat-storage")["metadata"]["uid"],
        "claim": kube("get", "pvc", cut.CLAIM)["metadata"]["uid"],
    }
    deployments = {}
    for name in ("open-webui", "litellm"):
        dep = kube("get", "deployment", name)
        require(
            dep["spec"]["template"]["spec"]["nodeSelector"]
            == {"homelab.tfdraw.dev/worker-role": "primary"}
            and dep["status"].get("readyReplicas") == dep["spec"]["replicas"] == 1,
            "Require the original healthy writer",
        )
        deployments[name] = dep
        info[name] = dep["metadata"]["uid"]
    last = idle()
    if svc["spec"]["selector"] != cut.FENCE:
        patch(
            "service",
            cut.GATEWAY,
            svc,
            "/spec/selector",
            {"app": cut.GATEWAY},
            cut.FENCE,
        )
    time.sleep(25)
    slices = kube(
        "get", "endpointslices", "-l", "kubernetes.io/service-name=" + cut.GATEWAY
    )
    require(
        not any(s.get("endpoints") for s in slices["items"]) and idle() == last,
        "Wait for drain",
    )
    key = PRIVATE / "chat-recovery.agekey"
    out = backup.backup(PRIVATE / "backups", key)
    payload = backup.restore(out, key)
    digest = fingerprint(payload)
    require(idle() == last, "Work resumed during backup")
    for name, dep in deployments.items():
        patch("deployment", name, dep, "/spec/replicas", 1, 0)
    for _ in range(90):
        if not any(kube("get", "pods", "-l", "app=" + n)["items"] for n in deployments):
            break
        time.sleep(2)
    else:
        raise RuntimeError("Wait for source pods to exit")
    info["at"] = str(time.time())
    create(cut.RECEIPT, {"digest": digest.encode()}, info)
    cut.frozen(kube, head)


def reopen():
    require(cut.owner(kube) == cut.TARGET, "Check the selected worker")
    for name in ("litellm", "open-webui"):
        dep = kube("get", "deployment", name)
        require(
            dep["spec"]["template"]["spec"]["nodeSelector"] == cut.SELECTOR
            and dep["status"].get("readyReplicas") == dep["spec"]["replicas"] == 1,
            "Portable deployment unavailable",
        )
    idle()
    svc = kube("get", "service", cut.GATEWAY)
    patch(
        "service", cut.GATEWAY, svc, "/spec/selector", cut.FENCE, {"app": cut.GATEWAY}
    )


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["enroll", "freeze", "reopen"])
    parser.add_argument("--head")
    args = parser.parse_args()
    if args.action == "freeze":
        freeze(args.head)
    elif args.action == "enroll":
        enroll()
    else:
        reopen()
    print("Verified", args.action)
