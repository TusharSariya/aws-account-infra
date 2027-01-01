# Apply lock

One pull request at a time applies. The design is in
[ADR 00007](../designs/cicd/ADR/00007-pipeline-flow.md#the-apply-lock).

The lock is the `pipeline/apply` item in the `tofu-locks` table. OpenTofu's state locks
are other items in the same table. Do not touch them.

The plan role can read the lock but not change it
([`github_oidc.tf`](../../modules/aws/account_identity/github_oidc.tf)).

## How it behaves

| When | What happens |
| --- | --- |
| `tofu-apply` starts on a pull request | It takes the lock before it changes anything, and records every state it selected |
| The same pull request applies again | It continues. Recorded states are never dropped |
| Another pull request applies | It stops and names the holder |
| The holder has merged into `main` | The next apply takes the lock over |
| The holder is closed without merging | The lock stays held. Reopen and undo, or release it by hand |
| The apply fails or is cancelled | The lock stays held |

While a pull request holds the lock, `tofu-plan` and `tofu-apply` plan every recorded
state, even if it no longer changes it. States are recorded before the first one is applied,
so a state that never started may be listed too. It then plans with no changes.

**Undo.** Revert the commits in the same pull request, read the new plans and add the
`apply` label. CI applies the recorded states back to `main` and frees the lock. For a brand
new state, empty its folder but keep it in `deploy-units.json`, so CI can destroy what it
made.

## By hand

`scripts/infra.sh` takes the lock for `apply`, `destroy`, `import`, `refresh`, `taint`,
`untaint`, and for `state` and `workspace` commands that change something. It needs an
open pull request:

```bash
APPLY_PR=123 ./scripts/infra.sh aws-staging-account apply
```

- It needs AWS access to the table (`AWS_PROFILE`, `admin` by default). Set `GH_TOKEN` if
  GitHub limits unsigned requests.
- Afterwards, push or add the `apply` label again before merging. Checks that were already
  green do not know about the change.
- CI does not plan states with `"ci": false` in `deploy-units.json`. Check those are empty
  yourself before merging.
- Running `tofu` directly goes around the lock.
- The lock does not stop a CI apply and a hand apply of the same pull request from running
  together. Only OpenTofu's state locks do. Wait for CI to finish first.

**Bootstrap** creates the table, so it cannot take the lock. It is not a deploy unit: run
`tofu` in `live/aws/staging/bootstrap` as the README shows. Everything after it uses
`scripts/infra.sh` with `APPLY_PR`.

## Release the lock by hand

For emergencies, and only by the owner. It removes the record of what is live but maybe
not in `main`, so compare those states first.

```bash
AWS_PROFILE=admin python3 scripts/apply_lock.py show
AWS_PROFILE=admin python3 scripts/apply_lock.py force-release pr/123 --reason "why"
```

It removes the lock only if the holder is still the one you name, and prints what it
removed. Comment that output on the pull request.

## Old workflow runs

A re-run uses the workflow file from its own commit, so a run made before the lock does
not take it.

- Runs made after [#640](https://github.com/TusharSariya/aws-account-infra/pull/640) check
  that `main` has not moved. Merging the lock moves `main`, so their apply stops.
- Runs made before #640 have no check. **The code cannot stop them.** GitHub allows a re-run
  for 30 days after the first run, so until then do not re-run an old `tofu-apply` run.
  Deleting those runs removes the risk sooner.

## Workflows started by hand

These fifteen share the `tofu-apply` queue. None of them takes the lock yet. The queue
stops them running during an apply job, but not between a pull request's apply and merge.

`apply_lock.py take --run "$GITHUB_RUN_ID"` and `free --run "$GITHUB_RUN_ID"` are ready for
them. A run that dies keeps the lock until the next apply sees that it has finished.

| Workflow | What it changes | Follow-up |
| --- | --- | --- |
| `gemini-storage-rollout` | Applies or refreshes the `homelab-recovery` state | Must take it, first |
| `homelab-ci-admission` | Applies the `homelab-management` and `homelab-ci` states | Must take it on dispatched apply |
| `retained-power-deploy` | Deploys the power coordinator. Pull requests also apply its freeze RBAC | Must take it on dispatch. The pull request job needs its own decision |
| `homelab-worker-maintenance` | Reboots a worker | Must take it on dispatch. When `tofu-apply` calls it, the pull request already holds it |
| `homelab-quota-acceptance` | Test fixtures, then reboots a worker | Must take it |
| `homelab-capacity-host` | Installs the exporter and its credential on a Proxmox host | Must take it |
| `gemini-portable-cutover` | Freezes, moves and rolls back Studio workloads | Must take it, except `preflight` and `status`. Decide first whether `rollback` may pass a held lock |
| `portal-requests` | Changes memory requests of running workloads | Must take it on `apply` and `rollback` |
| `gemini-credentials` | Writes Studio runtime Secrets | Should take it on `apply` |
| `gemini-release-secrets` | Creates and rotates Studio release Secrets | Should take it on `apply` |
| `gemini-recovery-ledger-init` | Creates the first recovery ledger | Should take it on `apply` |
| `gemini-legacy-image-smoke` | A temporary, isolated test | Not needed: leaves nothing behind |
| `gemini-physical-database-canary` | A temporary read-only proof | Not needed: changes no data or state |
| `gemini-physical-storage-canary` | A temporary canary | Not needed: leaves nothing behind |
| `kueue-physical-headroom` | A disposable measurement on a frozen worker | Not needed: leaves nothing behind |

The acceptance job in `tofu-apply` also runs without the `apply` label and does not take the
lock. It only makes temporary test fixtures.
