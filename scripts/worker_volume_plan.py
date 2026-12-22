"""Build a private, offline plan for #471. No cluster access or mutations."""

import argparse
import copy
import json
from pathlib import Path, PurePosixPath

SOURCE = "talos-worker-01"
TARGET = "talos-worker-02"
ROOT = "/var/mnt/local-path-provisioner"
HOST = "kubernetes.io/hostname"


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def affinity(node):
    return {
        "required": {
            "nodeSelectorTerms": [
                {
                    "matchExpressions": [
                        {"key": HOST, "operator": "In", "values": [node]}
                    ]
                }
            ]
        }
    }


def metadata(old, name):
    require(not old.get("deletionTimestamp"), "resource terminating")
    annotations = {
        k: v
        for k, v in old.get("annotations", {}).items()
        if k.startswith(
            ("helm.sh/", "meta.helm.sh/", "homelab/", "cnpg.io/", "argocd.argoproj.io/")
        )
    }
    return {
        "name": name,
        "annotations": annotations,
        **{k: old[k] for k in ("namespace", "labels", "ownerReferences") if k in old},
    }


def build(items, directories):
    """Require exact source path coverage, including Released rollback volumes."""
    pvs = {x["metadata"]["name"]: x for x in items if x["kind"] == "PersistentVolume"}
    claims = {
        (x["metadata"]["namespace"], x["metadata"]["name"]): x
        for x in items
        if x["kind"] == "PersistentVolumeClaim"
    }
    entries = []
    seen = set()
    for name, pv in sorted(pvs.items()):
        spec = pv["spec"]
        volumes = [spec[k] for k in ("local", "hostPath") if k in spec]
        eligible = spec.get("nodeAffinity") == affinity(SOURCE)
        if not eligible and not any(v["path"].startswith(ROOT + "/") for v in volumes):
            continue
        require(eligible and len(volumes) == 1, "ambiguous volume placement")
        require(
            spec["persistentVolumeReclaimPolicy"] == "Retain", "unsafe reclaim policy"
        )
        require(
            spec["volumeMode"] == "Filesystem"
            and spec["accessModes"] == ["ReadWriteOnce"],
            "unexpected access or volume mode",
        )
        path = PurePosixPath(volumes[0]["path"])
        require(
            str(path.parent) == ROOT
            and str(path) == volumes[0]["path"]
            and path.name not in {"..", "."}
            and path.name not in seen,
            "unsafe or duplicate local path",
        )
        seen.add(path.name)
        ref = spec["claimRef"]
        key = ref["namespace"], ref["name"]
        entry = {
            "source": name,
            "sourceUID": pv["metadata"]["uid"],
            "path": str(path),
            "claimUID": ref["uid"],
        }
        entries.append(entry)
        require(not pv["metadata"].get("deletionTimestamp"), "PV terminating")
        if pv["status"]["phase"] == "Released":
            require(key not in claims, "released claim name reused")
            entry["action"] = "retain-only"
            continue
        require(pv["status"]["phase"] == "Bound" and key in claims, "missing binding")
        claim = claims[key]
        require(
            claim["status"]["phase"] == "Bound"
            and claim["metadata"]["uid"] == ref["uid"]
            and claim["spec"]["volumeName"] == name,
            "stale claim binding",
        )
        require(
            spec.get("storageClassName", "") == claim["spec"]["storageClassName"],
            "storage class mismatch",
        )
        target = "w02-" + name
        require(
            target not in pvs and len(target) <= 63, "target name collision or too long"
        )
        # Explicit local paths fail on a missing directory. Never create empty data.
        target_spec = copy.deepcopy(spec)
        target_spec.pop("hostPath", None)
        target_spec.update(
            local={"path": str(path)},
            nodeAffinity=affinity(TARGET),
            claimRef={"namespace": key[0], "name": key[1]},
        )
        target_claim = dict(claim["spec"], volumeName=target)
        entry.update(
            action="prebind",
            pv={
                "apiVersion": "v1",
                "kind": "PersistentVolume",
                "metadata": metadata(pv["metadata"], target),
                "spec": target_spec,
            },
            pvc={
                "apiVersion": "v1",
                "kind": "PersistentVolumeClaim",
                "metadata": metadata(claim["metadata"], key[1]),
                "spec": target_claim,
            },
        )
    require(
        seen and seen == set(directories) and len(seen) == len(directories),
        "missing, duplicate or untracked data directories",
    )
    return entries


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "inventory", type=Path, help="private kubectl get pv,pvc -A -o json"
    )
    parser.add_argument(
        "directories", type=Path, help="one basename per line under the data mount"
    )
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    entries = build(
        json.loads(args.inventory.read_text())["items"],
        args.directories.read_text().splitlines(),
    )
    with args.output.open("x") as out:
        args.output.chmod(0o600)
        json.dump(entries, out, indent=2)
    print(
        len(entries),
        "verified paths,",
        sum(e["action"] == "prebind" for e in entries),
        "binding pairs",
    )


if __name__ == "__main__":
    main()
