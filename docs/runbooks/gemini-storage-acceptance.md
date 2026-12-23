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

## Protected read-only database proof

Use the **Protected Gemini physical database canary** workflow from protected
`main`. The approved sandbox Gemini runtime password is the only database
credential supplied. Keep production, recovery, migration and administration
credentials out of the proof. Arrange for both genuine workers to be awake,
schedulable and idle enough for the fixture. The workflow does not wake or
uncordon them.

1. Dispatch `plan` with a fresh 32-character lowercase hexadecimal run ID.
   Review the pinned private image, public session-pooler IPv4 list and
   digest. The plan includes the exact probe code and checked-in Supabase
   CA. It stages no Kubernetes resources and references the existing image-pull Secret by name.
2. Dispatch `apply` for the same reviewed revision, run ID, digest and
   `poolerAddresses` list through the protected environment. DNS changes
   invalidate the review. The pods use the real pooler hostname with
   reviewed host aliases, deny ingress and DNS, and permit egress only to
   those IPv4 addresses on TCP 5432. Pods use a unique run label in
   `homelab-services`. The runner fails closed if existing Service,
   NetworkPolicy or Cilium selectors can affect the proof. The two
   workers run sequentially.
3. Record the aggregate checks and connection times for both workers.
   The canary requires verified TLS, rejects the wrong hostname and CA
   during TLS using synthetic credentials, and checks the actual login,
   configured role limit, and Gemini access in a read-only transaction.
   It checks Chat and Backstage schema access with PostgreSQL privilege
   predicates. It retrieves no application rows and does not saturate the
   pool to test the configured connection limit.

The runner creates run-scoped Pods and one immutable runtime Secret in
the existing services namespace. It cleans them up with observed UID and
resourceVersion preconditions. The run-labeled policies and public probe
configuration may remain for review. The Pods reference the existing
`gemini-ghcr` image pull Secret by name. The runner never retrieves,
copies or modifies it. Audit the run-scoped runtime Secret after any
interruption with uncertain cleanup before retrying.
Keep credentials, connection strings, raw logs and node identifiers outside
public evidence. A failed proof leaves production rollout gated.
