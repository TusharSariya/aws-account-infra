"""Lambda packages are built before planning, and only the reviewed one reaches stable/."""
import contextlib
import hashlib
import importlib.util
import io
import json
import re
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("lambda_build", ROOT / "scripts/lambda-build.py")
build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build)
UNITS = json.loads((ROOT / "deploy-units.json").read_text())["units"]

# Blocks that write a file while OpenTofu plans. A saved plan is applied on a new
# runner, which does not have that file.
BUILDS = re.compile(r'^\s*(?:data\s+"(?:archive_file|external)"|resource\s+"(?:archive_file|local_file|local_sensitive_file)")', re.M)
ALERTS = "Alert function still zipped by archive_file, until the second pull request of #638"
EXCEPTIONS = {
    "live/aws/staging/workloads/court-booker/alerts.tf": ALERTS,
    "live/aws/staging/workloads/lambda/python/court-booker/alerts.tf": ALERTS,
}


class NoBuildWhilePlanning(unittest.TestCase):
    def test_only_the_listed_exceptions_build_a_file(self):
        found = {
            path.relative_to(ROOT).as_posix()
            for top in ("live", "modules")
            for path in (ROOT / top).rglob("*.tf")
            if ".terraform" not in path.parts and ".terragrunt-cache" not in path.parts
            and BUILDS.search(path.read_text())
        }
        self.assertEqual(found, set(EXCEPTIONS), "build before planning (#638), or remove a fixed exception")

    def test_the_pattern_finds_builds_only(self):
        for line in ('data "external" "package" {', 'data "archive_file" "x" {', 'resource "local_file" "x" {'):
            self.assertTrue(BUILDS.search(line), line)
        for line in ('resource "aws_accessanalyzer_analyzer" "external" {', 'data "local_file" "x" {'):
            self.assertFalse(BUILDS.search(line), line)


class Manifest(unittest.TestCase):
    def test_package_units_are_selected_by_their_code_and_use_their_own_folder(self):
        units = [unit for unit in UNITS if "package" in unit]
        self.assertEqual(len(units), 5)
        for unit in units:
            with self.subTest(unit=unit["id"]):
                app = unit["package"].removeprefix("scripts/").removesuffix("-package.py")
                self.assertIn(unit["package"], unit["watch"])
                self.assertIn("scripts/lambda-build.py", unit["watch"])
                self.assertTrue(any(path.startswith(f"apps/lambda/python/3.14/{app}-calendar/") for path in unit["watch"]))
                main = (ROOT / unit["path"] / "main.tf").read_text()
                self.assertRegex(main, rf'service_name\s+= "{build.name(unit)}"')


class FakeBucket:
    def __init__(self, objects=None):
        self.objects = dict(objects or {})

    def __call__(self, operation, key, *arguments):
        stderr = ""
        if operation == "get-object":
            if key in self.objects:
                Path(arguments[0]).write_bytes(self.objects[key])
            else:
                stderr = "NoSuchKey"
        elif "--if-none-match" in arguments and key in self.objects:
            stderr = "PreconditionFailed"
        else:
            self.objects[key] = Path(arguments[1]).read_bytes()
        return subprocess.CompletedProcess([], 1 if stderr else 0, "", stderr)


class Upload(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "built.zip"
        path.write_bytes(b"built")
        self.sha = hashlib.sha256(b"built").hexdigest()
        self.package = {"path": str(path), "sha256": self.sha}
        self.unit = {"id": "aws-staging-swim-calendar", "environment": "staging"}
        self.candidate = f"candidate/swim-calendar/{self.sha}.zip"
        self.stable = f"stable/swim-calendar/{self.sha}.zip"

    def run_step(self, step, bucket):
        with patch.object(build, "s3", bucket), contextlib.redirect_stderr(io.StringIO()):
            step(self.unit, self.package)

    def test_candidate_is_written_once(self):
        bucket = FakeBucket()
        self.run_step(build.candidate, bucket)
        self.run_step(build.candidate, bucket)
        self.assertEqual(bucket.objects, {self.candidate: b"built"})

    def test_candidate_that_differs_is_kept_and_refused(self):
        bucket = FakeBucket({self.candidate: b"other"})
        with self.assertRaisesRegex(SystemExit, "checksum"):
            self.run_step(build.candidate, bucket)
        self.assertEqual(bucket.objects, {self.candidate: b"other"})

    def test_stable_gets_the_checked_candidate(self):
        bucket = FakeBucket({self.candidate: b"built"})
        self.run_step(build.stable, bucket)
        self.assertEqual(bucket.objects[self.stable], b"built")

    def test_missing_or_different_candidate_leaves_stable_alone(self):
        for objects, message in (({}, "NoSuchKey"), ({self.candidate: b"other"}, "checksum")):
            with self.subTest(message=message):
                bucket = FakeBucket(objects)
                with self.assertRaisesRegex(SystemExit, message):
                    self.run_step(build.stable, bucket)
                self.assertNotIn(self.stable, bucket.objects)


class Workflows(unittest.TestCase):
    def test_apply_copies_to_stable_before_it_applies(self):
        apply = (ROOT / ".github/workflows/tofu-apply.yml").read_text()
        copy = apply.index("lambda-build.py stable")
        self.assertLess(apply.index("apply_lock.py take"), copy)
        self.assertLess(copy, apply.index("tofu -chdir"))


if __name__ == "__main__":
    unittest.main()
