#!/usr/bin/env python3
"""List the units that .github/workflows/units.yml plans for a pull request's merge commit.

Prints the changed units that Terragrunt deploys, and the stage each one is applied in.

Design: docs/designs/cicd/ADR/00009-opentofu-layout.md. Use: docs/designs/cicd/ARCH/terragrunt.md.
"""

import json
from pathlib import Path
import subprocess
import sys

import saved_plan

ROOT = Path(__file__).resolve().parents[1]
# Described in Terragrunt, but still deployed by today's workflow. #610 empties this.
NOT_YET = {"live/aws/staging/workloads/lambda/python/squash-calendar"}


def output(root, *command):
    return subprocess.check_output(command, cwd=root, text=True)


def stages(units):
    """Each unit one stage after the last of those it depends on. Terragrunt lists those first."""
    stage = {}
    for unit in units:
        needs = [stage[path] for path in unit.get("dependencies", []) if path in stage]
        stage[unit["path"]] = 1 + max(needs, default=0)
    return [{"path": path, "stage": number} for path, number in stage.items()]


def select(root, not_yet=NOT_YET):
    described = {unit["path"] for unit in saved_plan.find(root, "--dag")}
    folders = {str(Path(name).parent) for name in output(
        root, "git", "ls-files", "-z", "--", ":(glob)live/**/terragrunt.hcl").split("\0") if name}
    # Terragrunt drops these without an error, so a change to them would select nothing.
    if missing := sorted(folders - described):
        raise saved_plan.PlanError("Terragrunt leaves out these units. They depend on each other, or "
                                   "a .terragrunt-filters file excludes them: " + ", ".join(missing))
    listed = {unit["path"] for unit in json.loads((root / "deploy-units.json").read_text())["units"]}
    if twice := sorted(listed & described - not_yet):
        raise saved_plan.PlanError("Two workflows would deploy the same unit. Remove it from "
                                   "deploy-units.json: " + ", ".join(twice))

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


def main():
    try:
        print("units=" + json.dumps(select(ROOT)))
    except saved_plan.PlanError as error:
        raise SystemExit(f"::error::{error}") from None


if __name__ == "__main__":
    main()
