"""Run isolated free-tier project plans in the protected prod environment."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import urllib.request

ORG = "wyoevncfldummiilqdpd"
APPS = {"backstage", "llm-chat"}


def api(path):
    request = urllib.request.Request(
        "https://api.supabase.com/v1/" + path,
        headers={
            "Authorization": "Bearer " + os.environ["SUPABASE_ACCESS_TOKEN"],
            "User-Agent": "homelab-portal",
        },
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.load(response)


def check_free(app):
    if api("organizations/" + ORG)["plan"] != "free":
        raise ValueError("Only the approved free organization is allowed")
    projects = api("projects")
    if len(projects) >= 2 and not any(
        p["organization_id"] == ORG and p["name"] == "homelab-" + app for p in projects
    ):
        raise ValueError("No free slot verified")


def guard(plan, app):
    if (
        plan.get("errored")
        or plan.get("complete") is False
        or plan.get("deferred_changes")
    ):
        raise ValueError("Incomplete plan")
    changes = {item["address"]: item["change"] for item in plan["resource_changes"]}
    if set(changes) != {"supabase_project.app", "supabase_settings.database"}:
        raise ValueError("Unexpected managed resources")
    for address, change in changes.items():
        if change["actions"] not in (["no-op"], ["create"], ["update"]):
            raise ValueError("Replacement and deletion are prohibited")
        print(app, address, change["actions"], flush=True)
    project = changes["supabase_project.app"]["after"]
    if (
        project["name"] != "homelab-" + app
        or project["region"] != "us-east-1"
        or project["organization_id"] != ORG
        or project.get("instance_size") not in (None, "nano")
        or project.get("database_password")
        or changes["supabase_settings.database"]["after"]["ssl_enforcement"] is not True
    ):
        raise ValueError("Project identity, tier or TLS mismatch")


def execute(mode, unit):
    app = unit["id"].removeprefix("supabase-")
    if app not in APPS or unit["path"] != "live/supabase/" + app:
        raise ValueError("Unknown Supabase unit")
    root = Path(unit["path"])
    env = os.environ.copy()
    for candidate in APPS:
        secret = env.pop(
            "SUPABASE_" + candidate.upper().replace("-", "_") + "_DB_PASSWORD"
        )
        if candidate == app:
            env["TF_VAR_database_password"] = secret

    def tofu(*args, **kwargs):
        return subprocess.run(["tofu", *args], cwd=root, env=env, check=True, **kwargs)

    check_free(app)
    tofu("init", "-input=false", "-lockfile=readonly")
    tofu("validate")
    args = [
        "plan",
        "-input=false",
        "-lock-timeout=60s",
        "-var-file=../../../config/environments/supabase/" + app + ".tfvars",
    ]
    with tempfile.TemporaryDirectory() as directory:
        saved = directory + "/plan"
        tofu(*args, "-out=" + saved, stdout=subprocess.DEVNULL)
        guard(
            json.loads(tofu("show", "-json", saved, stdout=subprocess.PIPE).stdout), app
        )
        if mode == "apply":
            check_free(app)
            tofu("apply", "-input=false", "-lock-timeout=60s", saved)
            tofu(*args, "-detailed-exitcode", stdout=subprocess.DEVNULL)


if __name__ == "__main__":
    mode = sys.argv[1]
    if mode not in ("plan", "apply") or os.environ.get("GITHUB_ACTIONS") != "true":
        raise SystemExit("Use the protected workflow")
    for unit in json.loads(os.environ["UNITS_JSON"]):
        if unit["cloud"] == "supabase":
            execute(mode, unit)
