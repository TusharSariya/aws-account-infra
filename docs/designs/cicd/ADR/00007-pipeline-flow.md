# ADR 00007: Pipeline flow

Status: Accepted

## Context

Each layer has its own tool ([ADR 00001](00001-cloud.md) to
[ADR 00004](00004-cluster.md)). A change needs one path through them.

- A deployment makes the reviewed change, or stops, and a merged pull request matches
  what is deployed ([PRD](../PRD/cicd.md) requirements 3 and 4).
- An OpenTofu apply can fail for reasons a plan cannot show, such as a missing
  permission or a sleeping server.

## Decision

### Applying before merge

OpenTofu applies before the pull request merges, so `main` only gets changes that
worked, and a failed apply is fixed in the same pull request. Argo CD is the exception:
it deploys after merge because it reads `main`. It keeps retrying and reports when the
cluster does not match, so a failure is visible. OpenTofu runs once and stops.

**Rules that make it safe**

1. Approval is for one commit and the plans shown for it. Any new push or new plan removes
   the `apply` label.
2. Apply uses the reviewed plan. It stops if `main` or the state has changed, or if planning
   again just before gives a different result.
3. One apply at a time. The lock is held until the pull request merges or is undone,
   not only while the job runs.
4. A pull request can merge only when a plan of every state it touched has nothing left to do.
   If the first plan is already empty, it merges without an apply. A plan that only moves,
   imports or forgets resources is not empty: it changes state, so it is applied.
5. It merges automatically as soon as the apply and its checks pass.

**When an apply fails halfway**, what was already changed stays changed. Nothing is rolled
back automatically.

1. The pull request stays open and keeps the lock.
2. Try again, or fix it with another commit. Every state is planned again. Those that finished
   have nothing left to do, and the rest is approved again.
3. Or give up: revert the commits in the same pull request. CI plans the states it had applied
   and applies them back to `main`, which frees the lock. This does not bring back deleted
   data. `main` has no folder for a brand new state, so the pull request empties that folder
   instead, and the apply destroys what it made.

In an emergency the owner can release the lock by hand and says why on the pull request.

### The apply lock

**The lock is one row in the `tofu-locks` DynamoDB table, next to OpenTofu's state locks.**

Why: DynamoDB adds a row only if it is missing, in one step, so two pull requests cannot
both take the lock. The table exists, and the pipeline's roles can already use it.

| | State lock | Apply lock |
| --- | --- | --- |
| Protects | One state file | All states together |
| Held by | One OpenTofu command | One pull request |
| Lasts | While the command runs | Until the pull request merges or is undone |
| Prevents | Two writes damaging one file | Pull requests undoing each other, or using half-finished changes |

Both stay on. The row is named `pipeline/apply` and records the pull request, the commit, who
started the apply, when, and every state the pull request has started to apply.

1. The first apply adds the row, only if there is none.
2. An apply for the pull request that holds the lock continues, so fixes and later stages are
   not blocked.
3. An apply for any other pull request stops, and says which one holds the lock.
4. Merging frees the lock. The next apply sees that the holder has merged and takes the row
   over in one step. No job has to run at merge, because GitHub starts no workflow for a merge
   made with its built-in token.
5. Closing without merging does not free it. A successful undo removes the row.
6. The lock never expires, because a half-finished apply must keep others out.
7. Every state in the row is planned on each later run, even if the pull request no longer
   changes it. The pull request cannot merge until they have nothing left to do. Otherwise a
   change could be live but missing from `main`.
8. A workflow started by hand has no pull request, so its run holds the lock and frees it when
   it ends. If the run died, the next apply sees that it has finished and takes over.

**Who can change it.** Only the apply role and the owner can change this row. Plan jobs cannot.

**Applies by hand.** `scripts/infra.sh` takes the same lock, in the name of the pull request
being applied, so it is freed in the same way. Afterwards CI plans the state again, and a plan
with no changes counts as a successful apply. Running `tofu` directly goes around the lock.

| Option | Pros | Cons |
| --- | --- | --- |
| **A row in the state lock table** | Only one can win. Exists already. Works from GitHub and from a laptop | Needs its own rule for who can write it, and a script to take and free it |
| A file in S3 | Only one can win. No table needed | Another place to look for locks |
| GitHub's `concurrency` setting | Built in, nothing to write | Ends with the job, not at merge. Does not cover applies by hand |
| A label or issue on GitHub | Easy to see | Two jobs can both believe they have it |
| A lock for each state | Unrelated pull requests do not wait | Harder to get right when states depend on each other |

### The path of a change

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
    U -- yes --> S{Planning again gives the same changes?}
    S -- no --> X
    S -- yes --> A[Apply saved plans, in dependency order]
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
| The apply role and its trust, GitHub's identity provider in AWS, state bucket, lock table, host network and Tailscale | Plan, or Ansible `--check` | Before merge, by hand | Owner |
| Cluster resources | Difference in rendered manifests | After merge, by Argo CD | Merge |

Who may approve what is in `AGENTS.md`.

**CI applies whenever it can.** Needing the owner's approval does not mean applying by hand: the
owner approves, and CI applies. If CI is stuck, work stops and the owner is told. Nobody applies
by hand to get past it unless the owner says so.

### Order

**Order comes only from declared dependencies, never from the layer.** A state waits for the
states it really needs, and everything else runs side by side.

Why: making every layer wait for the one before is slow, and it invents dependencies that do
not exist. Proxmox, for example, uses no output of an AWS state.

- Terragrunt holds the dependencies between OpenTofu states
  ([ADR 00009](00009-opentofu-layout.md)).
- Ansible changes to hosts run before the OpenTofu stages, because Terragrunt cannot order
  them.
- Argo CD applies cluster resources after the merge.
- If a state fails, later stages do not start and the pull request does not merge.

Small pull requests are still better. They are easier to review and to undo.

### Saved plans

- The plan job saves the plan file to a private, encrypted S3 bucket, and it is deleted
  after seven days. It is never a workflow artifact, because the repository is public and
  plans can contain secrets.
- Every plan has its own ID, so planning again never replaces a plan that was reviewed.
  Its key is `<pull request>/<commit>/<unit>/<plan id>.tfplan`, and key names and metadata
  hold nothing sensitive.
- The plan role can add a plan, but cannot replace, delete or read one. The bucket accepts
  an upload only with `If-None-Match: *`.
- The comment on the pull request lists each plan's ID and checksum. The `apply` label
  approves the plans in the latest comment, and apply uses exactly those files.
- If the commit, `main` or the state has changed since, apply stops and a new plan is needed.
- Just before applying a state, CI plans it again and compares the changes with the reviewed
  plan. If they match, it applies the saved file. If not, it stops and shows the new plan.
  The checks above miss two cases that this catches: something was changed outside OpenTofu,
  or the plan read values from another pull request that was later undone. It costs one more
  plan for each state, and leaves only the moment between that plan and the apply.
- A state whose plan is different every time, for example because it uses `plantimestamp()`,
  can list what differs in `expected-differences.json` in its folder: exact resource addresses
  and attributes, or outputs, each with a reason. The file is reviewed in the pull request. It
  covers values only. It never hides a create, delete, replacement, move, import or forget, a
  resource that is not listed, or a change of what is sensitive.
- A plan that needs a file built while planning is refused. A saved plan must work on a new
  runner.
- The comment is the record of what was reviewed. Apply never picks a plan by listing the
  bucket.
- A unit that depends on outputs which do not exist yet is planned after its
  dependency is applied, and shown again before it is applied.
- The comment on the pull request leaves out sensitive values and highlights anything
  deleted or replaced.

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
