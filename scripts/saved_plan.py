#!/usr/bin/env python3
"""Saved plans: plan a unit, list it for review, and apply only what was reviewed.

save:      plan a unit in a copy with only its declared files, upload the plan file and write its record.
comment:   print the pull request comment for the records.
unapprove: remove the `apply` label, because there is a new plan.
pending:   fail if a record has changes, because they are not applied.
to-apply:  check the approval, and list the units with changes.
apply:     check the reviewed plan, then apply the saved file. OpenTofu refuses it if the state changed.

Design: docs/designs/cicd/ADR/00007-pipeline-flow.md. Use: docs/designs/cicd/ARCH/terragrunt.md.
"""

import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import uuid

import apply_approval

ROOT = Path(__file__).resolve().parents[1]
BUCKET = "tofu-plans-992382747916-us-east-1"
MARKER = "<!-- saved-plans "
BOT = "github-actions[bot]"
# These read nothing, without an error, when a file was not declared.
HIDES = re.compile(r"\b(?:fileset|fileexists)\(|\btry\(\s*(?:file|templatefile)|\boptional_var_files\b")
SHOWN = 20  # Changes listed per unit, not counting deletes, replacements and forgets.


class PlanError(Exception):
    pass


def run(command, ok=(0,), **options):
    done = subprocess.run(command, stdin=subprocess.DEVNULL, **options)
    if done.returncode not in ok:
        raise PlanError(f"{' '.join(map(str, command[-4:]))} failed with exit code {done.returncode}."
                        + (f"\n{done.stderr}" if done.stderr else ""))
    return done


def s3(operation, key, *arguments):
    run(["aws", "s3api", operation, "--region", "us-east-1", "--bucket", BUCKET, "--key", key,
         *arguments], stdout=subprocess.DEVNULL)


def key_of(record):
    for name, pattern in (("pr", r"[1-9][0-9]*"), ("commit", r"[0-9a-f]{40}"), ("id", r"[0-9a-f]{32}"),
                          ("unit", r"(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9_./-]*")):
        if not re.fullmatch(pattern, str(record.get(name))):
            raise PlanError(f"The plan record has an unexpected {name}.")
    return "{pr}/{commit}/{unit}/{id}.tfplan".format(**record)


# Planning.

def terragrunt_command():
    binary = os.environ.get("TERRAGRUNT_BIN")
    return [binary] if binary else [sys.executable, str(ROOT / "scripts/terragrunt.py")]


def find(root, *arguments):
    """Units as Terragrunt sees them: path, dependencies and, with --reading, declared files."""
    return json.loads(run([*terragrunt_command(), "find", "--json", "--log-level=error", *arguments],
                          cwd=root, stdout=subprocess.PIPE, text=True).stdout)


