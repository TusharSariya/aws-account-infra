#!/usr/bin/env python3
"""Build one package's zip and upload it to lambda-releases. It never deploys.

    lambda-build.py candidate|stable <app>

<app> is a key of PACKAGES in scripts/ci-relevant-changes.py. A zip is named by its
checksum, and a function runs the one that its tfvars file names. The same sources
give the same bytes. Prints the lines to set, as Markdown.
"""

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUCKET = "lambda-releases-992382747916-us-east-1"
spec = importlib.util.spec_from_file_location("ci_changes", ROOT / "scripts/ci-relevant-changes.py")
changes = importlib.util.module_from_spec(spec)
spec.loader.exec_module(changes)
PACKAGES = changes.PACKAGES


def export_requirements(app, requirements, python="3.14"):
    # setup-uv selects a version but does not install it on a fresh runner.
    subprocess.run(["uv", "python", "install", python], check=True, stdout=sys.stderr)
    # Validate project metadata against its canonical index without fetching.
    # CI's dependency cache changes UV_INDEX_URL, not the committed lock identity.
    environment = dict(os.environ, UV_INDEX_URL="https://pypi.org/simple")
    subprocess.run(["uv", "lock", "--check", "--offline", "--directory", str(app)],
                   env=environment, check=True, stdout=sys.stderr)
    subprocess.run(["uv", "export", "--directory", str(app), "--frozen", "--no-dev",
                    "--no-emit-project", "--output-file", str(requirements)],
                   check=True, stdout=sys.stderr)


def build(app):
    """Zips the locked dependencies and the app's code. Returns its path and sha256."""
    python = PACKAGES[app][0]
    directory = ROOT / f"apps/lambda/python/{python}/{app}"
    with tempfile.TemporaryDirectory() as temporary:
        stage = Path(temporary)
        requirements = stage / "requirements.txt"
        export_requirements(directory, requirements, python)
        vendor = stage / "vendor"
        subprocess.run(["uv", "pip", "install", "--python-version", python, "--python-platform",
                        "aarch64-manylinux_2_28", "--only-binary", ":all:", "--require-hashes",
                        "--target", str(vendor), "-r", str(requirements)], check=True, stdout=sys.stderr)
        # A package keeps its folder in the zip. Without one, the modules go at the root.
        module = directory / app.replace("-", "_")
        code = module.rglob("*") if module.is_dir() else directory.glob("*.py")
        archive = stage / "app.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as package:
            for base, paths in ((vendor, vendor.rglob("*")), (directory, code)):
                for path in sorted(paths):
                    if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".pyc":
                        continue
                    relative = path.relative_to(base).as_posix()
                    if relative.endswith(("/RECORD", "/direct_url.json")) or relative.startswith("bin/"):
                        continue
                    info = zipfile.ZipInfo(relative, date_time=(2020, 1, 1, 0, 0, 0))
                    info.compress_type = zipfile.ZIP_DEFLATED
                    info.external_attr = 0o644 << 16
                    package.writestr(info, path.read_bytes())
        data = archive.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    target = ROOT / "build/lambda" / app / f"{digest}.zip"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return {"path": str(target), "sha256": digest}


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
    if prefix not in ("candidate", "stable") or app not in PACKAGES:
        raise SystemExit(__doc__)
    _, variable, releases = PACKAGES[app]
    package = build(app)
    print(f"### {app}\n")
    print("Uploaded to `stable/`. To deploy, set the line in a pull request.\n" if prefix == "stable" else
          "Uploaded to `candidate/`. After the merge, `main` uploads the zip to `stable/`. "
          "To deploy it, set the line in another pull request.\n")
    for release, var_file in releases.items():
        path = f"{release}/{package['sha256']}.zip"
        upload(f"{prefix}/{path}", package)
        print(f'`config/environments/aws/staging/{var_file}.tfvars`\n\n```hcl\n{variable} = "stable/{path}"\n```\n')


if __name__ == "__main__":
    main()
