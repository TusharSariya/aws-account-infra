#!/usr/bin/env python3
"""The runner and queue units from a pull request, around scripts/homelab-ci.py.

publish: upload the plan that homelab-ci.py made and list it on the pull request.
ready:   just before the apply: compare with the listed plan, wait for the runners,
         and check the approval again. Leaves the reviewed file for homelab-ci.py.
release: free the apply lock after an undo, once apply-gate has passed.

Use: docs/runbooks/runner-apply.md.
"""

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid

import apply_approval
import apply_lock
import saved_plan

ROOT = Path(__file__).resolve().parents[1]
UNITS = {"management": "kubernetes-homelab-management", "cache": "kubernetes-homelab-ci"}
WAIT = 900  # Seconds. The job's AWS session lasts an hour, waking the hosts included.
POLL = 20


def marker(unit):
    # saved_plan finds its comment by this. Each unit has its own comment, apart
    # from the comments of other workflows.
    saved_plan.MARKER = f"<!-- runner-plan {unit} "


def tofu(root, unit):
    directory = root / "live/kubernetes" / unit.removeprefix("kubernetes-")
    return lambda *arguments, **options: saved_plan.run(
        ["tofu", f"-chdir={directory}", *arguments], **options)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def post(pr, body):
    request = urllib.request.Request(
        f"{os.environ['GITHUB_API_URL']}/repos/{os.environ['GITHUB_REPOSITORY']}/issues/{pr}/comments",
        data=json.dumps({"body": body}).encode(),
        headers={"Authorization": "Bearer " + os.environ["GH_TOKEN"],
                 "Accept": "application/vnd.github+json"},
        method="POST")
    with urllib.request.urlopen(request, timeout=30):
        pass


def publish(root, unit, private, event, merged_onto, api, comment=post):
    marker(unit)
    pr = event["pull_request"]
    plan = private / "ci.tfplan"
    record = {"unit": unit, "pr": pr["number"], "commit": pr["head"]["sha"],
              "main": merged_onto, "id": uuid.uuid4().hex}
    record.update(saved_plan.describe(saved_plan.load(tofu(root, unit), plan), sha(plan), {}))
    saved_plan.s3("put-object", saved_plan.key_of(record), "--body", str(plan),
                  "--if-none-match", "*")
    body = saved_plan.render([record])
    comment(pr["number"], body)
    # A new plan needs a new approval (ADR 00007).
    saved_plan.unapprove(pr["number"], api)
    print(saved_plan.section(record))


def busy(ci, pods):
    """Pods that are runners with a job, by the same rule as the apply itself."""
    names = []
    for pod in pods:
        try:
            ci.require_idle_runners([pod])
        except ValueError:
            names.append(pod["metadata"].get("name", "unnamed"))
    return names


def wait_for_runners(ci, kube, unit, seconds=WAIT, sleep=time.sleep, clock=time.monotonic):
    deadline = clock() + seconds
    while True:
        names = busy(ci, json.loads(ci.run(kube + ["get", "pods", "-A", "-o", "json"]))["items"])
        if not names:
            return
        if clock() >= deadline:
            raise saved_plan.PlanError(
                f"Runners were still busy after {seconds // 60} minutes, so nothing in {unit} was "
                f"changed. Busy: {', '.join(names[:10])}. Let those jobs finish, then remove and "
                "add the `apply` label again.")
        print(f"Waiting for {len(names)} busy runners: {', '.join(names[:10])}", flush=True)
        sleep(POLL)


def listed(unit, pr, merged_onto, api):
    """The plan of this unit that was on the pull request when the label was added."""
    marker(unit)
    records = saved_plan.reviewed(pr["number"], pr["updated_at"], api)
    record = records[0]
    if len(records) != 1 or (record["unit"], record["pr"], record["commit"], record["main"]) != (
            unit, pr["number"], pr["head"]["sha"], merged_onto):
        raise saved_plan.PlanError(
            f"The listed plan for {unit} was made for another commit or an older `main`. Plan again.")
    return record


