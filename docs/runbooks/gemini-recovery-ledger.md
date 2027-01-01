# Gemini recovery ledger initialization

Use the protected `gemini-recovery-ledger-init.yml` workflow on `main` while
Studio is in compact legacy mode and full backup is disabled. Put the reviewed
incremental budget JSON in the `prod` environment secret
`GEMINI_RECOVERY_BUDGET_PLAN`. The exact Studio release checks both the
configured budget and its allocation. Count the existing and noncurrent
objects, shared request reservations, scheduled captures, and pre-sleep
attempts before approving the plan.

Run `plan` with a fresh 32-character lowercase hexadecimal `run_id`. Review
the digest, then run `apply` for the same revision and run ID with that digest.
`apply` takes the [apply lock](apply-lock.md) and stops while anyone else holds it.
If the config, retained claims, active release, worker, or serving ownership
changes, review a new plan. Wait for a fresh zero-work gateway observation.

The initializer mounts only the catalog claim's `recovery-budget` directory.
It requires a writable, empty subpath and installs `ledger.sqlite` once.
Successful initialization leaves full backup disabled. A failed or
interrupted apply can retain its power hold or isolated staging objects.
Before retrying, reconcile the failed run's hold and verify whether a ledger
or interrupted staging directory exists. Keep an existing ledger and its
budget accounting through rollback and restore.
