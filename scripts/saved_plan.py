#!/usr/bin/env python3
"""Saved plans: plan a unit, list it for review, and apply only what was reviewed.

save:      plan a unit, upload the plan file and write its record.
comment:   print the pull request comment for the records.
unapprove: remove the `apply` label, because there is a new plan.
apply:     check the reviewed plan, plan again, compare, then apply the saved file.

Design: docs/designs/cicd/ADR/00007-pipeline-flow.md. Use: docs/designs/cicd/ARCH/terragrunt.md.
"""

import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import urllib.error
import uuid
import zipfile

import apply_approval

ROOT = Path(__file__).resolve().parents[1]
BUCKET = "tofu-plans-992382747916-us-east-1"
OVERRIDE = "expected-differences.json"
MARKER = "<!-- saved-plans "
BOT = "github-actions[bot]"
SHOWN = 50  # Changes listed per unit, not counting deletes, replacements and forgets.
MISSING = object()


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
def planned(root, unit, plan_args):
    """Plan the unit in a new download folder. Yields (terragrunt, plan file)."""
    binary = os.environ.get("TERRAGRUNT_BIN")
    command = [binary] if binary else [sys.executable, str(ROOT / "scripts/terragrunt.py")]
    with tempfile.TemporaryDirectory() as temporary:
        download = Path(temporary).resolve() / "download"
        plan = download.parent / "plan.tfplan"
        environment = {**os.environ, "TG_NON_INTERACTIVE": "true", "TG_NO_COLOR": "true",
                       "TG_DOWNLOAD_DIR": str(download)}

        def terragrunt(*arguments, **options):
            return run([*command, *arguments], cwd=root / unit, env=environment, **options)

        terragrunt("init", "-input=false")
        before = {**snapshot(root), **snapshot(download)}
        terragrunt("plan", "-input=false", "-detailed-exitcode", f"-out={plan}", *plan_args,
                   ok=(0, 2))  # 2: there are changes.
        built = sorted(path for path, digest in {**snapshot(root), **snapshot(download)}.items()
                       if before.get(path) != digest)
        if built:
            raise PlanError("This plan built or changed files, so it would not work on a new runner. "
                            "Build them before planning: "
                            + ", ".join(code(Path(path).name) for path in built))
        yield terragrunt, plan


def load(terragrunt, plan):
    """The plan as JSON and the parts of the file the JSON leaves out. Holds secrets: never print."""
    shown = terragrunt("show", "-json", str(plan), capture_output=True, text=True)
    with zipfile.ZipFile(plan) as archive:
        state = json.loads(archive.read("tfstate"))
        config = {name: archive.read(name) for name in archive.namelist()
                  if name.startswith("tfconfig/") or name == ".terraform.lock.hcl"}
    loaded = {"json": json.loads(shown.stdout), "config": config,
              "serial": state.get("serial", 0), "lineage": state.get("lineage", "")}
    if loaded["json"].get("errored"):
        raise PlanError("The plan has errors.")
    return loaded


# The override file.

def read_overrides(root, unit):
    """{("resource" or "output", name): (attributes, reason)}"""
    path = root / unit / OVERRIDE
    if not path.exists():
        return {}
    try:
        entries = {}
        for entry in json.loads(path.read_text())["differs"]:
            kind = "output" if "output" in entry else "resource"
            wanted = {"output", "reason"} if kind == "output" else {"address", "attributes", "reason"}
            name = entry["output" if kind == "output" else "address"]
            attributes = entry.get("attributes", [])
            if (set(entry) != wanted or not entry["reason"].strip() or (kind, name) in entries
                    or not isinstance(name, str) or not isinstance(attributes, list)
                    or (kind == "resource" and not attributes)
                    or not all(isinstance(item, str) and item for item in attributes)):
                raise ValueError
            entries[kind, name] = (attributes, entry["reason"])
        return entries
    except (ValueError, KeyError, TypeError, AttributeError):
        raise PlanError(f"{unit}/{OVERRIDE} is not in the expected form: "
                        '{"differs": [{"address": ..., "attributes": [...], "reason": ...}, '
                        '{"output": ..., "reason": ...}]}, each name once.') from None


