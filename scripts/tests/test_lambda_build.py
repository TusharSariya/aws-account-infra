"""OpenTofu builds nothing, and calendar releases are never overwritten."""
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
UNITS = {unit["id"]: unit for unit in json.loads((ROOT / "deploy-units.json").read_text())["units"]}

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


class Calendars(unittest.TestCase):
    def test_each_names_a_release_and_only_infrastructure_selects_it(self):
        for _, variable, releases in build.PACKAGES.values():
            if variable != "release_zip_key":
                continue
            for name in releases:
                with self.subTest(calendar=name):
                    unit = UNITS[f"aws-staging-{name}"]
                    self.assertEqual(unit["watch"], [
                        unit["path"] + "/", unit["var_file"], "modules/aws/swimming-calendar/"])
                    self.assertRegex((ROOT / unit["var_file"]).read_text(),
                                     rf'(?m)^release_zip_key = "stable/{name}/[0-9a-f]{{64}}\.zip"$')


class Alerter(unittest.TestCase):
    def test_the_package_matches_the_code_the_api_unit_still_zips(self):
        # Remove this test with the unit's copy, when the unit takes alerter_zip_key.
        copy = ROOT / "live/aws/staging/workloads/lambda/python/court-booker/alerter.py"
        package = ROOT / "apps/lambda/python/3.12/court-booker-alerter/alerter.py"
        self.assertEqual(package.read_bytes(), copy.read_bytes())


class Module(unittest.TestCase):
    def test_uploaded_zips_leave_state_without_being_deleted(self):
        # Without this block a plan destroys the live zips. Remove it, and this test,
        # once all five calendars have applied.
        module = (ROOT / "modules/aws/swimming-calendar/main.tf").read_text()
        self.assertRegex(module, r"removed \{\s*from = aws_s3_object\.release\s*lifecycle \{\s*destroy = false")


class FakeBucket:
    def __init__(self, objects=None):
        self.objects = dict(objects or {})

    def __call__(self, operation, key, *arguments):
        stderr = ""
        if operation == "get-object":
            Path(arguments[0]).write_bytes(self.objects[key])
        elif key in self.objects:
            assert "--if-none-match" in arguments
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

    def release(self, bucket, app):
        output = io.StringIO()
        with patch.object(build, "s3", bucket), patch.object(build, "build", return_value=self.package), \
                patch("sys.argv", ["", "stable", app]), contextlib.redirect_stdout(output):
            build.main()
        return output.getvalue()

    def test_shared_code_is_released_to_both_swim_calendars_once(self):
        bucket = FakeBucket()
        first = self.release(bucket, "swim-calendar")
        self.assertEqual(self.release(bucket, "swim-calendar"), first)
        keys = {f"stable/{name}/{self.sha}.zip" for name in ("swim-calendar", "paul-reynolds-swim-calendar")}
        self.assertEqual(set(bucket.objects), keys)
        for key in keys:
            self.assertIn(f'release_zip_key = "{key}"', first)

    def test_an_object_that_differs_is_kept_and_refused(self):
        key = f"stable/squash-calendar/{self.sha}.zip"
        bucket = FakeBucket({key: b"other"})
        with self.assertRaisesRegex(SystemExit, "checksum"):
            self.release(bucket, "squash-calendar")
        self.assertEqual(bucket.objects, {key: b"other"})

    def test_two_runs_writing_one_key_retry_until_one_zip_is_there(self):
        key = f"stable/squash-calendar/{self.sha}.zip"
        bucket = FakeBucket({key: b"built"})
        busy = [subprocess.CompletedProcess([], 1, "", "ConditionalRequestConflict")]

        def s3(operation, *arguments):
            return busy.pop() if busy and operation == "put-object" else bucket(operation, *arguments)

        with patch.object(build.time, "sleep") as sleep:
            self.release(s3, "squash-calendar")
        sleep.assert_called_once_with(1)
        self.assertEqual(bucket.objects, {key: b"built"})


if __name__ == "__main__":
    unittest.main()
