#!/usr/bin/env python3
"""Report rendered startup sizing or sample retained-worker usage read-only."""

import argparse
from datetime import UTC, datetime
from decimal import Decimal
import json
from pathlib import Path
import subprocess
import time

from kueue_capacity import quantity, requests

WORKERS = ("talos-worker-01", "talos-worker-02")
NAMESPACE = "homelab-services"
APPS = ("open-webui", "litellm", "gemini-studio", "gemini-generation")
RESOURCES = ("cpu", "memory", "ephemeral-storage")
METRICS = (
    ("cpu", "cpu", "usageNanoCores", 10**9),
    ("memory", "memory", "workingSetBytes", 1),
    ("ephemeral-storage", "ephemeral-storage", "usedBytes", 1),
)


def timestamp():
    return datetime.now(UTC).isoformat()


def stringify(amounts):
    return {
        key: str(value) if isinstance(value, Decimal) else value
        for key, value in amounts.items()
    }


def roles(app, spec):
    if app == "open-webui" and any(c["name"] == "litellm" for c in spec["containers"]):
        return ("open-webui", "litellm")
    return (app,)


def selected_resources(container, field):
    return {
        resource: value
        for resource, value in container.get("resources", {}).get(field, {}).items()
        if resource in RESOURCES
    }


def pod_sizing(spec):
    if spec.get("resources"):
        raise ValueError(
            "Pod-level resources are outside the reviewed compute boundary"
        )
    scheduled = {"spec": {"overhead": spec.get("overhead", {})}}
    limited = {"spec": {"overhead": spec.get("overhead", {})}}
    containers = []
    for group in ("containers", "initContainers"):
        scheduled["spec"][group] = []
        limited["spec"][group] = []
        for container in spec.get(group, []):
            limits = selected_resources(container, "limits")
            declared = selected_resources(container, "requests")
            effective = limits | declared
            common = {"restartPolicy": container.get("restartPolicy")}
            scheduled["spec"][group].append(
                common | {"resources": {"requests": effective}}
            )
            limited["spec"][group].append(common | {"resources": {"requests": limits}})
            containers.append(
                {
                    "name": container["name"],
                    "kind": (
                        "container"
                        if group == "containers"
                        else "sidecar"
                        if common["restartPolicy"] == "Always"
                        else "init"
                    ),
                    "requests": declared,
                    "limits": limits,
                }
            )
    return {
        "requests": stringify(
            {r: requests(scheduled, r) for r in RESOURCES} | {"pods": 1}
        ),
        "limits": stringify(
            {
                r: requests(limited, r)
                if all(r in c["limits"] for c in containers)
                else None
                for r in RESOURCES
            }
        ),
        "containers": containers,
        "empty_dirs": [
            {
                "name": v["name"],
                "medium": v["emptyDir"].get("medium", "node"),
                "size_limit": v["emptyDir"].get("sizeLimit"),
            }
            for v in spec.get("volumes", [])
            if "emptyDir" in v
        ],
    }


def sum_sizing(pods, field):
    resources = (*RESOURCES, "pods") if field == "requests" else RESOURCES
    return stringify(
        {
            r: sum((quantity(p[field][r]) for p in pods), Decimal(0))
            if all(p[field][r] is not None for p in pods)
            else None
            for r in resources
        }
    )


def rendered_report(documents, source):
    producers = [
        doc
        for doc in documents
        if doc and doc.get("kind") == "Deployment" and doc["metadata"]["name"] in APPS
    ]
    grouped_chat = any(
        doc["metadata"]["name"] == "open-webui"
        and "litellm" in roles("open-webui", doc["spec"]["template"]["spec"])
        for doc in producers
    )
    pods = []
    covered = set()
    retired = []
    for doc in producers:
        name = doc["metadata"]["name"]
        template = doc["spec"]["template"]
        replicas = doc["spec"].get("replicas", 1)
        if (
            grouped_chat
            and name == "litellm"
            and replicas == 0
            and "kueue.x-k8s.io/queue-name"
            not in template.get("metadata", {}).get("labels", {})
        ):
            retired.append(name)
            continue
        spec = template["spec"]
        apps = roles(name, spec)
        if covered.intersection(apps):
            raise ValueError(
                "Rendered inputs contain overlapping interactive producers"
            )
        covered.update(apps)
        pods.append(
            pod_sizing(spec)
            | {
                "roles": apps,
                "rendered_replicas": replicas,
            }
        )
    if not pods:
        raise ValueError("No known interactive Deployment templates in rendered inputs")
    return {
        "source": source,
        "basis": "one startup Pod per rendered producer; staged replica counts shown separately",
        "requests": sum_sizing(pods, "requests"),
        "limits": sum_sizing(pods, "limits"),
        "missing_roles": sorted(set(APPS) - covered),
        "retired_templates": retired,
        "pod_templates": pods,
    }


def fresh(sample, now):
    time_value = sample.get("time")
    if not time_value:
        return False
    delta = now - datetime.fromisoformat(time_value.replace("Z", "+00:00"))
    return 0 <= delta.total_seconds() <= 30


