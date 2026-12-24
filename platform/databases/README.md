# Private application databases

The existing Chat project `homelab-llm-chat` is production. The existing Backstage
project `homelab-backstage` is sandbox. The OpenTofu roots retain their state,
project references, TLS enforcement and destroy protection.

| Environment | Schema | Runtime role | Connection limit | Protected `prod` secret |
| --- | --- | --- | ---: | --- |
| Production | `chat` | `chat_runtime` | 12 | `SUPABASE_LLM_CHAT_RUNTIME_PASSWORD` (existing) |
| Production | `gemini` | `gemini_prod_runtime` | 6 | `SUPABASE_GEMINI_PROD_RUNTIME_PASSWORD` |
| Production | `gemini` | `gemini_prod_migration` | 1 | `SUPABASE_GEMINI_PROD_MIGRATION_PASSWORD` |
| Production | `gemini` | `gemini_prod_recovery` | 1 | `SUPABASE_GEMINI_PROD_RECOVERY_PASSWORD` |
| Production | `gemini` (one view) | `gemini_prod_backlog` | 2 | `SUPABASE_GEMINI_PROD_BACKLOG_PASSWORD` |
| Production | `portal_*` | `portal_prod_runtime` | 0 | Backstage role staged with `NOLOGIN` under #483 |
| Sandbox | `chat` | `chat_sandbox_runtime` | 4 | `SUPABASE_CHAT_SANDBOX_RUNTIME_PASSWORD` |
| Sandbox | `gemini` | `gemini_sandbox_runtime` | 4 | `SUPABASE_GEMINI_SANDBOX_RUNTIME_PASSWORD` |
| Sandbox | `gemini` | `gemini_sandbox_migration` | 1 | `SUPABASE_GEMINI_SANDBOX_MIGRATION_PASSWORD` |
| Sandbox | `gemini` | `gemini_sandbox_recovery` | 1 | `SUPABASE_GEMINI_SANDBOX_RECOVERY_PASSWORD` |
| Sandbox | `gemini` (one view) | `gemini_sandbox_backlog` | 2 | `SUPABASE_GEMINI_SANDBOX_BACKLOG_PASSWORD` |
| Sandbox | `portal_*` | `portal_runtime` | 20 | `SUPABASE_BACKSTAGE_RUNTIME_PASSWORD` (existing if already provisioned) |

