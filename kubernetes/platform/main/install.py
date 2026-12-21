#!/usr/bin/env python3
"""Stage monitoring, then gated Argo CD. Does not onboard Git repositories."""

import argparse
import json
import runpy
import secrets
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

LOCAL_KUBECTL = Path.home() / ".local/share/main-control-plane/private/kubectl"
KUBECTL = str(LOCAL_KUBECTL) if LOCAL_KUBECTL.exists() else "kubectl"

ROOT = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("component", choices=["monitoring", "argocd"])
    parser.add_argument("--kubeconfig", required=True)
    parser.add_argument("--acceptance", required=True, type=Path)
    parser.add_argument(
        "--capacity",
        type=Path,
        help="Fresh 600s capacity.py evidence during concurrent load",
    )
    args = parser.parse_args()
    gate = json.loads(args.acceptance.read_text())
    expected = "control-plane" if args.component == "monitoring" else "monitoring"
    if gate.get("component") != expected or gate.get("passed") is not True:
        raise SystemExit(f"{expected} acceptance required")
    age = (
        datetime.now(UTC) - datetime.fromisoformat(gate["completed"])
    ).total_seconds()
    if not 0 <= age < 86400:
        raise SystemExit("Acceptance must be from the past 24 hours")
    k = [
        KUBECTL,
        "--kubeconfig",
        args.kubeconfig,
        "--server=https://10.0.0.231:6443",
        "--request-timeout=30s",
    ]
    subprocess.run(["python3", str(ROOT / "validate.py")], check=True)
    if args.component == "argocd":
        from argocd_capacity import headroom

        headroom(k)
        if not args.capacity:
            raise SystemExit("Argo CD requires representative capacity evidence")
        samples = json.loads(args.capacity.read_text())["samples"]
        passes = runpy.run_path(
            str(ROOT.parents[2] / "platform/main-control-plane/capacity.py")
        )["passes"]
        if (
            not passes(samples)
            or samples[-1]["time"] - samples[0]["time"] < 600
            or not 0 <= time.time() - samples[-1]["time"] < 86400
            or not all(
                gate.get(key) is True
                for key in (
                    "concurrent_ci",
                    "scheduling",
                    "helm_rendering",
                    "services_healthy",
                )
            )
        ):
            raise SystemExit("Capacity or concurrent workload checks failed")
        if subprocess.check_output(
            k
            + [
                "-n",
                "argocd",
                "get",
                "role",
                "retained-host-platform",
                "--ignore-not-found",
                "-o",
                "name",
            ]
        ).strip():
            raise SystemExit(
                "Upgrade the coordinator and retire its Argo CD scale role first"
            )
    if args.component == "monitoring":
        # Existing worker data must be copied offline before changing writers.
        existing = json.loads(
            subprocess.check_output(
                k + ["get", "deployments", "-n", "monitoring", "-o", "json"]
            )
        )
        for obj in existing["items"]:
            name = obj["metadata"]["name"]
            if name in {"prometheus", "grafana", "alertmanager"}:
                volumes = obj["spec"]["template"]["spec"]["volumes"]
                if not any(
                    v["name"] == "data"
                    and v.get("persistentVolumeClaim", {}).get("claimName")
                    == "laptop-" + name
                    for v in volumes
                ):
                    raise SystemExit(
                        "Worker storage in use. Follow monitoring-placement.md first"
                    )
        # Preserve every existing class, claim and binding.
        subprocess.run(
            k + ["apply", "-f", str(ROOT / "placement/storage-class.yaml")], check=True
        )
        subprocess.run(
            k + ["create", "namespace", "monitoring", "--dry-run=client", "-o", "json"],
            check=True,
            capture_output=True,
        )
        ns = {
            "apiVersion": "v1",
            "kind": "Namespace",
            "metadata": {
                "name": "monitoring",
                "labels": {"pod-security.kubernetes.io/enforce": "restricted"},
            },
        }
        subprocess.run(
            k + ["apply", "-f", "-"], input=json.dumps(ns), text=True, check=True
        )
        existing = subprocess.run(
            k
            + [
                "-n",
                "monitoring",
                "get",
                "secret",
                "grafana-admin",
                "--ignore-not-found",
                "-o",
                "name",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        if not existing.stdout.strip():
            secret = {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {"name": "grafana-admin", "namespace": "monitoring"},
                "stringData": {"password": secrets.token_urlsafe(32)},
            }
            subprocess.run(
                k + ["create", "-f", "-"],
                input=json.dumps(secret),
                text=True,
                check=True,
                capture_output=True,
            )
    else:
        subprocess.run(
            k
            + [
                "apply",
                "--server-side",
                "--field-manager=main-platform",
                "-k",
                str(ROOT / "argocd/crds"),
            ],
            check=True,
        )
        for name in ["applications", "applicationsets", "appprojects"]:
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                crd = json.loads(
                    subprocess.check_output(
                        k + ["get", f"crd/{name}.argoproj.io", "-o", "json"]
                    )
                )
                if any(
                    c["type"] == "Established" and c["status"] == "True"
                    for c in crd.get("status", {}).get("conditions", [])
                ):
                    break
                time.sleep(2)
            else:
                raise SystemExit(f"CRD {name} did not become Established")
    if args.component == "argocd":
        subprocess.run(
            k + ["apply", "-f", str(ROOT / "argocd/namespace.yaml")], check=True
        )
        existing = subprocess.check_output(
            k
            + [
                "-n",
                "argocd",
                "get",
                "secret",
                "argocd-redis",
                "--ignore-not-found",
                "-o",
                "name",
            ],
            text=True,
        )
        if not existing.strip():
            secret = {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {"name": "argocd-redis", "namespace": "argocd"},
                "stringData": {"auth": secrets.token_urlsafe(32)},
            }
            subprocess.run(
                k + ["create", "-f", "-"],
                input=json.dumps(secret),
                text=True,
                capture_output=True,
                check=True,
            )
    if args.component == "argocd":
        subprocess.run(
            k + ["apply", "-f", str(ROOT / "argocd/destination.yaml")], check=True
        )
    subprocess.run(k + ["apply", "-k", str(ROOT / args.component)], check=True)
    subprocess.run(
        k
        + [
            "-n",
            args.component if args.component == "monitoring" else "argocd",
            "rollout",
            "status",
            "deployment",
            "--timeout=300s",
        ],
        check=True,
    )
    if args.component == "argocd":
        subprocess.run(
            k
            + [
                "-n",
                "argocd",
                "rollout",
                "status",
                "statefulset/argocd-application-controller",
                "--timeout=300s",
            ],
            check=True,
        )
    print("Installed; live acceptance is still required")


if __name__ == "__main__":
    main()
