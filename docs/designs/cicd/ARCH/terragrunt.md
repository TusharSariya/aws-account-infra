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
| Tests and CI plan (not a required check) | `scripts/tests/test_terragrunt.py`, `.github/workflows/terragrunt.yml` |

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
terraform {
  extra_arguments "var_files" {
    commands           = get_terraform_commands_that_need_vars()
    required_var_files = ["${get_repo_root()}/config/environments/aws/staging/<unit>.tfvars"]
  }
}
```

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

## Not proven

- Applying a saved plan with the S3 backend, or with real providers.
- Planning on one operating system and applying on another.
- Whether OpenTofu 1.11.5 reads S3 modules with a checksum.
- Planning in a copy that holds only a unit's declared files.
