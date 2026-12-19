#!/usr/bin/env python3
"""Incremental, checksum-verified copy into the isolated Studio migration Pod."""

import argparse
import hashlib
import json
import subprocess
import tarfile
from pathlib import Path


def manifest(text):
    entries = {}
    for line in text.splitlines():
        digest, name = line.split("  ", 1)
        if (
            len(digest) != 64
            or not all(c in "0123456789abcdef" for c in digest)
            or not name.startswith(("generated-images/", "saved-chats/"))
            or ".." in Path(name).parts
            or name in entries
        ):
            raise ValueError("Unsafe or duplicate manifest entry")
        entries[name] = digest
    return entries


def transfer(stage, kubeconfig):
    ns = ["kubectl", "--kubeconfig", str(kubeconfig), "-n", "homelab-services"]
    pod = json.loads(
        subprocess.check_output(ns + ["get", "pod", "gemini-migration", "-ojson"])
    )
    if (
        pod["spec"]["nodeName"] != "talos-worker-01"
        or pod["spec"]["volumes"][0]["persistentVolumeClaim"]["claimName"]
        != "gemini-data"
        or pod["metadata"]["labels"]["app"] != "gemini-migration"
    ):
        raise ValueError("Unexpected migration target")
    pods = json.loads(subprocess.check_output(ns + ["get", "pods", "-ojson"]))
    if any(
        p["metadata"]["name"] != "gemini-migration"
        and any(
            v.get("persistentVolumeClaim", {}).get("claimName") == "gemini-data"
            for v in p["spec"].get("volumes", [])
        )
        for p in pods["items"]
    ):
        raise ValueError("Studio PVC is in use")
    target = ns + ["exec", "-i", "gemini-migration", "--"]
    checksums = (stage / "SHA256SUMS").read_bytes()
    expected = manifest(checksums.decode())
    if not expected or "generated-images/library-index.sqlite" not in expected:
        raise ValueError("Missing snapshot")
    inventory = """cd /data && mkdir -p generated-images saved-chats &&
    find generated-images saved-chats -type f -exec sha256sum '{}' +"""
    current = manifest(
        subprocess.check_output(target + ["sh", "-ec", inventory]).decode()
    )
    changes = sorted(k for k, digest in expected.items() if current.get(k) != digest)
    # A removed Mac file must not silently reappear on the PVC. Preserve it for review.
    extra = sorted(current.keys() - expected.keys())
    if extra:
        quarantine = """cd /data; dir=$(mktemp -d /data/retained.XXXXXXXX)
        while IFS= read -r name; do mkdir -p "$dir/$(dirname "$name")"; mv -- "$name" "$dir/$name"; done"""
        subprocess.run(
            target + ["sh", "-ec", quarantine],
            check=True,
            input="".join(k + "\n" for k in extra).encode(),
        )
    if changes:
        with subprocess.Popen(
            target + ["tar", "-xmf", "-", "-C", "/data"], stdin=subprocess.PIPE
        ) as child:
            with tarfile.open(fileobj=child.stdin, mode="w|") as archive:
                for name in changes:
                    path = stage / name
                    if (
                        not path.resolve().is_relative_to(stage)
                        or path.is_symlink()
                        or not path.is_file()
                    ):
                        raise ValueError("Unexpected source")
                    with path.open("rb") as stream:
                        if (
                            hashlib.file_digest(stream, "sha256").hexdigest()
                            != expected[name]
                        ):
                            raise ValueError("Stage changed after verification")
                    archive.add(path, arcname=name, recursive=False)
            child.stdin.close()
            if child.wait():
                raise RuntimeError("Incomplete transfer; rerun to resume")
    subprocess.run(
        target + ["sh", "-ec", "cd /data && sha256sum --strict --quiet -c -"],
        input=checksums,
        check=True,
    )
    print(
        f"Verified {len(expected)} files, transferred {len(changes)}, quarantined {len(extra)}"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", type=Path)
    parser.add_argument("--kubeconfig", type=Path, required=True)
    args = parser.parse_args()
    transfer(args.stage.resolve(), args.kubeconfig)
