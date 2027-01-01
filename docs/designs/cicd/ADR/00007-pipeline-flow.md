# ADR 00007: Pipeline flow

Status: Applying before merge, and its rules, are accepted. Everything else is proposed.

## Context

Each layer has its own tool ([ADR 00001](00001-cloud.md) to
[ADR 00004](00004-cluster.md)). A change needs one path through them.

- A deployment makes the reviewed change, or stops, and a merged pull request matches
  what is deployed ([PRD](../PRD/cicd.md) requirements 3 and 4).
- An OpenTofu apply can fail for reasons a plan cannot show, such as a missing
  permission or a sleeping server.

## Decision

### Applying before merge (accepted)

OpenTofu applies before the pull request merges, so `main` only gets changes that
worked, and a failed apply is fixed in the same pull request. Argo CD is the exception:
it deploys after merge because it reads `main`. It keeps retrying and reports when the
cluster does not match, so a failure is visible. OpenTofu runs once and stops.

**Rules that make it safe**

1. Approval is for one commit. Any new push removes the `apply` label.
2. Apply uses the reviewed plan, and stops if `main` or the state has changed.
3. One apply at a time. The lock is held until the pull request merges or is undone,
   not only while the job runs.
4. A pull request that changes infrastructure cannot merge without a successful apply.
5. It merges automatically as soon as the apply and its checks pass.

**When an apply fails halfway**, what was already changed stays changed. Nothing is rolled
back automatically.

1. The pull request stays open and keeps the lock.
2. Fix it with another commit, which is planned and approved again.
3. Or give up: apply `main` again for the same units, review that plan like any other,
   then close the pull request. This does not bring back deleted data.

In an emergency the owner can release the lock by hand and says why on the pull request.

### The path of a change (proposed)

Our own GitHub Actions workflows run it, because they can do every layer, with wake, hold
and readiness steps.

```mermaid
flowchart TD
    PR[Pull request] --> C[Checks]
    C --> P[Plan each changed layer]
    P --> R[Review the plans]
    R --> L[apply label]
    L --> U{Up to date with main?}
    U -- no --> X[Stop: update and plan again]
    U -- yes --> A[Apply saved plans, in layer order]
    A --> V[Verify]
    V --> M[Merge]
    M --> G[Argo CD syncs the cluster]
    G --> N[Report the result]
```

| Layer | Preview | Applied | Approval |
| --- | --- | --- | --- |
| Cloud, virtual machines, Talos, Cilium, Argo CD itself | Saved OpenTofu plan | Before merge | `apply` label |
| Host operating systems | Ansible `--check --diff` | Before merge | `apply` label |
| Control-plane Talos and Kubernetes upgrades | Written in the pull request | Before merge, from the Mac | Owner |
| Pipeline AWS roles, state bucket, host network and Tailscale | Plan, or Ansible `--check` | Before merge, by hand | Owner |
| Cluster resources | Difference in rendered manifests | After merge, by Argo CD | Merge |

Who may approve what is in `AGENTS.md`.

### Layer order (proposed)

1. Cloud
2. Hosts
3. Virtual machines
4. Talos
5. Cilium, then Argo CD itself
6. Cluster resources, after merge

A layer starts when the one before succeeds, and each OpenTofu state has its own runner.
If one fails, the later ones do not run and the pull request does not merge. Within a
layer, the order comes from the dependencies declared in Terragrunt. Existing safety steps
(wake, hold, credential checks) are kept, in their layer.

Prefer one layer per pull request. It is easier to review and to undo.
[ADR 00009](00009-opentofu-layout.md) covers how OpenTofu states are ordered and run when
a change spans layers.

### Saved plans (proposed)

- The plan job saves the plan file to a private, encrypted S3 prefix. It is named by
  commit and unit, and deleted after a few days. It is never a workflow artifact,
  because the repository is public and plans can contain secrets.
- Apply uses exactly that file, or stops. OpenTofu's own state lock stays on as well.
- A unit that depends on outputs which do not exist yet is planned after its
  dependency is applied, and shown again before it is applied.
- The comment on the pull request leaves out sensitive values and highlights anything
  deleted or replaced.

### Drift (proposed)

| Layer | How | When |
| --- | --- | --- |
| Cloud | `plan -detailed-exitcode` | Daily |
| Hosts, virtual machines, Talos | Plan, and Ansible `--check` | Weekly, when the hosts are awake anyway |
| Cluster | Argo CD | Continuously |

Drift opens or updates one GitHub issue per layer. It is never fixed automatically,
except by Argo CD for stateless applications.

### Undo (proposed)

Revert the commit, and let the same path apply it. That does not bring back deleted
data, so anything holding data has `prevent_destroy`, or pruning off, and a backup.

## Alternatives

| Option | For | Why not |
| --- | --- | --- |
| Apply after merge (used only for Argo CD) | The usual GitOps order: `main` is always the instruction, and no branch can apply | A failed apply leaves `main` describing something that does not exist, and needs a second pull request |
| Before or after merge, by risk | Low-risk changes are quicker | Two paths to learn and maintain for OpenTofu |
| GitHub merge queue | Tests each change against the latest `main` | Not offered, as far as we know, for repositories owned by a user |
| Atlantis | Made for this flow | OpenTofu only, and a server in the homelab |
| Digger or Terrateam (excluded for now) | Made for this flow, on GitHub Actions | OpenTofu only, and our extra steps must fit theirs |
| Spacelift, env0 or Scalr | Drift, policies and approvals | Cost, and a third party with access to everything |
| Argo Workflows | Runs in the cluster already | Cannot change what it runs on |

## Consequences

- Until a pull request merges, reality is ahead of `main`, and another apply can undo it.
- A stuck pull request blocks other infrastructure changes until it is fixed or undone.
- More plans have to be made again, because `main` moves. That is the price of
  requirement 3.
- We maintain the workflows.
- Each OpenTofu state has its own apply job, and most inline script leaves the YAML.
- `deploy-units.json` shrinks as Terragrunt takes over dependencies.

## Open questions

- May a job wake sleeping hosts just to check for drift?
- Should an apply left unmerged for a day raise an alert?
