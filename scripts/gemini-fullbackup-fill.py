#!/usr/bin/env python3
"""Fill the Studio release values of the FullBackup activation from a build receipt."""

import argparse
import hashlib
import json
import re
import subprocess
from pathlib import Path

import yaml

VALUES = "config/environments/kubernetes/homelab/gemini-values.yaml"
SUBMODULE = "apps/platform/gemini-studio"
IMAGE = "ghcr.io/tusharsariya/gemini-studio"
ROLES = ("web", "compression", "sync")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def config_revision(values):
    """The runbook definition: the parsed values without configRevision, canonical JSON."""
    values = {**values, "fullBackup": dict(values["fullBackup"])}
    values["fullBackup"].pop("configRevision", None)
    config = json.dumps(values, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(config).hexdigest()


def release(receipt):
    """Accept only the receipt that a published private build retains."""
    expected = {
        "version": 1,
        "sourceRepository": "TusharSariya/googleCloudAgentPlatformStudio",
        "sourceRef": "refs/heads/homelab/kubernetes",
        "workflow": ".github/workflows/homelab.yml",
        "image": IMAGE,
        "anonymousPullDenied": True,
    }
    for field, value in expected.items():
        require(receipt.get(field) == value, f"Unexpected receipt {field}")
    revision = receipt.get("sourceRevision", "")
    require(re.fullmatch(r"[0-9a-f]{40}", revision), "Invalid receipt sourceRevision")
    digests = {role: receipt["roles"][role]["manifestDigest"] for role in ROLES}
    require(
        all(re.fullmatch(r"sha256:[0-9a-f]{64}", d) for d in digests.values())
        and len(set(digests.values())) == len(ROLES),
        "Receipt needs three distinct image digests",
    )
    return revision, {role: f"{IMAGE}@{digest}" for role, digest in digests.items()}


def replace(text, pattern, value):
    text, count = re.subn(pattern, lambda m: m[1] + value, text, flags=re.MULTILINE)
    require(count == 1, f"Expected one line matching {pattern}")
    return text


def fill(root, receipt, infrastructure_revision):
    revision, images = release(receipt)
    require(
        re.fullmatch(r"[0-9a-f]{40}", infrastructure_revision),
        "Supply the full infrastructure commit",
    )
    subprocess.run(
        ["git", "-C", str(root), "cat-file", "-e", infrastructure_revision + "^{commit}"],
        check=True,
    )
    path = root / VALUES
    text = replace(path.read_text(), r"^(sourceRevision: ).*$", revision)
    for role, image in images.items():
        text = replace(text, rf"^(  {role}: )ghcr\.io/.*$", image)
    text = replace(text, r"^(  sourceRevision: ).*$", revision)
    text = replace(text, r"^(  infrastructureRevision: ).*$", infrastructure_revision)
    digest = config_revision(yaml.safe_load(text))
    text = replace(text, r"^(  configRevision: ).*$", digest)
    values = yaml.safe_load(text)
    require(
        values["images"] == images
        and values["sourceRevision"] == values["fullBackup"]["sourceRevision"] == revision
        and config_revision(values) == values["fullBackup"]["configRevision"] == digest,
        "Filled values differ from the receipt",
    )
    path.write_text(text)
    # The public repository records only the private commit; no clone is needed.
    subprocess.run(
        ["git", "-C", str(root), "update-index", "--cacheinfo", f"160000,{revision},{SUBMODULE}"],
        check=True,
    )
    return digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("receipt", type=Path, help="private studio-release.json")
    parser.add_argument("--infrastructure-revision", required=True)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    try:
        digest = fill(root, json.loads(args.receipt.read_text()), args.infrastructure_revision)
    except (OSError, KeyError, TypeError, ValueError, subprocess.CalledProcessError) as error:
        raise SystemExit(f"Activation values not filled: {error}") from None
    print(f"configRevision {digest}")
    print("Regenerate monitoring manifests, run the tests, then commit the values and gitlink.")


if __name__ == "__main__":
    main()
