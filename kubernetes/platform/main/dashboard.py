#!/usr/bin/env python3
"""Produce a private policy fragment, or verify effective access before enabling ingress."""

import argparse
import json
import os
import subprocess
import urllib.request
from pathlib import Path

TAG = "tag:argocd"
ENDPOINT = "https://api.tailscale.com/api/v2/tailnet/-/acl"
ROOT = Path(__file__).parent


def fragment(login, denied=None):
    if (
        not login
        or "@" not in login
        or (denied is not None and ("@" not in denied or denied == login))
    ):
        raise ValueError("Invalid owner or negative test identity")
    return {
        "tagOwners": {TAG: ["tag:k8s-operator"]},
        "grants": [{"src": [login], "dst": [TAG], "ip": ["tcp:443"]}],
        "tests": [
            {"src": login, "accept": [TAG + ":443"], "deny": [TAG + ":80"]},
            *([{"src": denied, "deny": [TAG + ":443"]}] if denied else []),
            *[
                {"src": src, "deny": [TAG + ":443"]}
                for src in ("tag:k8s-operator", "tag:k8s", "tag:github-ci")
            ],
        ],
    }


def verify(policy, expected):
    if policy["tagOwners"].get(TAG) != expected["tagOwners"][TAG]:
        raise ValueError("Unexpected tag ownership")
    if expected["grants"][0] not in policy.get("grants", []):
        raise ValueError("Expected an exact HTTPS grant")
    for rule in policy.get("grants", []) + policy.get("acls", []):
        if rule == expected["grants"][0]:
            continue
        # A tagged device has no user owner. The existing four /32 subnet
        # grants point only to the management LAN, never a tailnet proxy.
        if not rule.get("dst"):
            raise ValueError("Missing grant destination")
        for dst in rule.get("dst", []):
            if dst.startswith("tag:") and dst.split(":")[1] not in {"argocd", "*"}:
                continue
            if dst in {
                "autogroup:internet",
                "autogroup:self",
                "autogroup:member",
                "10.0.0.221/32",
                "10.0.0.222/32",
                "10.0.0.224/32",
                "10.0.0.231/32",
            }:
                continue
            raise ValueError("Review overlapping or ambiguous ACL/grant destinations")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--denied-login", help="Optional additional tailnet user to test"
    )
    parser.add_argument("--enable", action="store_true")
    args = parser.parse_args()
    status = json.loads(subprocess.check_output(["tailscale", "status", "--json"]))
    if status["MagicDNSSuffix"] != "tail2f646b.ts.net":
        raise ValueError("Wrong tailnet")
    if status["Self"].get("Tags") or not status["Self"].get("Online"):
        raise ValueError("Use an online device signed in as the owner")
    owner = status["User"][str(status["Self"]["UserID"])]["LoginName"]
    expected = fragment(owner, args.denied_login)
    if not args.enable:
        print(json.dumps(expected, indent=2))
        return
    headers = {
        "Authorization": "Bearer " + os.environ.pop("TS_POLICY_READ_TOKEN"),
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    with urllib.request.urlopen(
        urllib.request.Request(ENDPOINT, headers=headers), timeout=20
    ) as response:
        policy = json.load(response)
    verify(policy, expected)
    for test in expected["tests"]:
        if test not in policy.setdefault("tests", []):
            policy["tests"].append(test)
    request = urllib.request.Request(
        ENDPOINT + "/validate", data=json.dumps(policy).encode(), headers=headers
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        result = response.read()
        if response.status != 200 or (result and json.loads(result)):
            raise ValueError("Tailnet policy validation failed")
    kubectl = ["kubectl", "--server=https://10.0.0.231:6443", "-n", "argocd"]
    server = json.loads(
        subprocess.check_output(
            kubectl + ["get", "deployment", "argocd-server", "-o", "json"]
        )
    )
    if (
        server["spec"]["template"]["spec"]["nodeSelector"].get("kubernetes.io/hostname")
        != "talos-cp-01"
    ):
        raise ValueError("Move Argo CD before enabling the dashboard")
    keys = subprocess.check_output(
        kubectl
        + [
            "get",
            "secret",
            "argocd-secret",
            "-o",
            'go-template={{if index .data "accounts.dashboard.password"}}configured{{end}}',
        ]
    )
    if keys != b"configured":
        raise ValueError("Set the dashboard account password privately first")
    subprocess.run(
        kubectl + ["apply", "-f", str(ROOT / "argocd/dashboard.yaml")], check=True
    )


if __name__ == "__main__":
    main()
