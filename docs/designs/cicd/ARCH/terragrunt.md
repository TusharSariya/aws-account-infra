# Architecture: Terragrunt

Status: describes what is in the repository. `squash-calendar` is described in Terragrunt, but
today's workflow still deploys it with plain OpenTofu until #610. The design is
[ADR 00009](../ADR/00009-opentofu-layout.md).

## Parts

| Part | Where |
| --- | --- |
| Version, for CI and laptops | `.terragrunt-version` |
| Download checksums | `config/terragrunt.sha256` |
| Install and run | `scripts/terragrunt.py`, `.github/actions/setup-terragrunt` |
| Shared backend settings | `live/root.hcl` |
| Test unit, owns nothing, never applied | `live/aws/staging/terragrunt-test` |
| Workflow that plans the units | `.github/workflows/units.yml`, `units-check.yml`, `scripts/unit_planner.py` |
| Tests, CI plan and saved plan check (not a required check) | `scripts/tests/test_terragrunt.py`, `scripts/plan_storage_check.py`, `.github/workflows/terragrunt.yml` |

From a unit folder, with OpenTofu 1.11.5 installed:

```bash
AWS_PROFILE=admin ../../../../scripts/terragrunt.py plan -lock=false
```

To change the version, edit `.terragrunt-version` and replace `config/terragrunt.sha256` with
the matching lines of the release's `SHA256SUMS`.

## The units workflow

