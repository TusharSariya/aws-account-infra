# Architecture: CI/CD

Status: describes what is in the repository. It is not a proposal. So far it covers only
OpenTofu plan and apply, not checks, builds, cluster delivery or runners.

## Overview

Apply happens before merge. Both workflows run on pull requests, and neither applies
on a push to `main`.

```mermaid
flowchart TD
    PR[Pull request] --> PD[tofu-plan: detect]
    PR --> AD[tofu-apply: detect]
    PD --> PLANS[Plan jobs: AWS, Proxmox, Talos, applications, GitHub, Supabase]
    PLANS --> PG[plan-gate]
    AD --> SF[storage-foundation, if selected]
    SF --> LABEL{apply label just added?}
    AD --> LABEL
    LABEL -- yes --> APPLY[apply]
    APPLY --> REBOOT[worker maintenance, with worker-reboot label]
    REBOOT --> ACC[acceptance, if a suite is selected]
    ACC --> AG[apply-gate]
    AG --> MERGE[enable auto-merge, if not a draft]
```

Acceptance can also run without the `apply` label.

One label approves one commit. A push removes the label and never starts an apply. The apply
also stops if the commit, the label or `main` has changed since the approval.

`main` requires `plan-gate`, `apply-gate`, `units-gate`, `gitleaks` and `dependency-review`
([`live/github/aws-account-infra`](../../../../live/github/aws-account-infra/main.tf)). If a
check blocks every merge, [lift it by hand](../../../runbooks/apply-lock.md#lift-a-required-check-by-hand).

## Parts

| Part | Where |
| --- | --- |
| Deploy units, dependencies and watched paths | `deploy-units.json` |
| Change detection | `scripts/ci-relevant-changes.py` |
| Plan workflow | `.github/workflows/tofu-plan.yml` |
| Apply workflow | `.github/workflows/tofu-apply.yml` |
| Terragrunt units: the five calendars | `.github/workflows/units.yml`, see [the Terragrunt notes](terragrunt.md#the-units-workflow) |
| Talos and application deploys | `.github/actions/talos-deploy`, `.github/actions/kubernetes-deploy` |
| State | One S3 bucket, one key per root, DynamoDB lock |
| AWS access | GitHub OIDC: a read-only plan role, and an admin apply role limited to the `prod` environment |
| Network | Tailscale to Proxmox and the cluster |
| Runners | ARC by default. Proxmox and Talos jobs use the operator Mac |
| Local use | `./scripts/infra.sh <unit> <command>` |

## Apply order

1. AWS, GitHub and Proxmox units, one at a time in dependency order
2. Supabase recheck, which must be a no-op
3. Talos, through guarded stages
4. Kubernetes applications, through `scripts/homelab-apps.py`

The `tofu-apply` concurrency group allows one apply job at a time.

## Behaviour to know about

- AWS, GitHub and Proxmox apply with `-auto-approve`, which plans again. The result
  can differ from the plan posted on the pull request. Talos applies its saved plan.
- The `prod` environment has no required reviewer (see `CLAUDE.md`), so the `apply`
  label is the approval in practice.
- Units with `"ci": false` in `deploy-units.json` are not selected by these workflows.
