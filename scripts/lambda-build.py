#!/usr/bin/env python3
"""Build calendar zips and upload them to lambda-releases. It never deploys.

    lambda-build.py candidate|stable <applications>

<applications> is the JSON list that scripts/ci-relevant-changes.py selects. A zip is
named by its checksum. A calendar runs the one that release_zip_key in its tfvars
names. Prints the lines to set, as Markdown.
"""

import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUCKET = "lambda-releases-992382747916-us-east-1"
# application: (builder, calendars that run it). A calendar is a folder in the
# bucket, and has a deploy unit and a tfvars file of the same name.
CALENDARS = {
    "iracing-calendar": ("scripts/iracing-package.py", ["iracing-calendar"]),
    "squash-calendar": ("scripts/squash-package.py", ["squash-calendar"]),
    "swim-calendar": ("scripts/swim-package.py", ["swim-calendar", "paul-reynolds-swim-calendar"]),
    "zwift-calendar": ("scripts/zwift-package.py", ["zwift-calendar"]),
}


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
    # With the SHA-256 checksum stored, a plan can check the object without reading it.
    done = s3("put-object", key, "--body", package["path"], "--checksum-algorithm", "SHA256", "--if-none-match", "*")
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
    prefix, applications = sys.argv[1:]
    if prefix not in ("candidate", "stable"):
        raise SystemExit(__doc__)
    print("### Calendar releases\n")
    print("Uploaded to `stable/`. To deploy, set the line in a pull request.\n" if prefix == "stable" else
          "Uploaded to `candidate/`. After the merge, `main` uploads the zip to `stable/`. "
          "To deploy it, set the line in another pull request.\n")
    for application, (builder, calendars) in CALENDARS.items():
        if application not in json.loads(applications):
            continue
        package = build(builder)
        for calendar in calendars:
            path = f"{calendar}/{package['sha256']}.zip"
            upload(f"{prefix}/{path}", package)
            print(f'`config/environments/aws/staging/{calendar}.tfvars`\n\n```hcl\nrelease_zip_key = "stable/{path}"\n```\n')


if __name__ == "__main__":
    main()