def unmatched(overrides, plan):
    resources = {change["address"]: change["change"] for change in plan.get("resource_changes", [])}
    found = []
    for (kind, name), (attributes, _) in overrides.items():
        if kind == "output":
            if name not in plan.get("output_changes", {}):
                found.append(f"output {name}")
        elif name not in resources:
            found.append(name)
        else:
            for attribute in attributes:
                holders = [resources[name].get(side) for side in ("before", "after", "after_unknown")]
                for part in attribute.split("."):
                    holders = [holder[part] if isinstance(holder, dict) else holder[int(part)]
                               for holder in holders
                               if (isinstance(holder, dict) and part in holder)
                               or (isinstance(holder, list) and part.isdigit() and int(part) < len(holder))]
                if not holders:
                    found.append(f"{name} {attribute}")
    return found


# Comparing.

def sensitive_paths(mask, path=()):
    if mask is True:
        return {path}
    items = mask.items() if isinstance(mask, dict) else enumerate(mask) if isinstance(mask, list) else ()
    return set().union(*(sensitive_paths(value, (*path, str(key))) for key, value in items))


def differing(old, new, sensitive, path=()):
    """Paths whose values differ. Never goes below a sensitive value, whose keys may be secret."""
    # As JSON text, so that true, 1 and 1.0 stay different.
    if old is MISSING or new is MISSING:
        return [] if old is new else [path]
    if json.dumps(old, sort_keys=True) == json.dumps(new, sort_keys=True):
        return []
    if path not in sensitive:
        if isinstance(old, dict) and isinstance(new, dict):
            return [found for key in sorted(set(old) | set(new)) for found in
                    differing(old.get(key, MISSING), new.get(key, MISSING), sensitive, (*path, key))]
        if isinstance(old, list) and isinstance(new, list) and len(old) == len(new):
            return [found for index, (a, b) in enumerate(zip(old, new))
                    for found in differing(a, b, sensitive, (*path, str(index)))]
    return [path]


def change_differences(old, new, attributes):
    """What differs between two changes of one resource or output. Names only, never values."""
    found = [name for name in ("actions", "importing", "replace_paths")
             if old.get(name) != new.get(name)]
    masks = {side: [sensitive_paths(change.get(side + "_sensitive", False)) for change in (old, new)]
             for side in ("before", "after")}
    sensitive = set().union(*masks["before"], *masks["after"])
    paths = set()
    for side in ("before", "after", "after_unknown"):
        paths.update(differing(old.get(side), new.get(side), sensitive))
    for path in sorted(paths):
        name = ".".join(path)
        if not any(name == allowed or name.startswith(allowed + ".") for allowed in attributes):
            found.append(name or "value")
    # Checked apart from the values, so that listing an attribute never hides this.
    if any(first != second for first, second in masks.values()):
        found.append("what is sensitive")
    return found


def changed_resources(plan):
    return {(entry["address"], entry.get("deposed", "")): entry
            for entry in plan.get("resource_changes", [])
            if entry["change"]["actions"] != ["no-op"] or entry.get("previous_address")
            or entry["change"].get("importing")}


def compare(saved, fresh, overrides):
    """Why the two plans are not the same change. An empty list means they are."""
    found = []
    if (saved["serial"], saved["lineage"]) != (fresh["serial"], fresh["lineage"]):
        found.append("The state has changed since the plan was made.")
    if saved["config"] != fresh["config"]:
        found.append("The configuration in the saved plan is not the one in this checkout.")
    old, new = saved["json"], fresh["json"]
    secret = {name for name, variable in
              old.get("configuration", {}).get("root_module", {}).get("variables", {}).items()
              if variable.get("sensitive")}
    # A sensitive variable is usually a short-lived credential, which is not a change.
    for name in sorted(set(old.get("variables", {})) | set(new.get("variables", {}))):
        if name not in secret and old.get("variables", {}).get(name) != new.get("variables", {}).get(name):
            found.append(f"Variable {code(name)} differs.")

    resources = changed_resources(old), changed_resources(new)
    for key in sorted(set(resources[0]) | set(resources[1])):
        first, second = (side.get(key) for side in resources)
        name = code(key[0])
        if first is None or second is None:
            found.append(f"{name} is only in the {'new' if first is None else 'reviewed'} plan.")
            continue
        differences = [field for field in ("previous_address", "mode", "type", "provider_name")
                       if first.get(field) != second.get(field)]
        differences += change_differences(first["change"], second["change"],
                                          overrides.get(("resource", key[0]), ([], ""))[0])
        if differences:
            found.append(f"{name} differs in {', '.join(map(code, differences))}.")

    outputs = [{name: change for name, change in plan.get("output_changes", {}).items()
                if change["actions"] != ["no-op"]} for plan in (old, new)]
    for name in sorted(set(outputs[0]) | set(outputs[1])):
        first, second = (side.get(name) for side in outputs)
        if first is None or second is None:
            found.append(f"Output {code(name)} changes only in the "
                         f"{'new' if first is None else 'reviewed'} plan.")
            continue
        if ("output", name) in overrides:
            first, second = ({key: value for key, value in change.items()
                              if key not in ("before", "after", "after_unknown")}
                             for change in (first, second))
        if change_differences(first, second, []):
            found.append(f"Output {code(name)} differs.")
    return found