@contextlib.contextmanager
def declared_copy(root, unit):
    """A new repository with only the unit, the units it depends on and the files they declare."""
    units = find(root, "--reading", f"--filter={{./{unit}}}...")
    if unit not in [found["path"] for found in units]:
        raise PlanError(f"Terragrunt does not know the unit {unit}.")
    files = {name for found in units for name in found.get("reading", [])}
    files.update(filter(None, run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--",
         *(found["path"] for found in units)],
        cwd=root, stdout=subprocess.PIPE, text=True).stdout.split("\0")))
    with tempfile.TemporaryDirectory() as folder:
        copy = Path(folder).resolve()
        run(["git", "init", "--quiet", str(copy)])  # Otherwise get_repo_root() finds the checkout.
        for name in sorted(files):
            if name.endswith((".tf", ".hcl")) and HIDES.search((root / name).read_text()):
                raise PlanError(f"{name} can hide a file that was not declared. See "
                                "docs/designs/cicd/ARCH/terragrunt.md#declared-files.")
            (copy / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(root / name, copy / name, follow_symlinks=False)
        yield copy


def snapshot(directory):
    """The content of every file that a plan could have built."""
    files = {}
    for folder, folders, names in os.walk(directory):
        inside = Path(folder).name == ".terraform"
        folders[:] = [name for name in folders
                      if name not in (".git", ".terragrunt-cache", "__pycache__")
                      and not (inside and name == "providers")]
        for name in names:
            path = Path(folder, name)
            if path.is_file() and not (inside and name == "terraform.tfstate"):
                files[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    return files


@contextlib.contextmanager
def initialized(root, unit):
    """The unit, initialized in a new download folder. Yields (terragrunt, temporary folder)."""
    command = terragrunt_command()
    with tempfile.TemporaryDirectory() as folder:
        temporary = Path(folder).resolve()
        environment = {**os.environ, "TG_NON_INTERACTIVE": "true", "TG_NO_COLOR": "true",
                       "TG_DOWNLOAD_DIR": str(temporary / "download")}

        def terragrunt(*arguments, **options):
            return run([*command, *arguments], cwd=root / unit, env=environment, **options)

        terragrunt("init", "-input=false", "-lockfile=readonly")
        yield terragrunt, temporary


def load(terragrunt, plan):
    """The plan as JSON. Holds secrets: never print."""
    return json.loads(terragrunt("show", "-json", str(plan), capture_output=True, text=True).stdout)


# The record and the comment.

def code(text):
    """Untrusted text as inline code, which GitHub does not treat as Markdown, HTML or a mention."""
    return "`" + "".join(c if c.isprintable() and c != "`" else f"\\u{ord(c):04x}"
                         for c in str(text)) + "`"


def change_lines(plan):
    """[label, name, moved from] for each change, deletes, replacements and forgets first."""
    lines = []
    for entry in plan.get("resource_changes", []):
        actions = entry["change"]["actions"]
        if {"create", "delete"} <= set(actions):
            labels = ["REPLACE"]
        else:
            labels = [a.upper() if a in ("delete", "forget") else a for a in actions if a != "no-op"]
        if entry["change"].get("importing"):
            labels.append("import")
        if entry.get("previous_address"):
            labels.append("move")
        if not labels:
            continue
        if entry.get("deposed"):
            labels.append("deposed object")
        lines.append([", ".join(labels), entry["address"], entry.get("previous_address", "")])
    for name, change in plan.get("output_changes", {}).items():
        if change["actions"] != ["no-op"]:
            lines.append([f"output {', '.join(change['actions'])}", name, ""])
    return sorted(lines, key=lambda line: (not destroys(line), line[1]))


def destroys(line):
    return any(word in line[0] for word in ("DELETE", "REPLACE", "FORGET"))


def changes(record):
    """Whether there is something to apply. A move, import or forget counts."""
    return bool(record["lines"])


def describe(plan, sha256, _overrides=None):  # runner_apply.py (#658) still passes {}.
    """Everything in a record that comes from the plan file itself."""
    lines = change_lines(plan)
    kept = sum(map(destroys, lines)) + SHOWN
    return {"sha256": sha256, "lines": lines[:kept], "hidden": max(0, len(lines) - kept)}


def section(record):
    lines = record["lines"]
    destroyed = sum(map(destroys, lines))
    count = len(lines) + record["hidden"]
    title = f"**{destroyed} to delete, replace or forget**, " if destroyed else ""
    other = "other changes" if destroyed else "changes"
    title += f"{other}: {count - destroyed}" if count else "no changes"
    text = [f"### {code(record['unit'])}: {title}", "",
            f"Plan {code(record['id'])}  ", f"SHA-256 {code(record['sha256'])}", ""]
    for line in lines:
        label = f"**{line[0]}**" if destroys(line) else line[0]
        moved = f" (from {code(line[2])})" if line[2] else ""
        text.append(f"- {label} {code(line[1])}{moved}")
    if record["hidden"]:
        text.append(f"- and {record['hidden']} more, none deleted, replaced or forgotten")
    return "\n".join(text)


def render(records):
    """The comment. The first line carries the records, and the rest is made from them alone."""
    records = sorted(records, key=lambda record: record["unit"])
    if not records or len({(r["pr"], r["commit"], r["main"]) for r in records}) != 1 \
            or len({r["unit"] for r in records}) != len(records):
        raise PlanError("A comment lists one plan for each unit, of one commit and one `main`.")
    data = json.dumps(records, sort_keys=True, separators=(",", ":"))
    data = data.replace("<", "\\u003c").replace(">", "\\u003e")
    text = "\n\n".join([
        f"{MARKER}{data} -->\n## Saved plans",
        f"Commit {code(records[0]['commit'])} on `main` {code(records[0]['main'])}. "
        + ("The `apply` label approves exactly these files." if any(map(changes, records))
           else "No unit has changes, so there is nothing to apply."),
        *map(section, records)]) + "\n"
    if len(text) > 65000:  # GitHub refuses a longer comment. Apply reads only one comment.
        raise PlanError("The plans do not fit in one comment. Split this pull request.")
    return text


def reviewed(pr, approved_at, api):
    """The records in the newest plan comment, if it is the one that was there to approve."""
    comments, page = [], 1
    while True:
        batch = api(f"issues/{pr}/comments?per_page=100&page={page}")
        comments += [c for c in batch if c["user"]["login"] == BOT and c["body"].startswith(MARKER)]
        if len(batch) < 100:
            break
        page += 1
    if not comments:
        raise PlanError("There is no comment with saved plans.")
    latest = max(comments, key=lambda c: c["id"])
    if max(latest["created_at"], latest["updated_at"]) > approved_at:
        raise PlanError("The plan comment changed after the `apply` label was added. "
                        + apply_approval.AGAIN)
    body = latest["body"].replace("\r\n", "\n")
    try:
        records = json.loads(body.split("\n", 1)[0].removeprefix(MARKER).removesuffix(" -->"))
        if render(records).rstrip() != body.rstrip():
            raise ValueError
    except (ValueError, KeyError, TypeError, IndexError):
        raise PlanError("The plan comment does not match its own records.") from None
    return records


# The commands.

def save(root, unit, pr, commit, main_commit, plan_args):
    record = {"unit": unit, "pr": pr, "commit": commit, "main": main_commit, "id": uuid.uuid4().hex}
    key = key_of(record)
    with initialized(root, unit) as (terragrunt, temporary):
        download, plan = temporary / "download", temporary / "plan.tfplan"
        before = {**snapshot(root), **snapshot(download)}
        done = terragrunt("plan", "-input=false", "-lock=false", "-detailed-exitcode", f"-out={plan}",
                   *plan_args, ok=(0, 2))  # 2: there are changes.
        built = sorted(path for path, digest in {**snapshot(root), **snapshot(download)}.items()
                       if before.get(path) != digest)
        if built:
            raise PlanError("This plan built or changed files, so it would not work on a new runner. "
                            "Build them before planning: "
                            + ", ".join(code(Path(path).name) for path in built))
        record.update(describe(load(terragrunt, plan), hashlib.sha256(plan.read_bytes()).hexdigest()))
        if changes(record) != (done.returncode == 2):
            raise PlanError("OpenTofu and the list of changes disagree on whether there are any.")
        s3("put-object", key, "--body", str(plan), "--if-none-match", "*")
    return record


def unapprove(pr, api):
    try:
        api(f"issues/{pr}/labels/{apply_approval.LABEL}", method="DELETE")
    except urllib.error.HTTPError as error:
        if error.code != 404:  # 404: the label was not there.
            raise


def approved(event, merged_onto, api):
    """The reviewed record of each unit."""
    pr = event["pull_request"]
    records = reviewed(pr["number"], pr["updated_at"], api)
    if any((r["pr"], r["commit"], r["main"]) != (pr["number"], pr["head"]["sha"], merged_onto)
           for r in records):
        raise PlanError("The plan was made for another commit or an older `main`. Plan again.")
    return {record["unit"]: record for record in records}


def to_apply(units, event, merged_onto, api):
    """The units with changes, if the reviewed comment covers exactly the selected units."""
    records = approved(event, merged_onto, api)
    if records.keys() != {unit["id"] for unit in units}:
        raise PlanError("The plan comment does not list the units selected now. Plan again.")
    return [unit for unit in units if changes(records[unit["id"]])]


def apply(root, unit, event, merged_onto, api):
    pr = event["pull_request"]
    record = approved(event, merged_onto, api).get(unit)
    if record is None:
        raise PlanError(f"The plan comment has no plan for {unit}.")
    with initialized(root, unit) as (terragrunt, temporary):
        saved = temporary / "saved.tfplan"
        s3("get-object", key_of(record), str(saved))
        sha256 = hashlib.sha256(saved.read_bytes()).hexdigest()
        if sha256 != record["sha256"]:
            raise PlanError("The plan file does not have the reviewed checksum.")
        if {**record, **describe(load(terragrunt, saved), sha256)} != record:
            raise PlanError("The plan comment does not describe the plan file.")
        apply_approval.check(event, api(f"pulls/{pr['number']}"), merged_onto,
                             api("git/ref/heads/main")["object"]["sha"])
        terragrunt("apply", "-input=false", str(saved))


def main(argv=None, root=ROOT, api=apply_approval.api):
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("save", "apply"):
        command = commands.add_parser(name)
        command.add_argument("--unit", required=True, help="folder, from the repository root")
        if name == "save":
            command.add_argument("--record", required=True, type=Path, help="where to write it")
            command.add_argument("plan_args", nargs="*", help="after --, passed to plan")
    for name in ("comment", "pending"):
        commands.add_parser(name).add_argument("records", nargs="+", type=Path)
    commands.add_parser("to-apply").add_argument("--units-json", required=True, type=json.loads)
    commands.add_parser("unapprove").add_argument("--pr", type=int, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "comment":
            print(render([json.loads(path.read_text()) for path in args.records]), end="")
        elif args.command == "pending":
            records = [json.loads(path.read_text()) for path in args.records]
            if waiting := sorted(record["unit"] for record in records if changes(record)):
                raise PlanError("Review the plans, then add the `apply` label. Not applied: "
                                + ", ".join(waiting))
        elif args.command == "unapprove":
            unapprove(args.pr, api)
        else:
            event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
            pr = event["pull_request"]
            merged_onto = subprocess.check_output(
                ["git", "-C", str(root), "rev-parse", "HEAD^1"], text=True).strip()
            if args.command == "save":
                with declared_copy(root, args.unit) as copy:
                    record = save(copy, args.unit, pr["number"], pr["head"]["sha"], merged_onto,
                                  args.plan_args)
                args.record.write_text(json.dumps(record))
                print(section(record))
            elif args.command == "to-apply":
                print("units=" + json.dumps(to_apply(args.units_json, event, merged_onto, api)))
            else:
                apply(root, args.unit, event, merged_onto, api)
    except (PlanError, ValueError) as error:
        raise SystemExit(f"::error::{error}") from None


if __name__ == "__main__":
    main()
