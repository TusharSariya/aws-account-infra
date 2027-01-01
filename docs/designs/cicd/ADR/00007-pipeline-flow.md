# ADR 00007: Pipeline flow

Status: Applying before merge, and its rules, accepted 2026-12-28. The rest is still
proposed.

## Context

ADRs 00001 to 00004 choose a tool and a place to run for each layer. This one decides
how a change moves through them: order, approval, plans, drift and undo.

Problems today:

- AWS, GitHub and Proxmox units plan again during apply, so the result can differ
  from the reviewed plan.
- Apply runs on the branch merged with `main` as it was when the run started. If `main`
  has moved since, or another pull request has applied but not merged, the apply can
  undo that change.
- The `apply` label stays on the pull request, so a commit pushed after approval is
  applied without anyone approving it.
- One job applies every layer, on one runner.
- Nothing looks for drift.

## Decision

### The path of a change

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

### When to apply: before or after merge (accepted)

**Before merge**, as now, with rules that close its gaps.

| Option | For | Against | Verdict |
| --- | --- | --- | --- |
| **Before merge** | `main` only gets changes that worked. A failed apply is fixed in the same pull request | Until it merges, reality is ahead of `main`. Another apply can undo it | **Use** |
| After merge | Usual GitOps order. `main` is always the instruction. No branch can apply | A failed apply leaves `main` describing something that does not exist, and needs a second pull request | Only for Argo CD |
| Merge queue | Tests each change against the latest `main`, one at a time | Not offered for repositories owned by a user, as far as we know | Not available |
| Before or after, by risk | Low-risk changes are quicker | Two paths to learn and maintain for OpenTofu | Exclude |

Requirement 3 decides it: a merged pull request must match what is deployed. OpenTofu
applies often fail for reasons a plan cannot show, such as a missing permission or a
server that is asleep.

Argo CD is the exception because it reads `main`. It keeps retrying and reports when the
cluster does not match, so a failure is visible. OpenTofu runs once and stops.

**Rules that make it safe**

1. Approval is for one commit. Any new push removes the `apply` label.
2. Apply uses the reviewed plan, and stops if `main` or the state has changed.
3. One apply at a time. The lock is held until the pull request merges or is undone,
   not only while the job runs.
4. A pull request that changes infrastructure cannot merge without a successful apply.
5. It merges automatically as soon as the apply and its checks pass.

**When an apply fails halfway**

What was already changed stays changed. Nothing is rolled back automatically.

1. The pull request stays open and keeps the lock.
2. Fix it with another commit, which is planned and approved again.
3. Or give up: apply `main` again for the same units, review that plan like any other,
   then close the pull request. This does not bring back deleted data.

In an emergency the owner can release the lock by hand and says why on the pull request.

### Layer order

1. Cloud
2. Hosts
3. Virtual machines
4. Talos
5. Cilium, then Argo CD itself
6. Cluster resources, after merge

A layer starts when the one before succeeds, and each OpenTofu state has its own runner.
If one fails, the later ones do not run and the pull request does not merge.
Within a layer, the order comes from the dependencies declared in Terragrunt.

Prefer one layer per pull request. It is easier to review and to undo.
[ADR 00009](00009-opentofu-layout.md) covers how OpenTofu states are ordered and run when
a change spans layers.

### Saved plans

- The plan job saves the plan file to a private, encrypted S3 prefix. It is named by
  commit and unit, and deleted after a few days. It is never a workflow artifact,
  because the repository is public and plans can contain secrets.
- Apply uses exactly that file. If the commit or the state has changed since, it stops
  and a new plan is needed.
- A unit that depends on outputs which do not exist yet is planned after its
  dependency is applied, and shown again before it is applied.
- The comment on the pull request leaves out sensitive values and highlights anything
  deleted or replaced.

### Branches and locks

The rules are in "When to apply" above. OpenTofu's own state lock stays on as well.

### Drift

| Layer | How | When |
| --- | --- | --- |
| Cloud | `plan -detailed-exitcode` | Daily |
| Hosts, virtual machines, Talos | Plan, and Ansible `--check` | Weekly, when the hosts are awake anyway |
| Cluster | Argo CD | Continuously |

Drift opens or updates one GitHub issue per layer. It is never fixed automatically,
except by Argo CD for stateless applications.

### Undo

Revert the commit, and let the same path apply it. That does not bring back deleted
data, so anything holding data has `prevent_destroy`, or pruning off, and a backup.

## Candidates for the orchestrator

| Tool | For | Against | Verdict |
| --- | --- | --- | --- |
| Our GitHub Actions workflows | Can do every layer, with wake, hold and readiness steps | We maintain them | **Use** |
| Atlantis | Made for this flow | OpenTofu only; a server in the homelab | Exclude |
| Digger, Terrateam | Similar, on Actions | OpenTofu only; our extra steps must fit theirs | Exclude for now |
| Spacelift, env0, Scalr | Drift, policies, approvals | Cost; a third party with access to everything | Exclude |
| Argo Workflows | Already in the cluster | Cannot change what it runs on | Exclude |
| GitHub merge queue | Solves stale branches | Not offered, as far as we know, for repositories owned by a user | Exclude |

## Consequences

- The single apply job is split by layer, and most inline script leaves the YAML.
- `deploy-units.json` shrinks as Terragrunt takes over dependencies.
- A stuck pull request blocks other infrastructure changes until it is fixed or undone.
- More plans have to be made again, because `main` moves. That is the price of
  requirement 3.
- Existing safety steps (wake, hold, credential checks) are kept, in their layer.

## Open questions

- May a job wake sleeping hosts just to check for drift?
- Should an apply left unmerged for a day raise an alert?
