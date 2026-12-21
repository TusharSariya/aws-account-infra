"""Summarize pressure.py NDJSON without making placement or resize decisions."""

import json
import math
import sys

from argocd_capacity import quantity, requests

MIB = 1024**2


def delta(samples, key):
    values = list(map(key, samples))
    if any(b < a for a, b in zip(values, values[1:])):
        raise ValueError("Counter reset. Repeat the measurement.")
    return values[-1] - values[0]


def report(samples):
    if len(samples) < 5 or any(
        not 0 < b["time"] - a["time"] <= 45 for a, b in zip(samples, samples[1:])
    ):
        raise ValueError("Missing samples or excessive sampling gap")
    seconds = samples[-1]["time"] - samples[0]["time"]
    out = {
        "seconds": round(seconds),
        "samples": len(samples),
        "failed_ready": sum(not s["ready"] for s in samples),
        "max_ready_ms": max(s["latency_ms"] for s in samples),
    }
    for machine in ("host", "guest"):
        series = [s[machine] for s in samples]
        out[machine] = dict(
            minimum_mib=min(s["available"] for s in series) // MIB,
            swap_kib=delta(series, lambda s: s["swap_bytes"]) // 1024,
            full_io_percent=round(
                delta(series, lambda s: s["full_us"]) / seconds / 10000, 2
            ),
            refaults_per_second=round(delta(series, lambda s: s["refaults"]) / seconds),
            disks={
                d: {
                    k + "_mib": round(
                        delta(series, lambda s: s["disks"][d][k]) / MIB, 2
                    )
                    for k in ("read", "write")
                }
                for d in series[0]["disks"]
            },
        )
    for key, reserve in (("memory", 256), ("cpu", 200)):
        out["min_spare_" + ("mib" if key == "memory" else "millicores")] = (
            math.floor(
                min(
                    quantity(s["allocatable"][key], key == "cpu")
                    - sum(requests(p, key) for p in s["pods"].values())
                    for s in samples
                )
            )
            - reserve
        )
    pods = {}
    for name in set.union(*(set(s["pods"]) for s in samples)):
        reads = sum(
            max(0, b["reads"][name] - a["reads"][name])
            for a, b in zip(samples, samples[1:])
            if name in a["reads"] and name in b["reads"]
        )
        pods[name] = dict(
            peak_mib=max(
                (
                    math.ceil(s["working"][name] / MIB)
                    for s in samples
                    if name in s["working"]
                ),
                default=None,
            ),
            requested_mib=max(
                math.ceil(requests(s["pods"][name], "memory"))
                for s in samples
                if name in s["pods"]
            ),
            read_mib=round(reads / MIB, 2),
        )
    out["workloads"] = dict(sorted(pods.items(), key=lambda pair: -pair[1]["read_mib"]))
    return out


if __name__ == "__main__":
    print(json.dumps(report([json.loads(line) for line in sys.stdin]), indent=2))
