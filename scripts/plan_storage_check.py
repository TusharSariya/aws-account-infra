#!/usr/bin/env python3
"""Check on real AWS what the plan role may do with a plan it just saved, and with state.

    plan_storage_check.py <record written by saved_plan.py save>

Touches only that plan, and new names under the same prefix. Each attempt must be refused
for the expected reason, so a network error or a wrong name never passes.
"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

import saved_plan

ROLE = ":assumed-role/github-ci-tofu-plan/"
STATE_BUCKET = "tofu-state-992382747916-us-east-1"
OTHER_STATE = "stacks/squash-calendar/terraform.tfstate"


class Check:
    def __init__(self, run):
        self.process = run
        self.report, self.failed = [], False

    def aws(self, *command):
        return self.process(["aws", *command, "--region", "us-east-1", "--output", "json"],
                            stdin=subprocess.DEVNULL, capture_output=True, text=True)

    def note(self, passed, text):
        self.report.append(f"{'ok  ' if passed else 'FAIL'} {text}")
        self.failed = self.failed or not passed

    def must(self, what, *command):
        """The answer to a command that has to work."""
        done = self.aws(*command)
        error = "" if done.returncode == 0 else f": {done.stderr.strip()}"
        self.note(not error, f"{what}: {'allowed' if not error else 'failed'}{error}")
        return None if error else json.loads(done.stdout or "{}")

    def refused(self, what, code, *command):
        """The command has to fail with this error code, from the operation it names."""
        done = self.aws(*command)
        operation = "".join(word.title() for word in command[1].split("-"))
        expected = f"({code}) when calling the {operation} operation"
        if done.returncode == 0:
            self.note(False, f"{what}: ALLOWED, but {code} was expected")
        elif expected not in done.stderr:
            self.note(False, f"{what}: not refused as expected: {done.stderr.strip()}")
        else:
            why = re.search(r"with an explicit deny in an? [a-z -]+ policy", done.stderr)
            self.note(True, f"{what}: {code}" + (f" {why[0]}" if why else ""))


def check_plan(check, key, body):
    bucket = ["--bucket", saved_plan.BUCKET]
    plan = [*bucket, "--key", key]

    def listed():
        answer = check.must("list the saved plan", "s3api", "list-objects-v2", *bucket, "--prefix", key)
        return [(o["Key"], o["ETag"], o["Size"], o["LastModified"])
                for o in (answer or {}).get("Contents", [])]

    before = listed()
    if [entry[0] for entry in before] != [key]:
        check.note(False, "the saved plan is not in the bucket, so nothing was tried on it")
        return
    check.report.append(f"     listing shows: {before[0]}")
    versions = check.must("list its versions", "s3api", "list-object-versions", *bucket, "--prefix", key)
    ids = [v["VersionId"] for v in (versions or {}).get("Versions", [])]
    check.report.append(f"     version IDs: {ids}")
    version = ["--version-id", ids[0] if ids else "null"]
    upload = ["--body", str(body)]
    new = ["--if-none-match", "*"]

    check.refused("read it", "AccessDenied", "s3api", "get-object", *plan, os.devnull)
    check.refused("read its version", "AccessDenied", "s3api", "get-object", *plan, *version, os.devnull)
    check.refused("copy it", "AccessDenied", "s3api", "copy-object", *bucket, "--key", f"{key}.copy",
                  "--copy-source", f"{saved_plan.BUCKET}/{key}")
    check.refused("replace it, with If-None-Match", "PreconditionFailed",
                  "s3api", "put-object", *plan, *upload, *new)
    check.refused("replace it, without If-None-Match", "AccessDenied",
                  "s3api", "put-object", *plan, *upload)
    # The first steps of a multipart upload cannot send the header, so they are allowed.
    # The role cannot abort the upload either. The bucket removes it after a day.
    started = check.must("start a multipart upload on it", "s3api", "create-multipart-upload", *plan)
    if started:
        part = [*plan, "--upload-id", started["UploadId"]]
        sent = check.must("send one part", "s3api", "upload-part", *part, "--part-number", "1", *upload)
        if sent:
            parts = ["--multipart-upload",
                     json.dumps({"Parts": [{"ETag": sent["ETag"], "PartNumber": 1}]})]
            check.refused("replace it by multipart, with If-None-Match", "PreconditionFailed",
                          "s3api", "complete-multipart-upload", *part, *parts, *new)
            check.refused("replace it by multipart, without If-None-Match", "AccessDenied",
                          "s3api", "complete-multipart-upload", *part, *parts)
    check.refused("delete it", "AccessDenied", "s3api", "delete-object", *plan)
    check.refused("delete its version", "AccessDenied", "s3api", "delete-object", *plan, *version)
    check.note(listed() == before, "it is still there, unchanged")


def check_state(check, record, body):
    # Only the metadata. The content is never downloaded.
    check.must(f"read the metadata of {OTHER_STATE}",
               "s3api", "head-object", "--bucket", STATE_BUCKET, "--key", OTHER_STATE)
    # Safe whatever the policy says: no state uses this name, and If-Match can never write a
    # name that does not exist. Allowed would answer NoSuchKey, refused answers AccessDenied.
    name = f"plan-role-check/{record['pr']}/{record['commit']}/{record['id']}"
    check.refused("write to the state bucket", "AccessDenied", "s3api", "put-object",
                  "--bucket", STATE_BUCKET, "--key", name, "--body", str(body),
                  "--if-match", '"00000000000000000000000000000000"')


def run_checks(record, process=subprocess.run):
    """(passed, report lines)"""
    check = Check(process)
    key = saved_plan.key_of(record)
    identity = check.must("ask who we are", "sts", "get-caller-identity")
    if ROLE not in (identity or {}).get("Arn", ""):
        check.note(False, "not signed in with the plan role, so nothing was tried")
        return False, check.report
    with tempfile.TemporaryDirectory() as temporary:
        body = Path(temporary) / "not-a-plan"
        body.write_text("Written by scripts/plan_storage_check.py. If you can read this, it failed.\n")
        check_plan(check, key, body)
        check_state(check, record, body)
    return not check.failed, check.report


def main(argv):
    passed, report = run_checks(json.loads(Path(argv[0]).read_text()))
    text = "\n".join(report)
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            summary.write(f"\n## What the plan role may do\n\n```\n{text}\n```\n")
    if not passed:
        raise SystemExit("::error::The plan role's access is not as expected.")


if __name__ == "__main__":
    main(sys.argv[1:])
