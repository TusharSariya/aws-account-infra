#!/usr/bin/env python3
"""Build one calendar app's zip and upload it to lambda-releases. It never deploys.

    lambda-build.py candidate|stable <app>

<app> is a key of CALENDARS in scripts/ci-relevant-changes.py. A zip is
named by its checksum. A calendar runs the one that release_zip_key in its tfvars
names. Prints the lines to set, as Markdown.
"""

import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUCKET = "lambda-releases-992382747916-us-east-1"
spec = importlib.util.spec_from_file_location("ci_changes", ROOT / "scripts/ci-relevant-changes.py")
changes = importlib.util.module_from_spec(spec)
spec.loader.exec_module(changes)
CALENDARS = changes.CALENDARS


def build(builder):
    """A builder reads {"root": ...} and prints the zip's path and sha256."""
    done = subprocess.run(
        [sys.executable, str(ROOT / builder)],
        input=json.dumps({"root": str(ROOT)}), stdout=subprocess.PIPE, text=True, check=True,
    )
    return json.loads(done.stdout)


def s3(operation, key, *arguments):
    return subprocess.run(
        ["aws", "s3api", operation, "--region", "us-east-1", "--bucket", BUCKET, "--key", key, *arguments],
        capture_output=True, text=True,
    )


def upload(key, package):
    """Never replaces an object. One that exists must already hold this zip."""
    for attempt in range(1, 6):
        done = s3("put-object", key, "--body", package["path"], "--if-none-match", "*")
        # Another run is writing this key. S3 says to try again.
        if "ConditionalRequestConflict" not in done.stderr:
            break
        time.sleep(attempt)
    if not done.returncode:
        return
    if "PreconditionFailed" not in done.stderr:
        raise SystemExit(f"::error::Cannot write s3://{BUCKET}/{key}: {done.stderr.strip()}")
    with tempfile.TemporaryDirectory() as directory:
        target = Path(directory) / "package.zip"
        read = s3("get-object", key, str(target))
        if read.returncode:
            raise SystemExit(f"::error::Cannot read s3://{BUCKET}/{key}: {read.stderr.strip()}")
        if hashlib.sha256(target.read_bytes()).hexdigest() != package["sha256"]:
            raise SystemExit(f"::error::s3://{BUCKET}/{key} does not have the checksum in its name")


def main():
    prefix, app = sys.argv[1:]
    if prefix not in ("candidate", "stable") or app not in CALENDARS:
        raise SystemExit(__doc__)
    builder, calendars = CALENDARS[app]
    package = build(builder)
    print(f"### {app}\n")
    print("Uploaded to `stable/`. To deploy, set the line in a pull request.\n" if prefix == "stable" else
          "Uploaded to `candidate/`. After the merge, `main` uploads the zip to `stable/`. "
          "To deploy it, set the line in another pull request.\n")
    for calendar in calendars:
        path = f"{calendar}/{package['sha256']}.zip"
        upload(f"{prefix}/{path}", package)
        print(f'`config/environments/aws/staging/{calendar}.tfvars`\n\n```hcl\nrelease_zip_key = "stable/{path}"\n```\n')


if __name__ == "__main__":
    main()
