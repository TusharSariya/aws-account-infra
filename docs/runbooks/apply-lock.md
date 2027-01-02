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
| `tofu-apply` or `units` starts an apply on a pull request | It takes the lock before it changes anything, and records every state it selected |
| The same pull request applies again | It continues. Recorded states are never dropped |
| Another pull request applies | It stops and names the holder |
| The holder has merged into `main` | The next apply takes the lock over |
| The holder is closed without merging | The lock stays held. Reopen and undo, or release it by hand |
| The apply fails or is cancelled | The lock stays held |

Terragrunt units are recorded by their folder, such as
`live/aws/staging/workloads/lambda/python/squash-calendar`. The others use their ID in
`deploy-units.json`. Each workflow plans its own, and refuses to apply while the same pull request
holds states of the other.

While a pull request holds the lock, `tofu-plan`, `tofu-apply` and `units` plan every recorded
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
APPLY_PR=123 ./scripts/infra.sh live/aws/staging/workloads/lambda/python/squash-calendar apply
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

For emergencies, and only by the owner. **Nothing passes a held lock**: no workflow and no
mode, a rollback included. If something must run while another holder has the lock, the
owner releases it by hand first. That removes the record of what is live but maybe not in
`main`, so compare those states first.

```bash
AWS_PROFILE=admin python3 scripts/apply_lock.py show
AWS_PROFILE=admin python3 scripts/apply_lock.py force-release pr/123 --reason "why"
```

It removes the lock only if the holder is still the one you name, and prints what it
removed. Comment that output on the pull request. If the holder is a run (`run/123`), cancel
that run first.

## Lift a required check by hand

For emergencies, and only by the owner: a check such as `units-gate` is broken and blocks
every merge, the fix included. Nobody can bypass the rule, so it has to be edited.

1. Open the fix as its own pull request. Do not change `live/github/` in it, or its apply
   puts the rule back before it can merge.
2. In the repository settings, open **Rules**, **Rulesets**, **main protection**. Under
   **Require status checks to pass**, remove only `units-gate` and save. Pull requests with
   auto-merge on may now merge by themselves.
3. Merge the fix.
4. Add `units-gate` back in the same place, with **Any source** as its source, and save.
5. Check that it is listed:

```bash
gh api repos/TusharSariya/aws-account-infra/rulesets/18282027 \
  --jq '.rules[] | select(.type=="required_status_checks").parameters.required_status_checks'
```

OpenTofu manages this ruleset, in `live/github/aws-account-infra`. Putting the check back
exactly as before leaves nothing to apply. Until then, any apply of that unit puts it back.
If it was forgotten, nothing restores it until a pull request next applies that unit. To
leave a check off for longer, remove it from `main.tf` in a pull request.

Other pull requests need a new run to pick up the fix: push, or `gh pr update-branch`.

## Old workflow runs

A re-run uses the workflow file from its own commit, so a run made before the lock does
not take it. GitHub allows a re-run for 30 days after the first run.

- `tofu-apply` runs made after [#640](https://github.com/TusharSariya/aws-account-infra/pull/640)
  check that `main` has not moved. Merging the lock moved `main`, so their apply stops.
- `tofu-apply` runs made before #640 have no check. **The code cannot stop them.** Do not
  re-run them. Deleting those runs removes the risk sooner.
- Runs of the workflows below made before they took the lock have no check either. Do not
  re-run them. Start a new run instead.

## Workflows started by hand

These share the `tofu-apply` queue. A run that changes something takes the lock as
`run/<id>` before the first change, waking and holding hosts included, and frees it when
the run ends, also after a failure or cancellation. It stops if a pull request or another
run holds the lock. If a run dies without freeing it, the next apply sees that the run has
finished and takes over.

The [`apply-lock` action](../../.github/actions/apply-lock/action.yml) does both. It signs
in with the apply role, limited to the lock row, and keeps those credentials to itself.

| Workflow | What it changes | Takes the lock |
| --- | --- | --- |
| `gemini-storage-rollout` | Applies or refreshes the `homelab-recovery` state | `apply`, `refresh-apply` |
| `homelab-ci-admission` | Applies the `homelab-management` and `homelab-ci` states | Dispatched `apply`. The `unlock` job frees it |
| `retained-power-deploy` | Applies freeze RBAC and deploys the power coordinator | Every dispatch. Pull requests only run the tests |
| `homelab-worker-maintenance` | Reboots a worker | On dispatch. When `tofu-apply` calls it, the pull request holds it |
| `homelab-quota-acceptance` | Test fixtures, then reboots a worker | Always, `resume_verify` included |
| `homelab-capacity-host` | Installs the exporter and its credential on a Proxmox host | Always |
| `gemini-portable-cutover` | Freezes, moves and rolls back Studio workloads | All except `preflight` and `status` |
| `portal-requests` | Changes memory requests of running workloads | `apply`, `rollback` |
| `gemini-credentials` | Writes Studio runtime Secrets | `apply` |
| `gemini-release-secrets` | Creates and rotates Studio release Secrets | `apply` |
| `gemini-recovery-ledger-init` | Creates the first recovery ledger | `apply` |

A dispatched `homelab-ci-admission` plan holds capacity while it plans, and does not take
the lock.

These do not take it:

| Workflow | Why |
| --- | --- |
| `gemini-legacy-image-smoke` | A temporary, isolated test that leaves nothing behind |
| `gemini-physical-database-canary` | A temporary read-only proof that changes no data or state |
| `gemini-physical-storage-canary` | A temporary canary that leaves nothing behind |
| `kueue-physical-headroom` | A disposable measurement that leaves nothing behind |

A new workflow in the queue fails
[`test_apply_lock_workflows.py`](../../scripts/tests/test_apply_lock_workflows.py) until it
takes the lock or is listed there with a reason.

Pull requests do not take the lock for acceptance tests or for plans. The acceptance job in
`tofu-apply` runs without the `apply` label and makes temporary test fixtures.
