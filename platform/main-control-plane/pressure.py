"""Stream read-only main laptop pressure samples. Run over SSH on Ubuntu."""

import argparse
import json
import os
import re
import subprocess
import time
from pathlib import Path

PRIVATE = Path.home() / ".local/share/main-control-plane/private"
NODE = "talos-cp-01"
PROXY = f"/api/v1/nodes/{NODE}/proxy/"


def run(*cmd):
    return subprocess.check_output(cmd, text=True, timeout=15)


def kube(*args):
    return run(
        PRIVATE / "kubectl",
        "--kubeconfig",
        PRIVATE / "kubeconfig",
        "--request-timeout=10s",
        "get",
        *args,
    )


def guest(file):
    return run(
        PRIVATE / "talosctl",
        "--talosconfig",
        PRIVATE / "talosconfig",
        "-e",
        "10.0.0.221",
        "-n",
        "10.0.0.221",
        "read",
        "/proc/" + file,
    )


def proc(read):
    mem = read("meminfo")
    stats = dict(line.split() for line in read("vmstat").splitlines())
    disks = {}
    for line in read("diskstats").splitlines():
        fields = line.split()
        if fields[2] in {"sda", "sdb", "sdc"}:
            disks[fields[2]] = {
                "read": int(fields[5]) * 512,
                "write": int(fields[9]) * 512,
                "busy_ms": int(fields[12]),
            }
    return dict(
        available=int(re.search(r"^MemAvailable:\s+(\d+) kB", mem, re.M)[1]) * 1024,
        swap_bytes=(int(stats["pswpin"]) + int(stats["pswpout"]))
        * os.sysconf("SC_PAGE_SIZE"),
        refaults=int(stats["workingset_refault_file"]),
        disks=disks,
        full_us=int(re.search(r"^full .*total=(\d+)", read("pressure/io"), re.M)[1]),
    )


def pod_reads(metrics):
    result = {}
    for line in metrics.splitlines():
        if not line.startswith("container_fs_reads_bytes_total{"):
            continue
        labels = dict(re.findall(r'(\w+)="([^"]*)"', line.split("}", 1)[0]))
        if labels["container"] or not labels["pod"] or labels["device"] != "/dev/sda":
            continue
        key = labels["namespace"] + "/" + labels["pod"]
        result[key] = int(float(line.split("}", 1)[1].split()[0]))
    if not result:
        raise ValueError("Missing cAdvisor pod disk counters")
    return result


def inventory():
    node = json.loads(kube("node", NODE, "-o", "json"))
    if node["spec"].get("unschedulable") or not any(
        c["type"] == "Ready" and c["status"] == "True"
        for c in node["status"]["conditions"]
    ):
        raise RuntimeError("Control plane unavailable")
    pods = {}
    for p in json.loads(
        kube("pods", "-A", "--field-selector=spec.nodeName=" + NODE, "-o", "json")
    )["items"]:
        if p["status"]["phase"] in {"Failed", "Succeeded"}:
            continue
        # Never retain pod commands, annotations, env or volumes.
        spec = p["spec"]
        small = {"overhead": spec.get("overhead", {})}
        for field in ("containers", "initContainers"):
            small[field] = [
                {
                    "resources": {
                        "requests": c.get("resources", {}).get("requests", {})
                    },
                    "restartPolicy": c.get("restartPolicy"),
                }
                for c in spec.get(field, [])
            ]
        pods[p["metadata"]["namespace"] + "/" + p["metadata"]["name"]] = {"spec": small}
    return {"allocatable": node["status"]["allocatable"], "pods": pods}


def sample():
    start = time.monotonic()
    try:
        ready = kube("--raw", "/readyz?verbose")
        ok = all("[+]" + check + " ok" in ready for check in ("etcd", "etcd-readiness"))
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        ok = False
    latency = round((time.monotonic() - start) * 1000)
    summary = json.loads(kube("--raw", PROXY + "stats/summary"))
    working = {
        p["podRef"]["namespace"] + "/" + p["podRef"]["name"]: p["memory"][
            "workingSetBytes"
        ]
        for p in summary["pods"]
        if "workingSetBytes" in p.get("memory", {})
    }
    return dict(
        time=time.time(),
        ready=ok,
        latency_ms=latency,
        working=working,
        reads=pod_reads(kube("--raw", PROXY + "metrics/cadvisor")),
        host=proc(lambda f: (Path("/proc") / f).read_text()),
        guest=proc(guest),
        **inventory(),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=600)
    args = parser.parse_args()
    if args.seconds < 60:
        parser.error("Need at least one minute")
    start = time.monotonic()
    for i in range(1 + (args.seconds + 14) // 15):
        time.sleep(max(0, start + i * 15 - time.monotonic()))
        print(json.dumps(sample()), flush=True)


if __name__ == "__main__":
    main()
