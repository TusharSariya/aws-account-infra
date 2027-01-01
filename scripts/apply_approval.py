#!/usr/bin/env python3
"""Checks that one `apply` label approves one commit.

check:   stop before an apply if the approval is out of date.
earlier: say whether this commit was already applied by an earlier run.
"""

import json
import os
from pathlib import Path
import subprocess
import sys
import urllib.parse
import urllib.request

LABEL = "apply"
AGAIN = "Review the new plan, then add the `apply` label again."


def check(event, live, merged_onto, main):
    """Raise ValueError unless the labelled commit is still the one to apply."""
    if event.get("action") != "labeled" or event.get("label", {}).get("name") != LABEL:
        raise ValueError("Only adding the `apply` label starts an apply.")
    if live["state"] != "open":
        raise ValueError("The pull request is no longer open.")
    if live["head"]["sha"] != event["pull_request"]["head"]["sha"]:
        raise ValueError("The pull request has new commits since it was approved. " + AGAIN)
    if LABEL not in {label["name"] for label in live["labels"]}:
        raise ValueError("The `apply` label was removed before the apply started.")
    if merged_onto != main:
        raise ValueError("`main` has moved since this was approved. Update the branch. " + AGAIN)


def applied(runs, jobs_of, head, since, current, reboot):
    """Whether the newest apply on this branch succeeded for exactly this commit.

    Only the newest one counts: a later apply of another commit, or a failed or
    unfinished one, means this commit is not what is deployed.
    """
    for run in sorted(runs, key=lambda item: item["created_at"], reverse=True):
        if run["id"] == current or run["created_at"] < since:
            continue
        jobs = jobs_of(run["id"])
        results = {job["name"]: job["conclusion"] for job in jobs}
        # runner-apply is a called workflow: "runner-apply / <job>" for each job.
        applying = {result for name, result in results.items()
                    if name == "apply" or name.split(" / ")[0] == "runner-apply"}
        if applying <= {"skipped"}:
            continue
        return (
            run["head_sha"] == head
            and applying <= {"success", "skipped"}
            and results.get("apply-gate") == "success"
            and (not reboot or any(
                name.startswith("worker-maintenance") and result == "success"
                for name, result in results.items()))
        )
    return False


def api(path, method="GET"):
    request = urllib.request.Request(
        f"{os.environ['GITHUB_API_URL']}/repos/{os.environ['GITHUB_REPOSITORY']}/{path}",
        headers={"Authorization": "Bearer " + os.environ["GH_TOKEN"],
                 "Accept": "application/vnd.github+json"},
        method=method,
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def main():
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    pr = event["pull_request"]
    if sys.argv[1:] == ["check"]:
        merged_onto = subprocess.check_output(["git", "rev-parse", "HEAD^1"], text=True).strip()
        try:
            check(event, api(f"pulls/{pr['number']}"), merged_onto,
                  api("git/ref/heads/main")["object"]["sha"])
        except ValueError as error:
            raise SystemExit(f"::error::{error}")
        print("The approval matches this commit and the current main.")
    elif sys.argv[1:] == ["earlier"]:
        query = urllib.parse.urlencode(
            {"branch": pr["head"]["ref"], "event": "pull_request", "per_page": 100})
        result = applied(
            api("actions/workflows/tofu-apply.yml/runs?" + query)["workflow_runs"],
            lambda run: api(f"actions/runs/{run}/jobs?per_page=100")["jobs"],
            pr["head"]["sha"], pr["created_at"], int(os.environ["GITHUB_RUN_ID"]),
            os.environ["REBOOT_REQUIRED"] == "true")
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write(f"applied={str(result).lower()}\n")
        print("Already applied by an earlier run:", result)
    else:
        raise SystemExit("usage: apply_approval.py check|earlier")


if __name__ == "__main__":
    main()
