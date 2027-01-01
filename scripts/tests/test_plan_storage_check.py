"""The decisions of plan_storage_check.py, against a fake `aws`."""
import json
from pathlib import Path
import subprocess
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import plan_storage_check
import saved_plan

RECORD = {"pr": 1, "commit": "a" * 40, "unit": "live/test", "id": "b" * 32}
KEY = saved_plan.key_of(RECORD)


def denied(operation, code="AccessDenied"):
    return 254, f"An error occurred ({code}) when calling the {operation} operation: refused"


def good(command):
    """What real AWS should answer: a dict on success, or (exit code, error)."""
    operation = command[2]
    if operation == "get-caller-identity":
        return {"Arn": "arn:aws:sts::1:assumed-role/github-ci-tofu-plan/session"}
    if operation == "list-objects-v2":
        return {"Contents": [{"Key": KEY, "ETag": "e", "Size": 1, "LastModified": "t"}]}
    if operation == "list-object-versions":
        return {"Versions": [{"VersionId": "null"}]}
    if operation == "create-multipart-upload":
        return {"UploadId": "u"}
    if operation == "upload-part":
        return {"ETag": "p"}
    if operation == "head-object":
        return {}
    name = "".join(word.title() for word in operation.split("-"))
    creates = operation in ("put-object", "complete-multipart-upload")
    if creates and "--if-none-match" in command:
        return denied(name, "PreconditionFailed")
    return denied(name)


def run(answer=good):
    calls = []

    def process(command, **_):
        calls.append(command)
        result = answer(command)
        if isinstance(result, dict):
            return subprocess.CompletedProcess(command, 0, json.dumps(result), "")
        return subprocess.CompletedProcess(command, result[0], "", result[1])

    passed, report = plan_storage_check.run_checks(RECORD, process)
    return passed, "\n".join(report), calls


def instead(operation, result, having=None, without=None):
    def answer(command):
        if command[2] == operation and (having is None or having in command) and without not in command:
            return result
        return good(command)
    return answer


class PlanStorageCheck(unittest.TestCase):
    def test_passes_when_everything_is_refused_as_expected(self):
        passed, report, _ = run()
        self.assertTrue(passed, report)
        self.assertNotIn("FAIL", report)

    def test_anything_wrongly_allowed_fails(self):
        for operation in ("get-object", "copy-object", "put-object", "complete-multipart-upload",
                          "delete-object"):
            with self.subTest(operation):
                self.assertFalse(run(instead(operation, {}))[0])

    def test_one_wrongly_allowed_case_fails(self):
        for operation, marker in (("get-object", "--version-id"), ("delete-object", "--version-id"),
                                  ("put-object", "--if-none-match")):
            with self.subTest(operation, marker=marker):
                self.assertFalse(run(instead(operation, {}, having=marker))[0])

    def test_a_wrong_reason_is_not_a_pass(self):
        for result in ((255, "Could not connect to the endpoint URL"),
                       denied("GetObject", "NoSuchKey"), denied("GetCallerIdentity"),
                       (252, "Unknown options: --version-id")):
            with self.subTest(result):
                self.assertFalse(run(instead("get-object", result))[0])

    def test_an_allowed_state_write_fails(self):
        # What S3 answers when the policy lets the request through.
        allowed = denied("PutObject", "NoSuchKey")
        self.assertFalse(run(instead("put-object", allowed, having="--if-match"))[0])

    def test_unreadable_state_fails(self):
        self.assertFalse(run(instead("head-object", (254, "(403) Forbidden")))[0])

    def test_nothing_is_tried_without_the_plan_role_or_the_plan(self):
        for answer in (instead("get-caller-identity", {"Arn": "arn:aws:iam::1:user/someone"}),
                       instead("list-objects-v2", {})):
            passed, _, calls = run(answer)
            self.assertFalse(passed)
            on_plan = [c[2] for c in calls if "--key" in c and KEY in c]
            self.assertEqual(on_plan, [])

    def test_a_changed_plan_fails(self):
        listings = iter(["e", "changed"])

        def answer(command):
            if command[2] == "list-objects-v2":
                return {"Contents": [{"Key": KEY, "ETag": next(listings), "Size": 1,
                                      "LastModified": "t"}]}
            return good(command)

        self.assertFalse(run(answer)[0])

    def test_writes_only_to_its_own_names(self):
        _, _, calls = run()
        for command in calls:
            if command[2] in ("put-object", "delete-object", "copy-object", "create-multipart-upload",
                              "upload-part", "complete-multipart-upload"):
                key = command[command.index("--key") + 1]
                if command[command.index("--bucket") + 1] == saved_plan.BUCKET:
                    self.assertIn(key, (KEY, f"{KEY}.copy"))
                else:
                    self.assertTrue(key.startswith("plan-role-check/1/"), key)
                    self.assertIn("--if-match", command)


if __name__ == "__main__":
    unittest.main()
