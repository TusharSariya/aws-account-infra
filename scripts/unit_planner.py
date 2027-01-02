#!/usr/bin/env python3
"""List the units that .github/workflows/units.yml plans and applies for a pull request.

Prints, for the merge commit, each changed unit, those that depend on it, and those that the
pull request has already applied (from the apply lock), with the stage each one is applied in.

Design: docs/designs/cicd/ADR/00009-opentofu-layout.md. Use: docs/designs/cicd/ARCH/terragrunt.md.
"""

import json
import os
from pathlib import Path
import subprocess
import sys

import apply_lock
import saved_plan

ROOT = Path(__file__).resolve().parents[1]
STAGES = 1  # Apply jobs in units.yml. Add one there before raising this.


def output(root, *command):
    return subprocess.check_output(command, cwd=root, text=True)


def staged(units):
    """Each unit one stage after the last of those it depends on. Terragrunt lists those first."""
    stage = {}
    for unit in units:
        needs = [stage[path] for path in unit.get("dependencies", []) if path in stage]
        stage[unit["path"]] = 1 + max(needs, default=0)
    return [{"id": path, "stage": number} for path, number in stage.items()]


def select(root, held=(), stages=STAGES):
    """(units, whether the pull request undoes everything it applied)"""
    # The merge commit's own units and dependencies, in order.
    described = {unit["path"]: unit for unit in saved_plan.find(root, "--dag", "--dependencies")}
    folders = {str(Path(name).parent) for name in output(
        root, "git", "ls-files", "-z", "--", ":(glob)live/**/terragrunt.hcl").split("\0") if name}
    # A committed .terragrunt-filters file can exclude a unit, and a change to it would select nothing.
    if missing := sorted(folders - described.keys()):
        raise saved_plan.PlanError("Terragrunt leaves out these units. Is there a "
                                   ".terragrunt-filters file? " + ", ".join(missing))
    listed = {unit["id"]: unit["path"]
              for unit in json.loads((root / "deploy-units.json").read_text())["units"]}
    if twice := sorted(described.keys() & listed.values()):
        raise saved_plan.PlanError("Two workflows would deploy the same unit. Remove it from "
                                   "deploy-units.json: " + ", ".join(twice))

    base, head = output(root, "git", "rev-parse", "HEAD^1", "HEAD").split()
    # The leading dots add the units that depend on a changed one.
    changed = {unit["path"] for unit in saved_plan.find(root, f"--filter=...[{base}...{head}]")}
    older = {unit["id"] for unit in json.loads(
        output(root, sys.executable, "scripts/deploy-units.py", "changed", base, head))}
    selected = changed | set(held) - listed.keys()
    older |= set(held) & listed.keys()
    if removed := sorted(selected - described.keys()):
        raise saved_plan.PlanError("These units were removed, so nothing can show what happens to "
                                   "their resources: " + ", ".join(removed))
    if selected and older:
        raise saved_plan.PlanError(
            "Split this pull request. It changes or has applied units that two workflows deploy: "
            f"{', '.join(sorted(selected))} here, and {', '.join(sorted(older))} in tofu-plan and "
            "tofu-apply.")
    units = staged(unit for path, unit in described.items() if path in selected)
    if late := [unit["id"] for unit in units if unit["stage"] > stages]:
        raise saved_plan.PlanError(f"units.yml applies {stages} stage(s). Split this pull request, or "
                                   "add a stage. These need a later one: " + ", ".join(late))
    return units, bool(held) and not changed


def main():
    try:
        pr = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())["pull_request"]["number"]
        row = apply_lock.read()
        held = row["states"] if row and row["holder"] == f"pr/{pr}" else []
        units, undo = select(ROOT, held)
    except (saved_plan.PlanError, apply_lock.LockError) as error:
        raise SystemExit(f"::error::{error}") from None
    print("units=" + json.dumps(units))
    print("undo=" + json.dumps(undo))


if __name__ == "__main__":
    main()