def ready(root, unit, private, event, merged_onto, api, wait, call=apply_lock.aws):
    """Whether there is something to apply. Raises unless it is still approved."""
    pr = event["pull_request"]
    number = pr["number"]

    def approved():
        live = api(f"pulls/{number}")
        if live["head"]["repo"]["full_name"] != os.environ["GITHUB_REPOSITORY"]:
            raise saved_plan.PlanError("A fork never applies.")
        if live["user"]["login"] == "dependabot[bot]":
            raise saved_plan.PlanError("A Dependabot pull request never applies.")
        apply_approval.check(event, live, merged_onto, api("git/ref/heads/main")["object"]["sha"])
        row = apply_lock.read(call)
        if row is None or row["holder"] != f"pr/{number}":
            raise saved_plan.PlanError("This pull request no longer holds the apply lock.")

    approved()
    # Both were approved, so that management is never applied without a plan for ci.
    record = {name: listed(name, pr, merged_onto, api) for name in UNITS.values()}[unit]
    fresh_file = private / "ci.tfplan"
    with tempfile.TemporaryDirectory() as temporary:
        saved_file = Path(temporary) / "saved.tfplan"
        saved_plan.s3("get-object", saved_plan.key_of(record), str(saved_file))
        if sha(saved_file) != record["sha256"]:
            raise saved_plan.PlanError("The plan file does not have the reviewed checksum.")
        saved = saved_plan.load(tofu(root, unit), saved_file)
        if {**record, **saved_plan.describe(saved, record["sha256"], {})} != record:
            raise saved_plan.PlanError("The plan comment does not describe the plan file.")
        fresh = saved_plan.load(tofu(root, unit), fresh_file)
        differences = saved_plan.compare(saved, fresh, {})
        if differences:
            new = {**record, "id": uuid.uuid4().hex,
                   **saved_plan.describe(fresh, sha(fresh_file), {})}
            report = "\n".join(["## Planning again gave a different result", "",
                                *(f"- {line}" for line in differences), "",
                                saved_plan.section(new), ""])
            if os.environ.get("GITHUB_STEP_SUMMARY"):
                with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
                    summary.write(report)
            print(report)
            raise saved_plan.PlanError(
                f"Nothing in {unit} was changed. Plan again, then add the `apply` label again.")
        if not record["lines"]:
            approved()
            print(f"{unit} has no changes, so there is nothing to apply.")
            return False
        wait()
        approved()  # Waiting takes a while.
        # homelab-ci.py applies the file its receipt names: make that the reviewed one.
        shutil.copyfile(saved_file, fresh_file)
        receipt = private / "ci-record.json"
        value = json.loads(receipt.read_text())
        value["plan"] = record["sha256"]
        receipt.write_text(json.dumps(value, indent=2))
        return True


def release(event, applied, api, call=apply_lock.aws):
    """`applied` is what the apply job applied. runner-apply applied both runner units."""
    pr = event["pull_request"]
    if api(f"pulls/{pr['number']}")["head"]["sha"] != pr["head"]["sha"]:
        print("::warning::Keeping the apply lock: the pull request has new commits since this undo.")
        return
    ids = [unit["id"] for unit in applied] + list(UNITS.values())
    apply_lock.release_undone(f"pr/{pr['number']}", ids, call)


def homelab_ci():
    spec = importlib.util.spec_from_file_location("homelab_ci", ROOT / "scripts/homelab-ci.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main(argv=None):
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("publish", "ready"):
        command = commands.add_parser(name)
        command.add_argument("--scope", choices=UNITS, required=True)
        command.add_argument("--private", type=Path, required=True)
    commands.add_parser("release")
    args = parser.parse_args(argv)
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        if args.command == "release":
            release(event, json.loads(os.environ["APPLIED_UNITS"]), apply_approval.api)
            return
        unit, private = UNITS[args.scope], args.private.resolve()
        merged_onto = subprocess.check_output(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD^1"], text=True).strip()
        if args.command == "publish":
            publish(ROOT, unit, private, event, merged_onto, apply_approval.api)
            return
        kube = ["kubectl", "--kubeconfig", str(private / "kubeconfig"), "--request-timeout=30s"]
        changes = ready(ROOT, unit, private, event, merged_onto, apply_approval.api,
                        lambda: wait_for_runners(homelab_ci(), kube, unit))
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write(f"apply={str(changes).lower()}\n")
    except (saved_plan.PlanError, apply_lock.LockError, ValueError) as error:
        raise SystemExit(f"::error::{error}") from None


if __name__ == "__main__":
    main()
