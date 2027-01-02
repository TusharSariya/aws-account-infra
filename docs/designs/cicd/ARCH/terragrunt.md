# Architecture: Terragrunt

Status: describes what is in the repository. The five calendars use it. The design is
[ADR 00009](../ADR/00009-opentofu-layout.md).

## Parts

| Part | Where |
| --- | --- |
| Version, for CI and laptops | `.terragrunt-version` |
| Download checksums | `config/terragrunt.sha256` |
| Install and run | `scripts/terragrunt.py`, `.github/actions/setup-terragrunt` |
| Shared backend settings | `live/root.hcl` |
| Test unit, owns nothing, never applied | `live/aws/staging/terragrunt-test` |
| Workflow that plans and applies the units | `.github/workflows/units.yml`, `scripts/unit_planner.py` |
| Tests, CI plan and saved plan check (not a required check) | `scripts/tests/test_terragrunt.py`, `scripts/plan_storage_check.py`, `.github/workflows/terragrunt.yml` |

From a laptop, with OpenTofu 1.11.5 installed:

```bash
./scripts/infra.sh live/aws/staging/workloads/lambda/python/squash-calendar plan -lock=false
```

`infra.sh` runs Terragrunt for a folder, and takes the apply lock for commands that change state.
In a unit's folder, `scripts/terragrunt.py plan` does the same without the lock.

To change the version, edit `.terragrunt-version` and replace `config/terragrunt.sha256` with
the matching lines of the release's `SHA256SUMS`.

## The units workflow

A push, or any label except `apply`, plans the changed Terragrunt units. The `apply` label applies
those saved plans. `planner` and `units-gate` run on GitHub's runners, the other jobs on ours.

```mermaid
flowchart TD
    PR[Push or another label] --> P["planner: selected units and their stages"]
    P --> U["plan: a new runner for each unit"]
    U --> C["units-gate: removes the apply label,<br/>posts one comment with every plan"]
    C --> E{"Any changes?"}
    E -- no --> OK[units-gate passes]
    E -- yes --> RED[units-gate fails until they are applied]
    RED --> L["apply label: lock checks the approval<br/>and takes the apply lock"]
    L --> A["apply: a new runner for each unit with changes,<br/>then its calendar refresh"]
    A --> K["unlock, only for an undo"]
    K --> OK
```

- **Selection** is Terragrunt's `...[main...merge commit]`: the changed units and those that
  depend on them. Units that the apply lock lists for this pull request are added.
- **Order** comes from the merge commit's dependencies. There is one stage, because no unit
  depends on another yet. The planner refuses more than `STAGES` in `scripts/unit_planner.py`.
- **Units in `deploy-units.json`** belong to `tofu-plan` and `tofu-apply`. Describing one in
  Terragrunt as well is an error.
- The planner also stops when a pull request changes, or has applied, units of both workflows,
  when a unit's folder was removed, or when a `.terragrunt-filters` file hides a unit.
- **Each plan** is made by `saved_plan.py save`, in a copy with only the
  [declared files](#declared-files). The record of each plan goes to the last job as a workflow
  artifact. The plan file never does.

What `units-gate` does:

| Case | Result |
| --- | --- |
| No unit selected, or no plan has changes | Passes, without the label |
| A plan has changes | Fails until they are applied. Moves, imports and forgets count |
| A job that had to run failed or was skipped | Fails |
| The run was cancelled | Never passes |
| The workflow did not start | No result, which blocks once the check is required |

### Running at the same time

| Case | What happens |
| --- | --- |
| Anything new while a run of this pull request is going | It waits. Nothing running is cancelled |
| A push while applying | Units that have not started stop, because the commit changed. Then the push is planned, from the state the apply left |
| A third run | It replaces the one that is waiting |
| A waiting apply is replaced | The replacement plans again and removes the label. Add it again |
| A waiting plan is replaced by an apply | The apply is refused, because the comment is for an older commit. Push, or add another label |
| An apply of another pull request, here or in `tofu-apply` | Refused by the [apply lock](../../../runbooks/apply-lock.md), which is kept until the merge |
| `tofu-apply` for the same pull request | Refused if the lock lists units of the other workflow |

The lock is enough, so this workflow does not join the `tofu-apply` queue. GitHub keeps only one
waiting run in a queue and drops the others.

### When something fails

1. An apply that fails keeps the lock. The other units of the stage finish.
2. Push a fix, or add any label other than `apply`. Everything is planned again, and units that
   finished show no changes. If `main` has moved, merge it in. Do not re-run an old run: its
   result may not count for the required check.
3. Read the new comment and add the `apply` label again.

- A failed calendar refresh fails the check, except for iRacing and Paul Reynolds, as before.
  The unit is already applied, so a new plan shows no changes, the check passes and the refresh
  does not run again. Run that calendar's `sync` by hand.
- **Undo:** revert the commits in the same pull request, and add the label. It applies the units
  back to `main` and then frees the lock.

## A unit

| File | Holds |
| --- | --- |
| `terragrunt.hcl` | `include "root"`, and its variable files |
| `state.hcl` | `locals { key = "..." }`, the state key. Without it the unit fails |

## Describing an existing unit

The pull request that describes a unit also removes it from `deploy-units.json`. Copy
`terragrunt.hcl` and `state.hcl` from `live/aws/staging/workloads/lambda/python/squash-calendar`.

1. `state.hcl`: the key from `backend.tf`.
2. Declare each file the unit uses outside its folder: var files with `mark_as_read`, module
   folders with `mark_glob_as_read`. App code and builders are not inputs: the tfvars name the zip.
3. Keep `source` from the repository root, so that relative module paths work. Delete `backend.tf`:
   `live/root.hcl` writes the backend.
4. Every plan in CI must show no changes. Then the pull request needs no label.
5. Search for the unit's old ID in workflows, scripts, tests and docs. Move a step that runs after
   its apply to `units.yml`.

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
- `-var` on the command line wins over the file, so CI passes `-var aws_profile=` (the `ci` block in each calendar).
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

`scripts/saved_plan.py` does all of it. The `units` workflow calls it. `save`, `to-apply` and
`apply` run from a pull request's merge commit, in a `pull_request` job.

| Command | Does | Needs |
| --- | --- | --- |
| `save --unit <folder> --record <file>` | Plans in a copy with only the declared files, uploads the plan and writes its record | Plan role |
| `comment <record>...` | Prints the comment for all the plans. Fails if GitHub would refuse its size | Nothing |
| `pending <record>...` | Fails if a plan has changes | Nothing |
| `unapprove --pr <number>` | Removes the `apply` label. Run it when posting a new comment | `pull-requests: write` |
| `to-apply --units-json <units>` | Checks the approval, and lists the units with changes | `GH_TOKEN`, the `labeled` event |
| `apply --unit <folder>` | Checks the reviewed plan and applies it | Apply role, `GH_TOKEN`, the `labeled` event |

Arguments of `save` after `--` go to `plan`, such as `-- -refresh=false`. `apply` does not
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

- Applying with the `units` workflow: the lock, a saved plan from S3 with real providers, a failure
  in the middle of a stage, trying again, and undo. The scripts are tested with stand-ins.
- That the plan role cannot delete a state. There is no safe way to try it.
- Planning on one operating system and applying on another.
- Modules from our own bucket, with the roles CI uses.
- More than one stage, and planning again after an output changed. No unit needs either yet.
