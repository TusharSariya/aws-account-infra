# Architecture: Terragrunt

Status: describes what is in the repository. No deployed unit uses Terragrunt yet. The design
is [ADR 00009](../ADR/00009-opentofu-layout.md).

## Parts

| Part | Where |
| --- | --- |
| Version, for CI and laptops | `.terragrunt-version` |
| Download checksums | `config/terragrunt.sha256` |
| Install and run | `scripts/terragrunt.py`, `.github/actions/setup-terragrunt` |
| Shared backend settings | `live/root.hcl` |
| Test unit, owns nothing, never applied | `live/aws/staging/terragrunt-test` |
| Tests, CI plan and saved plan check (not a required check) | `scripts/tests/test_terragrunt.py`, `scripts/plan_storage_check.py`, `.github/workflows/terragrunt.yml` |

From a unit folder, with OpenTofu 1.11.5 installed:

```bash
AWS_PROFILE=admin ../../../../scripts/terragrunt.py plan -lock=false
```

To change the version, edit `.terragrunt-version` and replace `config/terragrunt.sha256` with
the matching lines of the release's `SHA256SUMS`.

## A unit

| File | Holds |
| --- | --- |
| `terragrunt.hcl` | `include "root"`, and its variable files |
| `state.hcl` | `locals { key = "..." }`, the state key. Without it the unit fails |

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
  select the unit when the file changes.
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

`scripts/saved_plan.py` does all of it. Only the `terragrunt` workflow calls `save` and `comment`,
for the test unit, and it posts nothing. Delivery waits for #610. Run `save` and `apply` from a
pull request's merge commit, in a `pull_request` job.

| Command | Does | Needs |
| --- | --- | --- |
| `save --unit <folder> --record <file>` | Plans, uploads the plan and writes its record | Plan role |
| `comment <record>...` | Prints the comment for all the plans | Nothing |
| `unapprove --pr <number>` | Removes the `apply` label. Run it when posting a new comment | `pull-requests: write` |
| `apply --unit <folder>` | Checks the reviewed plan, plans again, compares and applies | Apply role, `GH_TOKEN`, the `labeled` event |

Arguments after `--` go to `plan`, such as `-- -var aws_profile=`. Give `save` and `apply` the
same ones. `apply` does not take the apply lock: take it first with `scripts/apply_lock.py`.

**What apply trusts.** The newest plan comment by `github-actions[bot]`, unchanged since the
label was added. Its visible text must be what its records produce, and the record must be what
the downloaded file produces. The file must have the reviewed checksum, and hold the same
configuration as the checkout. **Limit:** any job in this repository that may write comments can
post as that bot, before the label is added. Read the comment you approve.

### A plan that differs every time

Tested with OpenTofu 1.11.5, by planning twice:

| Value | In two plans |
| --- | --- |
| `timestamp()`, `uuid()`, `bcrypt()` | Unknown while planning, so equal |
| `plantimestamp()` | Differs |
| `external` data whose result changes | Differs, and so does what uses it |
| `archive_file` hash | Differs only if the content differs. A new modification time does not |

Only for what cannot be fixed, add `expected-differences.json` to the unit's folder:

```json
{"differs": [
  {"address": "terraform_data.stamp", "attributes": ["input.built_at"], "reason": "Build time"},
  {"output": "built_at", "reason": "Build time"}
]}
```

- A dotted attribute covers everything below it. For a sensitive value, list the whole attribute.
- The value is not compared at all, so an outside change to a listed attribute is not caught.
- The saved value is the one applied.

### Files built while planning

`save` and `apply` refuse a plan if any file in the checkout, or in Terragrunt's copy of it, was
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
`reading=<file>` filter selects units by them. ADR 00009 plans each unit in a copy that holds
only those files, so that a forgotten one fails. This was tested with made-up units.

**Caught.** The plan fails when one of these is not declared: a var file, a file read by
`file()`, `templatefile()` or `filebase64sha256()`, or a local module.

**Not caught.** The plan passes, and the rule in the last column is needed:

| Case | Used in `live/` today | Rule |
| --- | --- | --- |
| `fileset()` on a folder that is missing or half declared | Kubernetes, Talos | Declare folders with `mark_glob_as_read`, and fail if a list is empty |
| `fileexists()`, or `try(file(...))` | No | Do not use them on shared files |
| `optional_var_files` | No | Do not use it. A test checks |
| A file read only by a resource that is switched off | Not checked | Compare with a plan of the full checkout |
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
- The declared files check on a real unit.
