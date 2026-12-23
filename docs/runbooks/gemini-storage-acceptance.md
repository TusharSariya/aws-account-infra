# Disposable Gemini storage acceptance

Run this rehearsal before the protected #445 storage rollout. It uses an internal Docker network with PostgreSQL and an S3 emulator. Both named worker clients exercise the same fixture. They represent the two worker roles without accessing physical hosts or real cloud endpoints.

Use an existing clone of the private Studio repository and a reviewed commit with the scoped migrations. The runner reads the SQL from that commit and applies it through the restricted migration login. It does not grant database-wide CREATE to the migration login. It also does not copy local repository environment files. The PostgreSQL and LocalStack images must already be in the local Docker image cache. The runner uses `--pull never`.

```sh
python3 scripts/gemini-storage-acceptance.py \
  --studio-repo /path/to/private/studio-clone \
  --studio-ref REVIEWED_STUDIO_COMMIT
```

The runner creates fresh synthetic credentials and removes its containers, anonymous volumes, internal network and temporary files. Output contains the Studio revision and aggregate outcomes.

## Evidence boundaries

- Both worker clients use PostgreSQL `verify-full` for migration/runtime/recovery checks. The fixture checks name and CA mismatch, cross-application and anonymous-style roles, recovery write denial, runtime DDL denial, atomic gallery projection and rollback with scoped logins, the four-connection ceiling, reconnection, and replacement versus expired or retired credentials. [PostgreSQL TLS verification](https://www.postgresql.org/docs/current/libpq-ssl.html)
- Both worker clients conditionally upload synthetic S3 objects, verify exact-version bytes and reject an overwrite. The emulator checks object behavior. The mocked OpenTofu policy tests separately verify private bucket settings, issuer and subject separation, scoped recovery/version access and the archive action allowlist, which excludes deletion and restoration. [S3 conditional writes](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html) · [Roles Anywhere trust policy](https://docs.aws.amazon.com/rolesanywhere/latest/userguide/trust-model.html)
- The rendered chart contract limits object, database, archive and federation secret references to their consuming workloads. The worker Jobs use private RPC credentials. The application pods have no migration or recovery mount in the default portable render.

Run the policy tests with a local backend-disabled init and the mocked test files.

```sh
tofu -chdir=live/aws/staging/workloads/homelab-recovery init -backend=false
tofu -chdir=live/aws/staging/workloads/homelab-recovery test \
  -filter=tests/gemini-active.tftest.hcl \
  -filter=tests/identity.tftest.hcl
```

Protected activation still requires the exact deployment plan, both physical workers, the hosted Supabase session pooler, real IAM session and signer overlap tests, and live AWS denial probes against approved disposable resources. The fixture makes no changes to the retained archive or either Supabase project. Cleanup here only covers the disposable local services.
