"""Select expensive checks from the full PR diff, including deleted paths."""

import fnmatch
import importlib.util
import json
import os
import re
import subprocess
from pathlib import Path

SCOPES = {
    "checkov": ["**/*.tf", "**/*.tf.json", ".checkov.yaml"],
    "tflint": ["**/*.tf", "**/*.tf.json", ".tflint.hcl"],
    "trivy": [
        "**/*.tf",
        "**/*.tf.json",
        "**/*.yaml",
        "**/*.yml",
        "**/Dockerfile*",
        "**/uv.lock",
        "**/pyproject.toml",
        "**/requirements*.txt",
        "**/requirements*.in",
        "**/go.mod",
        "**/go.sum",
        "**/package-lock.json",
        ".trivyignore",
        ".trivyignore.yaml",
    ],
    "localstack": [
        "mocks/localstack/**",
        "scripts/localstack.sh",
        "apps/ecr/court-booker/**",
        "apps/lambda/python/3.14/court-booker/**",
        "apps/lambda/python/3.14/swim-calendar/**",
    ],
}


ROOT = Path(__file__).resolve().parents[1]
SCOPES.update(
    {
        k: v
        for k, v in json.loads((ROOT / "config/ci-selection.json").read_text()).items()
        if v
    }
)
# Shared runner and selection changes invalidate every suite. Dependencies for
# application suites are explicit, including packaging helpers and lockfiles.
# A package in apps/lambda/python/<python>/<app>: its Python, the tfvars variable that
# names a zip, and its releases. A release is a folder in lambda-releases, named after
# its functions, and the tfvars file that names the zip. lambda-package.yml runs one
# job for each package selected here.
PACKAGES = {
    "court-booker-alerter": ("3.12", "alerter_zip_key", {
        "court-booker-alerter": "court-booker",
        "court-booker-api-alerter": "court-booker-api",
    }),
    "iracing-calendar": ("3.14", "release_zip_key", {"iracing-calendar": "iracing-calendar"}),
    "squash-calendar": ("3.14", "release_zip_key", {"squash-calendar": "squash-calendar"}),
    "swim-calendar": ("3.14", "release_zip_key", {
        "swim-calendar": "swim-calendar",
        "paul-reynolds-swim-calendar": "paul-reynolds-swim-calendar",
    }),
    "zwift-calendar": ("3.14", "release_zip_key", {"zwift-calendar": "zwift-calendar"}),
}
APPLICATIONS = {
    "court-booker": [
        "apps/lambda/python/3.14/court-booker/**",
        "apps/ecr/court-booker/bookings.yaml",
        "scripts/lambda-package*.sh",
        "apps/platform/ci_runner/arm-package/**",
    ],
    **{
        app: [f"apps/lambda/python/{python}/{app}/**", "scripts/lambda-build.py"]
        for app, (python, _, _) in PACKAGES.items()
    },
}
SHARED = [
    ".github/actions/**",
    "scripts/ci-relevant-changes.py",
    "config/ci-selection.json",
    "config/ci-python-pins.txt",
    ".github/workflows/ci-validation.yml",
    "apps/containers/ci-runner/**",
    "scripts/cache*.py",
    "scripts/dependency_cache.py",
    "scripts/tests/test_dependency_cache.py",
    "scripts/build_cache.py",
    "scripts/build-cache-flags.sh",
    "scripts/tests/test_ci_relevant_changes.py",
]


def matches(paths, patterns):
    return any(
        fnmatch.fnmatchcase(path, pattern)
        or (pattern.startswith("**/") and fnmatch.fnmatchcase(path, pattern[3:]))
        for path in paths
        for pattern in patterns
    )


def relevant(scope, paths):
    return matches(paths, SCOPES[scope] + SHARED + [f".github/workflows/{scope}.yml"])