# The record and the comment.

def code(text):
    """Untrusted text as inline code, which GitHub does not treat as Markdown, HTML or a mention."""
    return "`" + "".join(c if c.isprintable() and c != "`" else f"\\u{ord(c):04x}"
                         for c in str(text)) + "`"


def change_lines(plan):
    """[label, name, moved from] for each change, deletes, replacements and forgets first."""
    lines = []
    for entry in changed_resources(plan).values():
        actions = entry["change"]["actions"]
        if {"create", "delete"} <= set(actions):
            labels = ["REPLACE"]
        else:
            labels = [a.upper() if a in ("delete", "forget") else a for a in actions if a != "no-op"]
        if entry["change"].get("importing"):
            labels.append("import")
        if entry.get("previous_address"):
            labels.append("move")
        if entry.get("deposed"):
            labels.append("deposed object")
        lines.append([", ".join(labels), entry["address"], entry.get("previous_address", "")])
    for name, change in plan.get("output_changes", {}).items():
        if change["actions"] != ["no-op"]:
            lines.append([f"output {', '.join(change['actions'])}", name, ""])
    return sorted(lines, key=lambda line: (not destroys(line), line[1]))


def destroys(line):
    return any(word in line[0] for word in ("DELETE", "REPLACE", "FORGET"))


def describe(loaded, sha256, overrides):
    """Everything in a record that comes from the plan file itself."""
    lines = change_lines(loaded["json"])
    kept = sum(map(destroys, lines)) + SHOWN
    return {"sha256": sha256, "serial": loaded["serial"], "lineage": loaded["lineage"],
            "lines": lines[:kept], "hidden": max(0, len(lines) - kept),
            "allowed": [[name, attributes, reason]
                        for (_, name), (attributes, reason) in sorted(overrides.items())],
            "unmatched": unmatched(overrides, loaded["json"])}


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
    for name, attributes, reason in record["allowed"]:
        what = ", ".join(map(code, attributes)) if attributes else "(output)"
        text.append(f"\nMay differ when planned again: {code(name)} {what}. Reason: {code(reason)}")
    for entry in record["unmatched"]:
        text.append(f"\n**Warning:** {code(OVERRIDE)} lists {code(entry)}, which matches nothing.")
    return "\n".join(text)


def render(records):
    """The comment. The first line carries the records, and the rest is made from them alone."""
    records = sorted(records, key=lambda record: record["unit"])
    if not records or len({(r["pr"], r["commit"], r["main"]) for r in records}) != 1 \
            or len({r["unit"] for r in records}) != len(records):
        raise PlanError("A comment lists one plan for each unit, of one commit and one `main`.")
    data = json.dumps(records, sort_keys=True, separators=(",", ":"))
    data = data.replace("<", "\\u003c").replace(">", "\\u003e")
    body = "\n\n".join([
        f"{MARKER}{data} -->\n## Saved plans",
        f"Commit {code(records[0]['commit'])} on `main` {code(records[0]['main'])}. "
        "The `apply` label approves exactly these files.",
        *map(section, records)]) + "\n"
    if len(body) > 65000:
        raise PlanError("The plans are too long for one comment. Split the pull request.")
    return body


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
    overrides = read_overrides(root, unit)
    record = {"unit": unit, "pr": pr, "commit": commit, "main": main_commit, "id": uuid.uuid4().hex}
    key = key_of(record)
    with planned(root, unit, ["-lock=false", *plan_args]) as (terragrunt, plan):
        loaded = load(terragrunt, plan)
        record.update(describe(loaded, hashlib.sha256(plan.read_bytes()).hexdigest(), overrides))
        s3("put-object", key, "--body", str(plan), "--if-none-match", "*")
    return record


