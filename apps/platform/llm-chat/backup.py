"""Operator-side encrypted snapshot and restore verification. Never print application data."""

import argparse
import gzip
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

from snapshot import require, verify

REMOTE = """set -eu
p="$HOME/.local/share/main-control-plane/private"
export KUBECONFIG="$p/kubeconfig"
k="$p/kubectl"
test "$("$k" config view --minify -o jsonpath='{.clusters[0].cluster.server}')" = https://10.0.0.231:6443
test "$("$k" -n homelab-services get pvc open-webui-data -o jsonpath='{.spec.volumeName}')" = pvc-b00b4463-0fff-4b34-bfa8-ee3302e6837c
test "$("$k" -n homelab-services get deployment open-webui -o jsonpath='{.spec.replicas}')" = 1
exec "$k" -n homelab-services exec -i deployment/open-webui -- python3 - --encrypted-backup
"""


def run(argv, data=None):
    result = subprocess.run(
        argv, input=data, capture_output=True, timeout=120, check=False
    )
    require(result.returncode == 0, "Backup command failed: " + argv[0])
    return result.stdout


def restore(path, key):
    payload = json.loads(run(["age", "--decrypt", "-i", str(key), str(path)]))
    counts = verify(payload)
    print(
        "Verified counts",
        {
            k: counts[k]
            for k in (
                "user",
                "chat",
                "file",
                "chat_file",
                "config",
                "chat_message",
                "auth_session",
            )
        },
    )
    return payload


def backup(folder, key):
    require(
        folder.is_dir() and not (folder.stat().st_mode & 0o077),
        "Use a private backup directory",
    )
    recipient = run(["age-keygen", "-y", str(key)]).strip().decode()
    raw = run(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "tushar@10.0.0.181",
            REMOTE,
        ],
        Path(__file__).with_name("snapshot.py").read_bytes(),
    )
    raw = gzip.decompress(raw)
    payload = json.loads(raw)
    verify(payload)
    encrypted = run(["age", "--encrypt", "-r", recipient], raw)
    with tempfile.NamedTemporaryFile(dir=folder) as temp:
        temp.write(encrypted)
        temp.flush()
        os.fsync(temp.fileno())
        require(restore(temp.name, key) == payload, "Restore mismatch")
        out = folder / time.strftime("llm-chat-%Y%m%dT%H%M%SZ.json.age", time.gmtime())
        os.link(temp.name, out)
    print("Verified encrypted backup", out.name)
    return out


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=["capture", "verify"])
    parser.add_argument("--identity", type=Path, required=True)
    parser.add_argument("path", type=Path)
    args = parser.parse_args()
    require(
        not args.identity.is_symlink() and not args.identity.stat().st_mode & 0o077,
        "Require private age identity",
    )
    if args.operation == "capture":
        backup(args.path, args.identity)
    else:
        restore(args.path, args.identity)
