#!/usr/bin/env python3
"""List the work of .github/workflows/units.yml for a pull request's merge commit.

touched: whether the pull request changes a file in that workflow's path filter.
units:   the changed units that Terragrunt deploys, and the stage each one is applied in.

Design: docs/designs/cicd/ADR/00009-opentofu-layout.md. Use: docs/designs/cicd/ARCH/terragrunt.md.
"""

import json
from pathlib import Path
import re
import subprocess
import sys

import saved_plan

ROOT = Path(__file__).resolve().parents[1]
# Described in Terragrunt, but still deployed by today's workflow. #610 empties this.
NOT_YET = {"live/aws/staging/workloads/lambda/python/squash-calendar"}


def output(root, *command):
    return subprocess.check_output(command, cwd=root, text=True)


def watched(root):
    """The path filter as git pathspecs. GitHub and git read `folder/**` the same way."""
    workflow = (root / ".github/workflows/units.yml").read_text()
    found = re.findall(r'^ {6}- "(.+)"$', workflow, re.M)
    if not found:
        raise saved_plan.PlanError("units.yml has no path filter.")
    return [f":(glob){path}" for path in found]


def touched(root):
    return bool(output(root, "git", "diff", "--name-only", "--no-renames", "HEAD^1", "HEAD", "--",
                       *watched(root)))


def stages(units):
    """Each unit one stage after the last of those it depends on. Terragrunt lists those first."""
    stage = {}
    for unit in units:
        needs = [stage[path] for path in unit.get("dependencies", []) if path in stage]
        stage[unit["path"]] = 1 + max(needs, default=0)
    return [{"path": path, "stage": number} for path, number in stage.items()]


def select(root, not_yet=NOT_YET):
    described = {unit["path"]: unit for unit in saved_plan.find(root, "--reading")}
    listed = {unit["path"] for unit in json.loads((root / "deploy-units.json").read_text())["units"]}
    if twice := sorted(listed & described.keys() - not_yet):
        raise saved_plan.PlanError("Two workflows would deploy the same unit. Remove it from "
                                   "deploy-units.json: " + ", ".join(twice))
    files = {name for unit in described.values() for name in unit.get("reading", [])}
    covered = output(root, "git", "ls-files", "-z", "--", *watched(root)).split("\0")
    if missed := sorted(files - set(covered)):
        raise saved_plan.PlanError("Add these declared files to the path filter in units.yml: "
                                   + ", ".join(missed))

    base, head = output(root, "git", "rev-parse", "HEAD^1", "HEAD").split()
    # The leading dots add the units that depend on a changed one.
    changed = [unit for unit in saved_plan.find(root, "--dag", "--dependencies",
                                                f"--filter=...[{base}...{head}]")
               if unit["path"] not in not_yet]
    if removed := sorted(unit["path"] for unit in changed if unit["path"] not in described):
        raise saved_plan.PlanError("These units were removed, so nothing can show what happens to "
                                   "their resources: " + ", ".join(removed))
    older = json.loads(output(root, sys.executable, "scripts/deploy-units.py", "changed", base, head))
    if changed and older:
        raise saved_plan.PlanError(
            "Split this pull request. It changes units that two workflows deploy: "
            + ", ".join(unit["path"] for unit in changed) + " here, and "
            + ", ".join(unit["path"] for unit in older) + " in tofu-plan and tofu-apply.")
    return stages(changed)


def main(command, root=ROOT):
    try:
        value = {"touched": touched, "units": select}[command](root)
    except saved_plan.PlanError as error:
        raise SystemExit(f"::error::{error}") from None
    print(f"{command}={json.dumps(value)}")


if __name__ == "__main__":
    main(*sys.argv[1:])