def unapprove(pr, api):
    try:
        api(f"issues/{pr}/labels/{apply_approval.LABEL}", method="DELETE")
    except urllib.error.HTTPError as error:
        if error.code != 404:  # 404: the label was not there.
            raise


def apply(root, unit, event, merged_onto, api, plan_args):
    pr = event["pull_request"]

    def approved():
        apply_approval.check(event, api(f"pulls/{pr['number']}"), merged_onto,
                             api("git/ref/heads/main")["object"]["sha"])

    approved()
    records = reviewed(pr["number"], pr["updated_at"], api)
    record = next((r for r in records if r.get("unit") == unit), None)
    if record is None:
        raise PlanError(f"The plan comment has no plan for {unit}.")
    if (record["pr"], record["commit"], record["main"]) != (pr["number"], pr["head"]["sha"], merged_onto):
        raise PlanError("The plan was made for another commit or an older `main`. Plan again.")
    overrides = read_overrides(root, unit)
    with tempfile.TemporaryDirectory() as temporary:
        saved_file = Path(temporary).resolve() / "saved.tfplan"
        s3("get-object", key_of(record), str(saved_file))
        sha256 = hashlib.sha256(saved_file.read_bytes()).hexdigest()
        if sha256 != record["sha256"]:
            raise PlanError("The plan file does not have the reviewed checksum.")
        with planned(root, unit, plan_args) as (terragrunt, fresh_file):
            saved = load(terragrunt, saved_file)
            if {**record, **describe(saved, sha256, overrides)} != record:
                raise PlanError("The plan comment does not describe the plan file.")
            fresh = load(terragrunt, fresh_file)
            for entry in unmatched(overrides, fresh["json"]):
                print(f"::warning::{OVERRIDE} lists {code(entry)}, which matches nothing.")
            differences = compare(saved, fresh, overrides)
            if differences:
                new = {**record, "id": uuid.uuid4().hex,
                       **describe(fresh, hashlib.sha256(fresh_file.read_bytes()).hexdigest(), overrides)}
                report = "\n".join(["## Planning again gave a different result", "",
                                    *(f"- {line}" for line in differences), "",
                                    "The new plan, which was not saved:", "", section(new), ""])
                if os.environ.get("GITHUB_STEP_SUMMARY"):
                    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
                        summary.write(report)
                print(report)
                raise PlanError("Nothing was applied. Plan again, then add the `apply` label again.")
            approved()  # Planning takes a while.
            if not record["lines"]:
                print("The plan has no changes, so there is nothing to apply.")
                return
            terragrunt("apply", "-input=false", str(saved_file))


def main(argv=None, root=ROOT, api=apply_approval.api):
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("save", "apply"):
        command = commands.add_parser(name)
        command.add_argument("--unit", required=True, help="folder, from the repository root")
        if name == "save":
            command.add_argument("--record", required=True, type=Path, help="where to write it")
        command.add_argument("plan_args", nargs="*", help="after --, passed to plan")
    commands.add_parser("comment").add_argument("records", nargs="+", type=Path)
    commands.add_parser("unapprove").add_argument("--pr", type=int, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "comment":
            print(render([json.loads(path.read_text()) for path in args.records]), end="")
        elif args.command == "unapprove":
            unapprove(args.pr, api)
        else:
            event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
            pr = event["pull_request"]
            merged_onto = subprocess.check_output(
                ["git", "-C", str(root), "rev-parse", "HEAD^1"], text=True).strip()
            if args.command == "save":
                record = save(root, args.unit, pr["number"], pr["head"]["sha"], merged_onto,
                              args.plan_args)
                args.record.write_text(json.dumps(record))
                print(section(record))
            else:
                apply(root, args.unit, event, merged_onto, api, args.plan_args)
    except (PlanError, ValueError) as error:
        raise SystemExit(f"::error::{error}") from None


if __name__ == "__main__":
    main()
