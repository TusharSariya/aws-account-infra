#!/usr/bin/env python3
"""The apply lock: one row that a pull request holds until it merges or is undone.

Design: docs/designs/cicd/ADR/00007-pipeline-flow.md. Use: docs/runbooks/apply-lock.md.
"""

import argparse
import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parents[1]
# OpenTofu's state locks share this table. Only ever touch our own key.
TABLE = "tofu-locks"
KEY = {"LockID": {"S": "pipeline/apply"}}
REPOSITORY = "TusharSariya/aws-account-infra"


class LockError(Exception):
    pass


class Conflict(LockError):
    """A conditional write lost."""


def aws(operation, request):
    command = ["aws", "dynamodb", operation, "--region", "us-east-1", "--output", "json",
               "--cli-input-json", json.dumps(request)]
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=60,
                              stdin=subprocess.DEVNULL)
        if done.returncode == 0:
            return json.loads(done.stdout or "{}")
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        raise LockError(f"Cannot reach the apply lock: {error}") from error
    if "ConditionalCheckFailedException" in done.stderr:
        raise Conflict("The apply lock changed.")
    raise LockError("Cannot reach the apply lock: " + done.stderr.strip())


def github(path):
    headers = {"Accept": "application/vnd.github+json"}
    if os.environ.get("GH_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["GH_TOKEN"]
    url = (f"{os.environ.get('GITHUB_API_URL', 'https://api.github.com')}/repos/"
           f"{os.environ.get('GITHUB_REPOSITORY', REPOSITORY)}/{path}")
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as response:
        return json.load(response)


def released(holder, api=github):
    """Whether GitHub says the holder is finished. Anything unclear means it is not."""
    match = re.fullmatch(r"(pr|run)/([1-9][0-9]*)", holder)
    if not match:
        return False
    kind, number = match.groups()
    try:
        if kind == "run":
            return api(f"actions/runs/{number}")["status"] == "completed"
        pull = api(f"pulls/{number}")
        # Closed without merging, or merged into another branch, keeps the lock.
        return pull["merged"] is True and pull["base"]["ref"] == "main"
    except Exception as error:  # noqa: BLE001 - every failure keeps the lock held
        print(f"Could not ask GitHub about {holder}: {error}", file=sys.stderr)
        return False


def read(call=aws):
    item = call("get-item", {"TableName": TABLE, "Key": KEY, "ConsistentRead": True}).get("Item")
    if item is None:
        return None
    try:
        row = {name: item.get(name, {}).get("S", "") for name in ("sha", "actor", "since", "updated")}
        row.update(holder=item["holder"]["S"], rev=item["rev"]["S"],
                   states=sorted(item.get("states", {}).get("SS", [])))
    except (KeyError, TypeError, AttributeError) as error:
        raise LockError("The apply lock row is not in the expected form.") from error
    return row


def describe(row):
    return (f"{row['holder']} since {row['since']} (commit {row['sha'][:12] or 'unknown'}, "
            f"by {row['actor']}, states: {', '.join(row['states']) or 'none'})")


def take(holder, states, sha="", actor="", call=aws, is_released=released):
    """Take, continue or take over the lock, each in one conditional write."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    values = {":holder": {"S": holder}, ":sha": {"S": sha}, ":actor": {"S": actor},
              ":now": {"S": now}, ":rev": {"S": uuid.uuid4().hex}}
    update = ("SET holder = :holder, sha = :sha, actor = :actor, updated = :now, "
              "since = if_not_exists(since, :now), rev = :rev")
    if states:
        # ADD on a set never drops what an earlier apply recorded.
        update += " ADD states :states"
        values[":states"] = {"SS": sorted(set(states))}
    try:
        call("update-item", {
            "TableName": TABLE, "Key": KEY, "UpdateExpression": update,
            "ConditionExpression": "attribute_not_exists(LockID) OR holder = :holder",
            "ExpressionAttributeValues": values})
        return read(call)
    except Conflict:
        pass
    row = read(call)
    if row is None:
        raise LockError("The apply lock changed while it was being taken. Try again.")
    if not is_released(row["holder"]):
        raise LockError(f"The apply lock is held by {describe(row)}. It is freed when that "
                        "pull request merges or is undone. See docs/runbooks/apply-lock.md.")
    item = {**KEY, "holder": values[":holder"], "sha": values[":sha"], "actor": values[":actor"],
            "since": values[":now"], "updated": values[":now"], "rev": values[":rev"]}
    if states:
        item["states"] = values[":states"]
    try:
        # Only the row that was looked up. Any write since then changed rev.
        call("put-item", {"TableName": TABLE, "Item": item, "ConditionExpression": "rev = :seen",
                          "ExpressionAttributeValues": {":seen": {"S": row["rev"]}}})
    except Conflict:
        raise LockError("Another run took the apply lock first. Try again.") from None
    print(f"Took over the apply lock from {row['holder']}, which has finished.")
    return read(call)


def delete(row, call):
    call("delete-item", {
        "TableName": TABLE, "Key": KEY, "ConditionExpression": "holder = :holder AND rev = :rev",
        "ExpressionAttributeValues": {":holder": {"S": row["holder"]}, ":rev": {"S": row["rev"]}}})


def free(holder, call=aws):
    """A workflow started by hand frees its own lock when it ends."""
    if not holder.startswith("run/"):
        raise LockError("Only a run frees its own lock. A pull request keeps it until it merges.")
    row = read(call)
    if row is None or row["holder"] != holder:
        print(f"{holder} does not hold the apply lock.")
        return
    delete(row, call)
    print(f"Freed the apply lock held by {holder}.")


def release_undone(holder, applied, call=aws):
    """Free the lock after a pull request that no longer changes any state applied them all."""
    row = read(call)
    if row is None:
        print("The apply lock is already free.")
        return
    if row["holder"] != holder:
        raise LockError(f"The apply lock is held by {describe(row)}, not {holder}.")
    left = sorted(set(row["states"]) - set(applied))
    if left:
        print(f"::warning::Keeping the apply lock: this run did not apply {', '.join(left)}.")
        return
    delete(row, call)
    print(f"Undone: applied {', '.join(row['states'])} back to main and freed the apply lock.")


def force_release(holder, reason, call=aws):
    if not reason.strip():
        raise LockError("Give a reason.")
    row = read(call)
    if row is None:
        raise LockError("The apply lock is already free.")
    if row["holder"] != holder:
        raise LockError(f"The apply lock is held by {describe(row)}, not {holder}.")
    delete(row, call)
    print(f"Removed the apply lock: {describe(row)}\nReason: {reason.strip()}\n"
          "Comment this on the pull request. Nothing now makes CI check those states.")


def unplanned(recorded, selected):
    """Recorded states that CI applies but this run did not select."""
    units = json.loads((ROOT / "deploy-units.json").read_text())["units"]
    by_hand_only = {unit["id"] for unit in units if not unit["ci"]}
    return sorted(set(recorded) - set(selected) - by_hand_only)


def main(argv=None, call=aws, api=github):
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("show")
    taking = commands.add_parser("take")
    holders = taking.add_mutually_exclusive_group(required=True)
    holders.add_argument("--pr", type=int)
    holders.add_argument("--run", type=int)
    taking.add_argument("--sha", default="")
    taking.add_argument("--units-json")
    taking.add_argument("states", nargs="*")
    undone = commands.add_parser("release-undone")
    undone.add_argument("--pr", type=int, required=True)
    undone.add_argument("--units-json", required=True)
    freeing = commands.add_parser("free")
    freeing.add_argument("--run", type=int, required=True)
    forcing = commands.add_parser("force-release")
    forcing.add_argument("holder", help="as `show` prints it, such as pr/123")
    forcing.add_argument("--reason", required=True)
    args = parser.parse_args(argv)
    selected = [unit["id"] for unit in json.loads(getattr(args, "units_json", None) or "[]")]
    try:
        if args.command == "show":
            row = read(call)
            print("The apply lock is free." if row is None else "Held by " + describe(row))
        elif args.command == "take":
            if args.pr is not None:
                try:
                    state = api(f"pulls/{args.pr}")["state"]
                except Exception as error:  # noqa: BLE001
                    raise LockError(f"Could not look up pull request {args.pr}: {error}") from error
                if state != "open":
                    raise LockError(f"Pull request {args.pr} is not open.")
            holder = f"pr/{args.pr}" if args.pr is not None else f"run/{args.run}"

            def check(row):
                missing = unplanned(row["states"], selected) if args.units_json else []
                if missing:
                    raise LockError(f"{', '.join(missing)} was applied under this lock but this run "
                                    "did not plan it. Plan again, then add the `apply` label again.")

            # Before recording anything: a refused run must leave no states to undo.
            if args.units_json and (row := read(call)) and row["holder"] == holder:
                check(row)
            row = take(holder, selected + args.states, args.sha,
                       os.environ.get("GITHUB_ACTOR") or "hand", call,
                       lambda other: released(other, api))
            print("Holding the apply lock:", describe(row))
            # tofu-apply or a laptop may have added states for this pull request since the read.
            check(row)
        elif args.command == "release-undone":
            release_undone(f"pr/{args.pr}", selected, call)
        elif args.command == "free":
            free(f"run/{args.run}", call)
        else:
            force_release(args.holder, args.reason, call)
    except LockError as error:
        raise SystemExit(f"::error::{error}") from None


if __name__ == "__main__":
    main()
