# Private application databases

The two OpenTofu roots own the projects and TLS enforcement. Dispatch
portal-databases on reviewed main after provisioning. A disposable test
runs first, followed by independent transactions in the prod environment.
Use independent random runtime passwords in SUPABASE_BACKSTAGE_RUNTIME_PASSWORD
and SUPABASE_LLM_CHAT_RUNTIME_PASSWORD. Repeat runs reconcile the same managed
roles. Roll passwords only alongside a coordinated runtime secret update.
An unmanaged login or unexpected privileges stop the release.

Use the project-specific username suffix and session pooler port 5432 from
bootstrap.py. Use verify-full with the [Supabase database CA](https://supabase-downloads.s3-ap-southeast-1.amazonaws.com/prod/ssl/prod-ca-2021.crt).
Replace the CA before April 2031, checking the chain and hostname for both projects.
Each login can migrate objects inside its own private schemas. Leave those schemas
out of the Data API. Backstage needs schemaPrefix portal_ and ensureExists false.
The Chat connection uses chat followed by extensions. Verify the role and schema
on every new connection before importing data.

If a free project pauses, pause writes, preserve the existing data and restore
that project from the Supabase dashboard. Wait for ACTIVE_HEALTHY and verify
enforced TLS, private sign-in and the application schema before enabling writes.
Do not recreate a paused project or run data import as a recovery shortcut.

Before initial rollout only, dispatch one rehearse operation at a time. Keep
deployment held until the check passes. It requires a healthy free project
under 250 MB, no application tables, and no other active application sessions.
It checks the existing credential, pauses, waits for INACTIVE, restores and
verifies the same role, grants, TLS and vector behavior. If interrupted,
check the dashboard immediately and restore the same project. Never cancel a
pause drill in progress. Once populated, use the actual pause recovery procedure
above. See [Supabase pausing](https://supabase.com/docs/guides/platform/free-project-pausing).