def changed_paths(event, event_name):
    if event_name in ("workflow_dispatch", "workflow_call"):
        return None
    if event_name == "pull_request":
        pr = event["pull_request"]
        revision = [f"{pr['base']['sha']}...{pr['head']['sha']}"]
    elif event_name == "push":
        before, after = event["before"], event["after"]
        if before == "0" * 40:
            # A newly created branch has no before tree. Select everything.
            return None
        revision = [before, after]
    else:
        raise ValueError("Unsupported selection event: " + event_name)
    return (
        subprocess.check_output(
            [
                "git",
                "diff",
                "--name-only",
                "--no-renames",
                "-z",
                *revision,
                "--",
            ],
            cwd=ROOT,
        )
        .decode()
        .rstrip("\0")
        .split("\0")
    )


def terraform_directories(paths, units):
    tracked = (
        subprocess.check_output(
            ["git", "ls-files", "-z", "*.tf", "*.tf.json"], cwd=ROOT
        )
        .decode()
        .split("\0")
    )
    files = [ROOT / p for p in tracked if p and (ROOT / p).is_file()]
    directories = {p.parent.relative_to(ROOT).as_posix() for p in files}
    if paths is None or matches(
        paths,
        SHARED
        + [
            ".checkov.yaml",
            ".tflint.hcl",
            ".github/workflows/checkov.yml",
            ".github/workflows/tflint.yml",
        ],
    ):
        return sorted(directories)
    affected = {
        Path(p).parent.as_posix() for p in paths if p.endswith((".tf", ".tf.json"))
    }
    affected.update(u["path"] for u in units)
    # Resolve local module sources and transitively include consumers. Deleted
    # module paths still reach this graph through the consuming source string.
    dependencies = {}
    for file in files:
        parent = file.parent.relative_to(ROOT).as_posix()
        for source in re.findall(r'\bsource\s*=\s*"(\.[^"]+)"', file.read_text()):
            module = (file.parent / source).resolve().relative_to(ROOT).as_posix()
            dependencies.setdefault(parent, set()).add(module)
    while True:
        expanded = affected | {
            parent for parent, modules in dependencies.items() if modules & affected
        }
        if expanded == affected:
            break
        affected = expanded
    return sorted(directories & affected)


def ecr_images(paths):
    """Images under apps/ecr/<name>/Dockerfile that ecr-push must rebuild.

    Every image on manual/first-push selection or when ecr-push.yml changes;
    otherwise only images with a changed path under their directory. SHARED is
    deliberately excluded so CI plumbing changes do not push images.
    """
    names = sorted(
        p.parent.name for p in (ROOT / "apps/ecr").glob("*/Dockerfile") if p.is_file()
    )
    if paths is None or ".github/workflows/ecr-push.yml" in paths:
        return names
    return [n for n in names if any(p.startswith(f"apps/ecr/{n}/") for p in paths)]


def sdk_required(paths):
    """Whether spec or generator changes require a stable SDK publication."""
    return paths is None or any(
        p.startswith(("sdk/targets/", "scripts/sdk-"))
        or (p.startswith("specs/") and p.endswith("openapi.yaml"))
        for p in paths
    )


