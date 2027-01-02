"""Verify adoption of existing free-tier projects in the protected workflow."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import urllib.request

ORG = "wyoevncfldummiilqdpd"
REGION = "us-east-1"
# Unit IDs, physical project names, and secret names predate the environment aliases.
PROJECTS = {
    "llm-chat": ("production", "mbodjqdemlvzhbjzzjhv", "SUPABASE_LLM_CHAT_DB_PASSWORD"),
    "backstage": ("sandbox", "bsgsghhqcveikeciqbgl", "SUPABASE_BACKSTAGE_DB_PASSWORD"),
}
RESOURCES = {"supabase_project.app", "supabase_settings.database"}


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


def check_project(app):
    environment, ref, _ = PROJECTS[app]
    if api("organizations/" + ORG)["plan"] != "free":
        raise ValueError("Only the approved free organization is allowed")
    project = api("projects/" + ref)
    if (
        project.get("ref") != ref
        or project.get("organization_slug", project.get("organization_id")) != ORG
        or project.get("name") != "homelab-" + app
        or project.get("region") != REGION
        or project.get("status") != "ACTIVE_HEALTHY"
    ):
        raise ValueError(f"{environment}: existing project identity or health mismatch")


def guard(plan, app):
    environment, ref, _ = PROJECTS[app]
    if (
        plan.get("errored")
        or plan.get("complete") is False
        or plan.get("deferred_changes")
        or plan.get("resource_drift")
    ):
        raise ValueError(f"{environment}: incomplete plan or state drift")
    resources = plan["resource_changes"]
    if (
        len(resources) != len(RESOURCES)
        or {r["address"] for r in resources} != RESOURCES
    ):
        raise ValueError(f"{environment}: unexpected managed resources")
    changes = {}
    for resource in resources:
        change = resource["change"]
        if (
            change["actions"] != ["no-op"]
            or change.get("importing")
            or resource.get("previous_address")
            or change["before"] != change["after"]
        ):
            raise ValueError(
                f"{environment}: expected no changes to {resource['address']}"
            )
        changes[resource["address"]] = change["after"]
    project = changes["supabase_project.app"]
    settings = changes["supabase_settings.database"]
    if (
        project["id"] != ref
        or project["name"] != "homelab-" + app
        or project["region"] != REGION
        or project["organization_id"] != ORG
        or project.get("instance_size") not in (None, "nano")
        or project.get("database_password") is not None
        or project["database_password_wo_version"] != 1
        or settings["project_ref"] != ref
        or settings["ssl_enforcement"] is not True
    ):
        raise ValueError(
            f"{environment}: project identity, password version, tier or TLS mismatch"
        )
    output = plan.get("output_changes", {}).get("project_ref", {})
    if (
        output.get("actions") != ["no-op"]
        or output.get("before") != ref
        or output.get("after") != ref
    ):
        raise ValueError(f"{environment}: expected the existing project_ref output")
    if any(
        change["actions"] != ["no-op"]
        for change in plan.get("output_changes", {}).values()
    ):
        raise ValueError(f"{environment}: unexpected state output changes")
    print(
        f"{environment}: verified the existing project and TLS with a no-op plan",
        flush=True,
    )


def execute(unit):
    app = unit["id"].removeprefix("supabase-")
    if app not in PROJECTS:
        raise ValueError("Unknown Supabase unit")
    environment, _, password_var = PROJECTS[app]
    root = f"live/supabase/{app}"
    var_file = f"config/environments/supabase/{app}.tfvars"
    if (
        unit["id"] != "supabase-" + app
        or unit["environment"] != environment
        or unit["path"] != root
        or unit["var_file"] != var_file
        or unit["region"] != REGION
    ):
        raise ValueError("Supabase deploy unit does not match its existing state root")

    password_vars = {project[2] for project in PROJECTS.values()}
    env = {
        name: value for name, value in os.environ.items() if name not in password_vars
    }
    env["TF_VAR_database_password"] = os.environ[password_var]

    def tofu(*args, **kwargs):
        return subprocess.run(["tofu", *args], cwd=root, env=env, check=True, **kwargs)

    check_project(app)
    tofu("init", "-input=false", "-lockfile=readonly")
    tofu("validate")
    with tempfile.TemporaryDirectory() as directory:
        saved = str(Path(directory) / "plan")
        tofu(
            "plan",
            "-input=false",
            "-lock-timeout=60s",
            "-var-file=../../../" + var_file,
            "-out=" + saved,
            stdout=subprocess.DEVNULL,
        )
        guard(
            json.loads(tofu("show", "-json", saved, stdout=subprocess.PIPE).stdout), app
        )


if __name__ == "__main__":
    if (
        sys.argv[1:] not in (["plan"], ["apply"])
        or os.environ.get("GITHUB_ACTIONS") != "true"
    ):
        raise SystemExit("Use the protected workflow")
    # Both workflow modes verify. The apply gate repeats the plan after approval
    # so this adoption never applies a saved plan or modifies project resources.
    for unit in json.loads(os.environ["UNITS_JSON"]):
        if unit["cloud"] == "supabase":
            execute(unit)
