# Runner and queue changes from a pull request

`kubernetes-homelab-management` and `kubernetes-homelab-ci` hold our runners, queues and
build cache. A pull request applies them before the merge, like other units
([ADR 00007](../designs/cicd/ADR/00007-pipeline-flow.md)). `tofu-apply` runs it, by calling
`homelab-ci-admission`.

## From label to merge

1. **Push.** `tofu-apply` removes an old `apply` label. If the pull request changes a path
   that either unit watches in `deploy-units.json`, `runner-plan` plans both and comments
   each plan: names and actions, no values. `apply-gate` fails.
2. **Read the comments**, then add `apply`.
3. **`apply`** applies the other units, if there are any. A worker reboot runs next, if needed.
4. **`runner-apply`** applies management, then ci. For each it:
   - checks the approval, takes the apply lock as `pr/N` and holds the hosts,
   - plans again and stops if the result differs from the comment,
   - waits up to 15 minutes for our runners to have no jobs,
   - checks the approval again and applies the reviewed plan file,
   - requires an empty plan afterwards, then releases the hosts.
5. **Acceptance**, then `apply-gate`, then auto-merge. Auto-merge needs both `apply` and
   `runner-apply` to have done their part.

Its jobs run outside the cluster: on hosted runners, or on the operator Mac when
`CI_OPERATOR` is `mac`. Then the Mac must be online for the plan and for the apply.

A fork or a Dependabot pull request never applies. A Dependabot pull request that touches a
watched path therefore cannot merge. Make the same change in a pull request of your own.

## When it stops

The pull request keeps the lock and cannot merge. Nothing is rolled back. The hosts are
released, also after a cancelled run. If a runner died before it could release them, see
[manual server sleep](manual-server-sleep.md) and the hold leases in `homelab-platform`.

| Where it stopped | What is applied | What to do |
| --- | --- | --- |
| Runners still busy | Nothing in the unit named in the error | Let the jobs finish, then remove and add `apply` |
| Planning again differs | Nothing in that unit | Plan again, read, add `apply` |
| Management failed | Maybe part of management | Fix or undo |
| ci failed | Management, maybe part of ci | Fix or undo |

**Plan again** after anything was applied: the listed plans are stale. Push a commit, or
re-run all jobs of the newest push run of `tofu-apply`. Then add `apply`.

**Undo.** Revert the commits in the same pull request, read the new plans and add `apply`.
The lock is freed once every recorded state is applied back to `main`. For these two units
that is the last job, `runner-undo-release`, after `apply-gate` has passed. In a pull request
that also undoes other units, the `apply` job first warns that it keeps the lock. If the
release job did not run, remove and add `apply` again. A state that only `scripts/infra.sh`
recorded and CI never applies (`proxmox-homelab-secondary`) still needs the owner. The guard in
`scripts/homelab-ci.py` allows only creates and updates, so it refuses to undo a new release
or runner scale set. That needs the owner.

## If an apply breaks the runners

The apply itself does not run on them, but the rest of `tofu-apply` does.

1. Unset the repository variable `CI_EXECUTOR`, so that routine jobs use hosted runners.
2. Push the fix or the revert to the same pull request, and apply it as above.
3. If that cannot work, release the lock ([apply lock](apply-lock.md#release-the-lock-by-hand))
   and run `homelab-ci-admission` from `main` with `mode: apply`. That applies `main`, and
   runs entirely outside the cluster.
4. Set `CI_EXECUTOR` back to `talos` once the runners work.

## Limits

- Order between units is fixed: every other unit first. If `kubernetes-homelab` needs
  something new from management, put the management change in an earlier pull request.
- The listed plan expires with the plan bucket after seven days. Plan again.
- A manual run from `main` still works and frees its own lock. Use it for recovery and for
  rotating the ARC GitHub App secret.