def load_script(name):
    spec = importlib.util.spec_from_file_location(
        name.replace("-", "_"), ROOT / f"scripts/{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def held_states(event, paths, lock=None):
    """States this pull request has applied, from the apply lock.

    If the lock cannot be read, only a pull request that never touched a state
    goes on. History counts, so a full revert is not mistaken for one.
    """
    lock = lock or load_script("apply_lock")
    pr = event["pull_request"]
    try:
        row = lock.read()
    except lock.LockError as error:
        history = subprocess.check_output(
            ["git", "log", "--format=", "--name-only", "--no-renames",
             f"{pr['base']['sha']}..{pr['head']['sha']}", "--"],
            cwd=ROOT, text=True,
        ).split()
        deploy = load_script("deploy-units")
        if deploy.select_units(paths + history, deploy.load_units()):
            raise SystemExit(f"::error::{error}") from None
        print("::warning::Could not read the apply lock. No state is touched here.")
        return []
    if row is None or row["holder"] != f"pr/{pr['number']}":
        return []
    return row["states"]


def selection(paths, held=()):
    deploy = load_script("deploy-units")
    units = deploy.ordered(deploy.load_units())
    unknown = set(held) - {u["id"] for u in units}
    if unknown:
        raise ValueError(
            "The apply lock lists states missing from deploy-units.json: "
            + ", ".join(sorted(unknown))
        )
    changed = (
        [u for u in units if u["ci"]]
        if paths is None
        else deploy.select_units(paths, units)
    )
    # Applied states are planned until the lock is freed, even if the pull
    # request no longer changes them. CI cannot plan the ones it never applies.
    for unit in units:
        if unit["id"] in held and not unit["ci"]:
            print("::warning::Applied by hand and not planned by CI: " + unit["id"])
    selected = [u for u in units if u in changed or (u["ci"] and u["id"] in held)]
    for unit in selected:
        if unit["cloud"] != "aws" and (unit["cloud"], unit["id"]) not in {
            ("supabase", "supabase-backstage"),
            ("supabase", "supabase-llm-chat"),
            ("github", "github-aws-account-infra"),
            ("proxmox", "proxmox-homelab"),
            ("talos", "talos-homelab"),
            ("kubernetes", "kubernetes-homelab"),
        }:
            raise ValueError("No deployment gate for selected unit: " + unit["id"])
    checks = [name for name in SCOPES if paths is None or relevant(name, paths)]
    apps = [
        name
        for name, patterns in APPLICATIONS.items()
        if paths is None
        or matches(paths, patterns + SHARED + [".github/workflows/lambda-package.yml"])
    ]
    for suite, prefix in [
        ("homelab-config-tests", "config-"),
        ("homelab-apps-tests", "apps-"),
        ("offline-validation", "validation-"),
    ]:
        children = [name for name in SCOPES if name.startswith(prefix)]
        # A suite-wide dependency must run actual jobs, even when another changed
        # path already selects one child. Unmapped suite inputs conservatively
        # invalidate every child rather than yielding an entirely skipped suite.
        # The suite's own workflow file is suite-wide even though broad child
        # globs such as .github/** also match it.
        suite_wide = (
            paths is None or f".github/workflows/{suite}.yml" in paths
        ) or any(
            relevant(suite, [path])
            and not any(relevant(child, [path]) for child in children)
            for path in paths
        )
        if suite_wide:
            checks.extend(child for child in children if child not in checks)
        if any(k.startswith(prefix) for k in checks) and suite not in checks:
            checks.append(suite)
    directories = terraform_directories(paths, selected)
    if not directories:
        checks = [k for k in checks if k not in ("checkov", "tflint")]
    return {
        "terraform_dirs": directories,
        "suite": deploy.acceptance_suite(paths or [], selected),
        "storage": str(deploy.storage_checks_required(paths or [], selected)).lower(),
        "checks": checks,
        "applications": apps,
        "packages": [{"app": app, "python": PACKAGES[app][0]} for app in apps if app in PACKAGES],
        "units": selected,
        "aws_units": [u for u in selected if u["cloud"] == "aws"],
        "images": ecr_images(paths),
        "sdk_required": str(sdk_required(paths)).lower(),
        # Every change to an applied state was reverted.
        "undo": str(bool(held) and not changed).lower(),
    }


def main():
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    print("event:", json.dumps(event))
    paths = changed_paths(event, os.environ["GITHUB_EVENT_NAME"])
    print("paths: ")
    print(paths)
    held = []
    # Only the OpenTofu workflows read the lock. The others have no AWS access.
    if os.environ.get("APPLY_LOCK") == "read":
        held = held_states(event, paths)
    values = selection(paths, held)
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        output.writelines(
            key
            + "="
            + (
                value
                if isinstance(value, str)
                else json.dumps(value, separators=(",", ":"))
            )
            + "\n"
            for key, value in values.items()
        )
    print(json.dumps(values, indent=2))


if __name__ == "__main__":
    main()
