#!/usr/bin/env python3
"""Build the Lambda packages of deploy units before OpenTofu plans.

A unit with "package" in deploy-units.json names its builder. A zip is named by its
checksum: the plan run writes candidate/<name>/<sha>.zip, and the apply run copies
it to stable/<name>/<sha>.zip before it applies.

  local <unit id>      build and give the unit the checksum (laptops)
  candidate <units>    build, upload candidates and print the checksums (plan run)
  use <unit id>        give the unit its checksum from $PACKAGES (plan run)
  stable <units>       build, check the candidate and copy it to stable (apply run)

<units> is the JSON list that scripts/ci-relevant-changes.py selects.
"""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUCKET = "lambda-releases-992382747916-us-east-1"


def packaged(unit_ids):
    units = json.loads((ROOT / "deploy-units.json").read_text())["units"]
    return [unit for unit in units if unit["id"] in unit_ids and "package" in unit]


def name(unit):
    """The service name, which is also the folder in the bucket."""
    return unit["id"].removeprefix(f"aws-{unit['environment']}-")


def build(unit):
    done = subprocess.run(
        [sys.executable, str(ROOT / unit["package"])],
        input=json.dumps({"root": str(ROOT)}), stdout=subprocess.PIPE, text=True, check=True,
    )
    return json.loads(done.stdout)


def give(unit, package):
    """OpenTofu reads *.auto.tfvars.json by itself."""
    value = {key: package[key] for key in ("sha256", "base64sha256")}
    (ROOT / unit["path"] / "package.auto.tfvars.json").write_text(json.dumps({"package": value}) + "\n")


def s3(operation, key, *arguments):
    return subprocess.run(
        ["aws", "s3api", operation, "--region", "us-east-1", "--bucket", BUCKET, "--key", key, *arguments],
        capture_output=True, text=True,
    )


def fetch_checked(key, sha256, target):
    done = s3("get-object", key, str(target))
    if done.returncode:
        raise SystemExit(f"::error::Cannot read s3://{BUCKET}/{key}: {done.stderr.strip()}")
    if hashlib.sha256(Path(target).read_bytes()).hexdigest() != sha256:
        raise SystemExit(f"::error::s3://{BUCKET}/{key} does not have the checksum in its name")


def candidate(unit, package):
    key = f"candidate/{name(unit)}/{package['sha256']}.zip"
    # Never replaces a candidate: another pull request may have reviewed it.
    done = s3("put-object", key, "--body", package["path"], "--if-none-match", "*")
    if done.returncode:
        if "PreconditionFailed" not in done.stderr:
            raise SystemExit(f"::error::Cannot write s3://{BUCKET}/{key}: {done.stderr.strip()}")
        with tempfile.TemporaryDirectory() as directory:
            fetch_checked(key, package["sha256"], Path(directory) / "package.zip")
    print(f"Candidate: {key}", file=sys.stderr)


def stable(unit, package):
    """Upload exactly the candidate that the plan run stored, or stop."""
    path = f"{name(unit)}/{package['sha256']}.zip"
    with tempfile.TemporaryDirectory() as directory:
        target = Path(directory) / "package.zip"
        fetch_checked(f"candidate/{path}", package["sha256"], target)
        done = s3("put-object", f"stable/{path}", "--body", str(target))
        if done.returncode:
            raise SystemExit(f"::error::Cannot write s3://{BUCKET}/stable/{path}: {done.stderr.strip()}")
    print(f"Stable: stable/{path}", file=sys.stderr)


def main():
    command, argument = sys.argv[1:]
    if command in ("local", "use"):
        for unit in packaged([argument]):
            if command == "local":
                package = build(unit)
                print(f"{unit['id']}: {package['path']}", file=sys.stderr)
            else:
                package = json.loads(os.environ.get("PACKAGES") or "{}").get(unit["id"])
                if package is None:
                    raise SystemExit(f"::error::The build job made no package for {unit['id']}")
            give(unit, package)
        return
    if command not in ("candidate", "stable"):
        raise SystemExit(__doc__)
    built = {}
    for unit in packaged([item["id"] for item in json.loads(argument)]):
        package = build(unit)
        if command == "candidate":
            candidate(unit, package)
            built[unit["id"]] = {key: package[key] for key in ("sha256", "base64sha256")}
        else:
            stable(unit, package)
            give(unit, package)
    if command == "candidate":
        print("packages=" + json.dumps(built, separators=(",", ":")))


if __name__ == "__main__":
    main()