def sampled_worker(worker, pods, summary, now):
    if summary["node"]["nodeName"] != worker:
        raise ValueError("Kubelet summary identity differs from selected worker")
    samples = {
        p["podRef"]["uid"]: p
        for p in summary.get("pods", [])
        if p["podRef"]["namespace"] == NAMESPACE
    }
    seen, measured = set(), []
    for pod in pods:
        metadata, spec = pod["metadata"], pod["spec"]
        app = metadata.get("labels", {}).get("app")
        if app not in APPS or spec.get("nodeName") != worker:
            continue
        if pod.get("status", {}).get("phase") in {"Succeeded", "Failed"}:
            continue
        apps = roles(app, spec)
        seen.update(apps)
        sample = samples.get(metadata["uid"], {})
        values = {}
        for resource, key, field, scale in METRICS:
            metric = sample.get(key, {})
            values[resource] = (
                Decimal(metric[field]) / scale
                if field in metric and fresh(metric, now)
                else None
            )
        measured.append(pod_sizing(spec) | {"roles": apps, "sample": values})
    missing = sorted(set(APPS) - seen)
    return {
        "missing_roles": missing,
        "declared_requests": sum_sizing(measured, "requests"),
        "declared_limits": sum_sizing(measured, "limits"),
        "pod_resources": [
            {**pod, "sample": stringify(pod["sample"])} for pod in measured
        ],
        "sampled_totals": {
            r: sum((p["sample"][r] for p in measured), Decimal(0))
            if measured and all(p["sample"][r] is not None for p in measured)
            else None
            for r in RESOURCES
        },
    }


def live_report(get, workers, samples, interval):
    report = {
        "source": "live-read-only-samples",
        "basis": "sampled usage only; startup and generation activity are not verified",
        "samples": samples,
        "workers": {},
    }
    for worker in workers:
        node = get("get", "node", worker, "-o", "json")
        if node["metadata"]["name"] != worker:
            raise ValueError("Node identity differs from selected worker")
        alloc = node["status"]["allocatable"]
        report["workers"][worker] = {
            "allocatable": stringify(
                {r: quantity(alloc[r]) for r in (*RESOURCES, "pods")}
            ),
            "peak_sampled_usage": {r: None for r in RESOURCES},
            "peak_all_roles_sampled_usage": {r: None for r in RESOURCES},
            "all_roles_with_fresh_metrics_samples": 0,
            "unavailable_samples": 0,
        }
    for index in range(samples):
        pods = get(
            "get",
            "pods",
            "-n",
            NAMESPACE,
            "-l",
            "app in (" + ",".join(APPS) + ")",
            "-o",
            "json",
        )["items"]
        for worker in workers:
            report_worker = report["workers"][worker]
            try:
                summary = get(
                    "get", "--raw", f"/api/v1/nodes/{worker}/proxy/stats/summary"
                )
            except RuntimeError:
                report_worker["unavailable_samples"] += 1
                continue
            observed = sampled_worker(worker, pods, summary, datetime.now(UTC))
            sample = observed.pop("sampled_totals")
            report_worker["latest"] = observed | {
                "measured_at": timestamp(),
                "sampled_totals": stringify(sample),
            }
            complete = not observed["missing_roles"] and all(
                v is not None for v in sample.values()
            )
            report_worker["all_roles_with_fresh_metrics_samples"] += int(complete)
            for key in ("peak_sampled_usage", "peak_all_roles_sampled_usage"):
                if not complete and key == "peak_all_roles_sampled_usage":
                    continue
                for r, value in sample.items():
                    current = report_worker[key][r]
                    if value is not None and (
                        current is None or value > quantity(current)
                    ):
                        report_worker[key][r] = str(value)
        if index + 1 < samples:
            time.sleep(interval)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--manifests", action="append", type=Path)
    mode.add_argument("--kubeconfig", type=Path)
    parser.add_argument(
        "--context", help="Explicit kubeconfig context for read-only samples"
    )
    parser.add_argument("--worker", action="append", choices=WORKERS)
    parser.add_argument("--samples", type=int, default=1)
    parser.add_argument("--interval", type=float, default=5)
    parser.add_argument(
        "--synthetic",
        action="store_true",
        help="Label offline inputs as synthetic fixtures",
    )
    args = parser.parse_args()
    if args.manifests:
        import yaml

        docs = (
            doc
            for path in args.manifests
            for doc in yaml.safe_load_all(path.read_text())
        )
        result = rendered_report(
            docs, "synthetic-render" if args.synthetic else "unverified-render"
        )
    else:
        if not args.context or args.synthetic or args.samples < 1 or args.interval < 0:
            parser.error(
                "Live sampling requires --context, positive --samples and a nonnegative --interval"
            )

        def get(*arguments):
            command = [
                "kubectl",
                "--kubeconfig",
                str(args.kubeconfig),
                "--context",
                args.context,
                "--request-timeout=10s",
                *arguments,
            ]
            run = subprocess.run(
                command, capture_output=True, text=True, timeout=20, check=False
            )
            if run.returncode:
                # Do not emit raw API errors or bodies, which may carry private values.
                raise RuntimeError("Kubernetes read-only resource request failed")
            return json.loads(run.stdout)

        result = live_report(
            get,
            tuple(dict.fromkeys(args.worker or WORKERS)),
            args.samples,
            args.interval,
        )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