For each new login, generate a separate password of at least 32 random URL-safe
characters in an approved password manager. Record the project, role and password
in that environment's restricted vault. Add only the applicable secret to the
protected GitHub environment using its secret editor. Keep production and sandbox
DSNs in their respective workload secret stores. App recipients get only their
own runtime credentials. Use the project-specific username suffix and session
pooler port 5432 from `bootstrap.py` with `sslmode=verify-full` and the pinned
[Supabase database CA](https://supabase-downloads.s3-ap-southeast-1.amazonaws.com/prod/ssl/prod-ca-2021.crt).
Replace the CA before April 2031 after checking the chain on both instances.

Chat uses `chat, extensions` for pgvector. Backstage expects
`schemaPrefix: portal_` and `ensureExists: false`.
Backstage rollout remains deferred. Keep private schemas out of the Data API
and Realtime. The repository's SQL files under the original app directories
document the legacy bootstrap. The protected workflow uses `bootstrap.py`.

## Gemini identities

Run database migrations with the environment's Gemini migration login. It
creates and owns Studio tables, sequences, and routines in `gemini`. The
Gemini runtime starts with schema usage alone. Each app migration grants the
specific table and sequence privileges its runtime needs. Subsequent bootstrap
runs preserve those ACLs.

Recovery receives SELECT defaults on Gemini tables and sequences created by the
migration login. Define an explicit read policy for the matching recovery login
on each RLS table needed for backups. Run `pg_dump --enable-row-security
--schema=gemini --data-only --inserts` as recovery and restore against a reviewed
schema in isolation using the migration login. Reconcile expected row counts
and completeness, since missing RLS policies can hide rows. Store the recovery
credential with the protected backup job, and keep it out of every Gemini pod.
Use a separate protected credential for the migration job. Both have a
one-connection limit.

Apply this revision before deploying Gemini. If an earlier bootstrap created
the Gemini runtime login, the workflow preserves its credential and withdraws
schema CREATE when the role owns no database objects. If the old runtime
already owns objects, hold the rollout and review a backed-up ownership
transfer into the migration role before running configure. Chat and Backstage
continue using their existing app roles and grants.

## Gemini schema and backlog login

The `gemini-schema` workflow is the only reviewed path that applies the Studio
migrations to a hosted project and creates the backlog login. `portal-databases
configure` must have run first. It leaves an absent backlog login absent and
verifies it once it exists.

The SQL stays private. The job reads the Studio gitlink of the dispatched `main`
revision, fetches that one commit with a read-only deploy key and reads
`supabase/migrations` from it. Released Studio images exclude those files.
Logs hold names, SHA-256 checksums and aggregate measurements. Server error
messages are withheld because they can quote SQL.

Protected `prod` secrets, in addition to those above:

- `GEMINI_STUDIO_DEPLOY_KEY`: private half of a read-only deploy key on
  `TusharSariya/googleCloudAgentPlatformStudio`, used for nothing else.
- `SUPABASE_GEMINI_{SANDBOX,PROD}_BACKLOG_PASSWORD`: independent, at least 32
  URL-safe characters.

Run it:

1. Dispatch `gemini-schema` with `operation=plan`, `environment=sandbox`. Review
   `pending`, `provisioning`, the database size against the 350 MB gate, spare
   connections (at least 10) and `plan_digest`.
2. Dispatch `operation=apply` with that `reviewed_digest`. Apply refuses when
   the plan differs from the one reviewed, including after a new `main` commit.
3. For production, plan with `environment=production` and confirm
   `sandbox_proof: true`. Apply with the digest and
   `production_confirmation` set to `apply gemini schema to production`.

The proof is read live from the sandbox ledger with the sandbox recovery login:
the same Studio commit, migration checksums and runner code must have completed
there, and the sandbox ledger must list exactly those migrations.

Records live in `gemini_ledger`, outside `gemini`, because Studio portable
recovery rejects unreviewed tables in its schema. A version unknown to the
pinned commit, a changed checksum or name, an out-of-order version, a ledger
written for another project, or unrecorded objects in `gemini` stop the run.
Apply compares the Chat catalog (structure, ownership, privileges, default
privileges, roles and memberships, never rows) before and after. A concurrent
Chat schema change also trips that check, so hold Chat releases during apply.

### MEGA handoff

`operation=handoff-on` and `handoff-off` set `gemini.mega_ownership.handoff_initialized`
for a cutover or its rollback. Each takes a fixed confirmation that the other
sync worker is stopped, refuses while an ownership marker is held, and `on`
also requires the published catalog. Repeating one changes nothing.

### Recovering from a partial apply

There is no automatic rollback and nothing should be dropped to retry.

- Each migration commits together with its ledger row. A failed one leaves no
  trace, and earlier ones stay. Keep Studio writers off the database, fix the
  cause, run `plan` again and apply the new digest. Only the remainder runs.
- A migration that already committed is immutable. Correct it with a new, later
  migration in Studio and move the gitlink.
- The ledger schema and backlog login may exist after a failed run. The next
  plan omits them. A backlog password is not changed by a later run.
- If every migration applied but verification failed, no completion is recorded.
  Correct the reported privilege or setting through review, then plan and apply
  again with nothing pending.
- "The chat catalog changed during apply" needs investigation before any rerun.
- "The gemini schema holds objects that no ledger records" means someone applied
  SQL by another route. Review it; do not edit the ledger by hand to match.
- Size refusal during a migration rolls that migration back.

## Review, configure and confirm

1. Run `portal-databases` with `inventory` on reviewed main. It queries both
   existing free projects and reports database size, connection headroom
   and limits, aggregate runtime sessions, and managed schema/object counts.
   It validates existing logins and TLS. Review the Supavisor client limits,
   existing application pool usage and anticipated growth alongside these
   point-in-time server measurements. Each application pool must fit its own
   budget across active replicas, migration jobs and rollout overlap.
2. Before configure, record the inventory run and independent backup and restore
   verification on #495. Link the protected evidence and summarize backup time
   and custody, isolated restore method, aggregate reconciliation, recovery time,
   and the active Chat health check. Keep rows, dumps, keys, and DSNs private.
   Review both OpenTofu plans for the retained project identities.
3. Stage the new secrets and dispatch `configure` with the reviewed #495 comment
   URL. The protected environment reviewer checks the evidence before approval.
   The job repeats the preflight against both projects before reconciliation.
   Each project's grants and new roles commit together. Existing passwords,
   login options, search paths and data are preserved. If one project succeeds
   and the other fails, keep the clients on their current configuration,
   investigate the failure and rerun with the same staged credentials.
4. Verify the reported cross-role and API boundaries, run inventory again to
   confirm no roles remain to create, and verify Chat's running backend from the
   existing deployment. Record the workflow runs and health results on #495.
   The disposable PostgreSQL tests exercise two reconciliations, denial, default
   grants and a schema-scoped logical dump and restore. Hosted backup custody
   and independent restore are evidenced separately.

## Recovery

On a deployment regression, hold the new application release and restore its
last verified application configuration and secret references. Preserve all
roles, schemas, credentials and data for investigation. The Chat deployment
continues to use its existing production DSN.

If a free project pauses, hold writes and restore the same project from the
Supabase dashboard. Wait for `ACTIVE_HEALTHY` and verify enforced TLS, the
existing login and application health before enabling writes. Keep both
project identities and preserve independent backups. [Supabase project pausing](https://supabase.com/docs/guides/platform/free-project-pausing)