It plans the changed Terragrunt units. It applies nothing yet (#610).

```mermaid
flowchart TD
    PR[Pull request] --> C["units-check: does it change a file in the path filter?"]
    PR -- "GitHub's path filter" --> P["units, planner: changed units and their stages"]
    C -- no --> S[units-gate status]
    P --> U["plan: a new runner for each unit"]
    U --> R["report: one comment with every plan"]
    R --> S
```

- **Selection** is Terragrunt's `...[main...merge commit]`: the changed units and those that
  depend on them. A unit's stage comes after the stages of the selected units it depends on.
- **Units in `deploy-units.json`** belong to `tofu-plan` and `tofu-apply`. Describing one in
  Terragrunt as well is an error, except for those in `NOT_YET` in `scripts/unit_planner.py`.
- The planner also stops when a pull request changes units of both workflows, when a unit's
  folder was removed, or when a declared file is not in the path filter of `units.yml`.
- **Each plan** is made by `saved_plan.py save`, in a copy with only the
  [declared files](#declared-files). The record of each plan goes to the report job as a workflow
  artifact. The plan file never does.

What the `units-gate` status does. It is not a required check yet:

| Case | Status |
| --- | --- |
| No file in the path filter changed | Success, from `units-check` |
| No unit selected, or every plan worked | Success, from `units`. Plans with changes pass too, until #610 applies them |
| The planner, a plan or the comment failed | Failure |
| `units` did not start, or was cancelled | None, which blocks once it is required |
| Dependabot | The same as any branch here |
| A fork | None. Its jobs do not run. Push the branch to this repository |
| More than 3,000 files, where GitHub's filter stops looking | `units-check` starts `units` itself |

## A unit

| File | Holds |
| --- | --- |
| `terragrunt.hcl` | `include "root"`, and its variable files |
| `state.hcl` | `locals { key = "..." }`, the state key. Without it the unit fails |

## Describing an existing unit

Copy `terragrunt.hcl` and `state.hcl` from
`live/aws/staging/workloads/lambda/python/squash-calendar`, next to the existing files.

1. `state.hcl`: the key from `backend.tf`.
2. Declare each file the unit uses outside its folder: var files with `mark_as_read`, module
   folders with `mark_glob_as_read`. App code and builders are not inputs: the tfvars name the zip.
3. Keep `source` from the repository root, so that relative module paths work. Keep
   `exclude_from_copy = ["**/backend.tf"]` while `backend.tf` exists, or the plan fails with a
   duplicate backend.
4. Plan with `tofu` and with Terragrunt, both with `-lock=false`. Both must show no changes.

Adding the files selects the unit in today's CI, so the pull request needs the `apply` label.

When the unit leaves `deploy-units.json` (#610), change the tests that look it up there:
`scripts/tests/test_deploy_units.py`, `test_lambda_build.py`, `test_apply_lock.py` and
`test_supabase_unit.py`, and the `tests/test_infrastructure.py` of the squash and zwift
calendars.

## Variable files

Each unit lists its files in `terragrunt.hcl`, from the repository root:

```hcl
locals {
  root     = get_repo_root()
  var_file = mark_as_read("${local.root}/config/environments/aws/staging/<unit>.tfvars")
}

terraform {
  source = "${local.root}//live/aws/staging/<unit>"

  extra_arguments "var_files" {
    commands           = get_terraform_commands_that_need_vars()
    required_var_files = [local.var_file]
  }
}
```

- `mark_as_read` declares the file. It works only in `locals`. Without it, Terragrunt does not
  select the unit when the file changes. `--filter '[base...head]'` also selects on a declared
  file that was added, renamed or deleted.
- `source` runs the unit in a copy of the whole repository. Without it, Terragrunt copies only
  the unit's folder, and every `../` path to a shared file or module fails.

- A missing file fails the run.
- `-var` on the command line wins over the file, so CI can still pass `-var aws_profile=`.
- A saved plan keeps the values it was planned with.

## The state bucket and lock table

Terragrunt must never create or change them.

| Setting in `live/root.hcl` | Effect |
| --- | --- |
| `disable_init = true` | `plan` and `apply` only read, even with `--backend-bootstrap` |
| `disable_bucket_update = true` | `terragrunt backend bootstrap` only reads an existing bucket and table |

`terragrunt backend bootstrap` ignores `disable_init` and would still create a missing bucket.
Do not run it, or `backend delete` or `backend migrate`. This was checked with Terragrunt 1.2.4
against a fake local endpoint.

## Saved plans

A saved plan can be applied through Terragrunt: `plan -out=<file>`, then `apply <file>`.
`scripts/tests/test_terragrunt.py` checks this with a local backend and `terraform_data`.

| Case | Result |
| --- | --- |
| Normal change | Applies |
| Planned in one copy, applied in another | Applies |
| Variable file changed after the plan | Applies the planned value |
| Only a move, or only an import | `-detailed-exitcode` is 2, the JSON action is `no-op`, and it applies |
| State changed after the plan | Refused: `Saved plan is stale` |

- Terragrunt runs OpenTofu in `.terragrunt-cache`, so the plan file needs an absolute path,
  and so does any other path outside the unit.
- Give `apply <file>` no `-var`.

### Using them

`scripts/saved_plan.py` does all of it. The `units` workflow calls `save` and `comment`. Nothing
calls `unapprove` or `apply` until #610 does. Run `save` and `apply` from a
pull request's merge commit, in a `pull_request` job.

| Command | Does | Needs |
| --- | --- | --- |
| `save --unit <folder> --record <file>` | Plans in a copy with only the declared files, uploads the plan and writes its record | Plan role |
| `comment <record>...` | Prints the comment for all the plans | Nothing |
| `unapprove --pr <number>` | Removes the `apply` label. Run it when posting a new comment | `pull-requests: write` |
| `apply --unit <folder>` | Checks the reviewed plan and applies it | Apply role, `GH_TOKEN`, the `labeled` event |

Arguments of `save` after `--` go to `plan`, such as `-- -var aws_profile=`. `apply` does not
take the apply lock: take it first with `scripts/apply_lock.py`.

**What apply trusts.** The newest plan comment by `github-actions[bot]`, unchanged since the
label was added. Its visible text must be what its records produce, and the record must be what
the downloaded file produces. The file must have the reviewed checksum. **Limit:** any job in
this repository that may write comments can post as that bot, before the label is added. Read
the comment you approve. Nothing checks that the file was planned from the reviewed commit.

**A changed state** is refused by OpenTofu itself, with `Saved plan is stale`, also for a plan
with no changes. It does not plan again, so it does not catch something changed outside OpenTofu
after the plan, or a value read from another pull request that was later undone.

### Files built while planning

`save` refuses a plan if any file in the checkout, or in Terragrunt's copy of it, was
added or changed by planning. Build files before planning (#638). **Missed:** a file written
anywhere else, such as `/tmp`, and one that was already there with the same content, such as
left over from an earlier run on a laptop.

### What the plan role can do

The `terragrunt` workflow checks this on real AWS: it saves a plan of the test unit, then runs
`scripts/plan_storage_check.py` on it. First passed on pull request #656.

| With the plan role | Answer from AWS |
| --- | --- |
| `save` through the S3 backend, and `comment` | Work |
| List the plan and its versions (the version ID is `null`) | Allowed |
| Read the plan or its version, or copy it | `AccessDenied`, explicit deny in the bucket policy |
| Replace it without `If-None-Match`, by one upload or multipart | `AccessDenied`, explicit deny in the bucket policy |
| Replace it with `If-None-Match`, by one upload or multipart | `PreconditionFailed` |
| Delete it or its version | `AccessDenied`, explicit deny in the bucket policy |
| Read the metadata of another unit's state | Allowed |
| Write to the state bucket | `AccessDenied`, explicit deny in the role's own policy |

The state write uses a name no state uses, with `If-Match`, so S3 cannot write it even if the
policy allowed it. Each run leaves an unfinished multipart upload, removed after a day.

## Declared files

`terragrunt find --json --reading` prints the files each unit declares, and the
`reading=<file>` filter selects units by them. `saved_plan.py save` plans each unit in a copy
that holds only its folder, those files, and the same for the units it depends on, so that a
forgotten one fails. A file in the folder of a unit it depends on is therefore not missed.

**Caught.** The plan fails when one of these is not declared: a var file, a file read by
`file()`, `templatefile()` or `filebase64sha256()`, or a local module.

**Not caught.** The plan passes, and the rule in the last column is needed:

| Case | Used in `live/` today | Rule |
| --- | --- | --- |
| `fileset()` on a folder that is missing or half declared | Kubernetes, Talos | `save` refuses it. Decide in #637 how to allow it |
| `fileexists()`, or `try(file(...))` | No | `save` refuses them |
| `optional_var_files` | No | `save` refuses it |
| A file read only by a resource that is switched off | Not checked | None needed: the plan fails when it is switched on |
| Absolute paths, and links with absolute targets | No links | Do not use them |
| A script read only while applying | Kubernetes | Use its checksum in the plan, as today |
| A declared file that is no longer used | | Harmless: the unit is planned more often than needed |

- The copy must be outside the checkout and be its own Git repository. Otherwise
  `get_repo_root()` finds the real files.
- `source` adds a `.terragrunt-source-manifest` file to folders. `fileset()` with a pattern that
  matches everything must leave it out.

## Modules from S3

OpenTofu 1.11.5 checks the checksum of a module from S3, so ADR 00010 needs no upgrade. This was
tested against a local S3 server with HTTPS, not real AWS.

| Case | Result |
| --- | --- |
| Right checksum, also with a folder inside the zip | Loads |
| Wrong checksum, or the file was changed in S3 | `Checksums did not match` |
| The module is already in `.terraform` | Used without checking S3 again, until `init -upgrade` |

Write the address as `s3.amazonaws.com/<bucket>/...`. With `s3.us-east-1.amazonaws.com/<bucket>`,
OpenTofu takes `s3` as the bucket name and fails.

## Not proven

- Applying a saved plan with the S3 backend, or with real providers.
- `scripts/saved_plan.py apply` against real S3 and GitHub, and posting the comment: both are
  faked in the tests.
- That the plan role cannot delete a state. There is no safe way to try it.
- Planning on one operating system and applying on another.
- Modules from our own bucket, with the roles CI uses.
- The declared files check on a real unit in CI. On a laptop, `squash-calendar` planned in a copy
  with 16 files showed no changes.
- Order, a failure in the middle of a stage and a changed output with real applies.
