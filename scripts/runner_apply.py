#!/usr/bin/env python3
"""The runner and queue units from a pull request, around scripts/homelab-ci.py.

publish: upload the plan that homelab-ci.py made and list it on the pull request.
ready:   just before the apply: check the approval again and leave the listed plan file,
         with its receipt, for `homelab-ci.py apply`. OpenTofu refuses a stale plan.
release: free the apply lock after an undo, once apply-gate has passed.

Use: docs/runbooks/runner-apply.md.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.request
import uuid

import apply_approval
import apply_lock
import saved_plan
from local_lifecycle_record import tree_digest

ROOT = Path(__file__).resolve().parents[1]
UNITS = {"management": "kubernetes-homelab-management", "cache": "kubernetes-homelab-ci"}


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


def ready(root, unit, private, event, merged_onto, api):
    """Leave the reviewed plan file and its receipt. Raises unless it is still approved."""
    pr = event["pull_request"]
    # Waking the hosts takes a while, so the approval is read again here.
    apply_approval.check(event, api(f"pulls/{pr['number']}"), merged_onto,
                         api("git/ref/heads/main")["object"]["sha"])
    # Both were approved, so that management is never applied without a plan for ci.
    record = {name: listed(name, pr, merged_onto, api) for name in UNITS.values()}[unit]
    plan = private / "ci.tfplan"
    saved_plan.s3("get-object", saved_plan.key_of(record), str(plan))
    if sha(plan) != record["sha256"]:
        raise saved_plan.PlanError("The plan file does not have the reviewed checksum.")
    saved = saved_plan.load(tofu(root, unit), plan)
    if {**record, **saved_plan.describe(saved, record["sha256"], {})} != record:
        raise saved_plan.PlanError("The plan comment does not describe the plan file.")
    # `homelab-ci.py apply` applies only the file its receipt names. It keeps its guard,
    # capacity check and empty post-plan, and OpenTofu refuses the file if the state changed.
    (private / "ci-record.json").write_text(json.dumps({
        "source": tree_digest(), "plan": record["sha256"], "kubeconfig": sha(private / "kubeconfig"),
        "time": time.time(), "apply": "not-started"}, indent=2))


def release(event, applied, api, call=apply_lock.aws):
    """`applied` is what the apply job applied. runner-apply applied both runner units."""
    pr = event["pull_request"]
    if api(f"pulls/{pr['number']}")["head"]["sha"] != pr["head"]["sha"]:
        print("::warning::Keeping the apply lock: the pull request has new commits since this undo.")
        return
    ids = [unit["id"] for unit in applied] + list(UNITS.values())
    apply_lock.release_undone(f"pr/{pr['number']}", ids, call)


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
        ready(ROOT, unit, private, event, merged_onto, apply_approval.api)
    except (saved_plan.PlanError, apply_lock.LockError, ValueError) as error:
        raise SystemExit(f"::error::{error}") from None


if __name__ == "__main__":
    main()
