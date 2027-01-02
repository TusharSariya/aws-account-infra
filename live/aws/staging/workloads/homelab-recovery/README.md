# Homelab recovery storage

Dedicated OpenTofu deployment `aws-staging-homelab-recovery`, account
992382747916, us-east-1. Uses the existing encrypted S3 module and independent
state key `stacks/homelab-recovery/terraform.tfstate` in the existing AWS backend.
Pull requests plan this deployment in CI. After reviewing the plan, the `apply`
label triggers the existing OIDC-authenticated OpenTofu apply workflow. The provider lockfile
pins the resolved AWS provider. No secrets belong in tfvars or Terraform outputs.

The proposed bucket is `homelab-recovery-992382747916-us-east-1`:

- Versioning, SSE-S3 encryption for new uploads, retained legacy KMS keys,
  public-access blocking and TLS-only bucket policy.
- Object Lock enabled with 30-day GOVERNANCE retention. Object Lock cannot be
  disabled after enabling; sufficiently privileged users can bypass governance
  retention, so this is not protection against every account-administrator action.
- `bootstrap/`: durable rebuild inputs and client-encrypted Talos secrets, no
  automatic expiration. Keep the independent decryption key outside this bucket.
- `routine/`: 90-day current and noncurrent retention.
- `monthly/`: 365-day current and noncurrent retention.
- Put etcd/, kubernetes/, applications/ and host/ subdirectories beneath the
  applicable retention prefix. Lifecycle expiration is eventual; noncurrent
  retention starts when a version becomes noncurrent, not original upload time.
- Incomplete multipart uploads aborted after seven days. No archive-class
  transition that would delay bootstrap recovery.

Upload and restore IAM policies are separate. An optional Roles Anywhere upload
role attaches the upload policy and uses it as a permissions boundary; the
restore policy remains unattached. See [identity setup and certificate lifecycle](IDENTITY.md). Neither grants deletion or Object
Lock bypass. Upload policy permits SSE-S3 multipart uploads,
but no S3 GetObject or KMS access. The uploader uses a dedicated CA, trust anchor and exact certificate CN.
The existing ECR CA and role are not reused. An independently recoverable human
restore login remains required. No long-lived
access keys are created by this deployment.

The checked-in tfvars use `create_backup_identity = false`: start with the
[manual encrypted backup procedure](MANUAL-BACKUP.md) using the existing AWS
administrator login. No CA is needed. To enable automated identity later, set
`create_backup_identity = true` and follow [IDENTITY.md](IDENTITY.md).
From the repo root:

```sh
./scripts/infra.sh aws-staging-homelab-recovery init
./scripts/infra.sh aws-staging-homelab-recovery validate
./scripts/infra.sh aws-staging-homelab-recovery plan
```

Review the CI plan before adding the `apply` label, especially Object Lock's permanence and KMS recovery.
Creating the bucket alone does not complete disaster recovery. Pending work:
live identity enrollment and isolation checks; independently recoverable AWS login;
client-side encryption and independent key custody; encrypted upload/download
and restore test; explicit RPO/RTO; preservation of reviewed repository revision
and package/artifact inputs. CloudWatch capacity alarms have no notification
actions in the shared module; alert routing is separate work.

The shared module's new `object_lock_retention_days` defaults to null so existing
callers retain their current behavior. Never enable it on an unrelated bucket
without reviewing the irreversible change.

## KMS retirement - 2026-09-24

The owner authorized deletion of historical KMS-encrypted versions. Deleted 11
noncurrent recovery versions and 8 noncurrent PostgreSQL versions using exact
S3 version IDs through the audited AWS MCP API. Recovery deletions explicitly
bypassed governance retention; PostgreSQL has no Object Lock. These data versions
were owned by backup writers, not Terraform resources.

After deletion, ListObjectVersions and HeadObject confirmed all 6 recovery and
3 PostgreSQL current objects still exist with SSE-S3 and no KMS reference. Neither
bucket had incomplete multipart uploads. Current recovery Object Lock protection
and bucket lifecycle rules remain in place.

The existing OpenTofu root retires both dedicated KMS keys and removes KMS
permissions from upload, restore, etcd and PostgreSQL policies. The existing
30-day deletion window applies: AWS confirmed both keys in `PendingDeletion`,
with deletion scheduled for October 24, 2026 at 18:42 UTC. Scheduled keys stop
accruing key storage charges.
CodeArtifact's key is independent and remains enabled. The shared module retains
its default of creating a KMS key for other callers.

## Gemini Studio active object storage

`gemini_active_storage` defaults to null. Before opting in, confirm the scope
and budget in #444 and review a protected plan for additions only. Supply two
distinct public CA certificates and exact leaf common names for `web` and
`recovery`. Both identities default to disabled. The active bucket is separate
from the existing originals archive and rolling catalog backups. Retain the
archive, Google federation and MEGA credential paths. The optional `migration`
identity and the separate generation leaf are described in the
[Studio runbook](../../../../../docs/runbooks/gemini-studio.md#generation-leaf).

Use separate Roles Anywhere profiles with 900-second sessions. Enroll the web
signer through the protected Kubernetes secret path. Give the codec and sync
workloads access to the authenticated web endpoints they need. The existing
archive sync role still handles archive uploads. Keep the recovery signer in
independent operator custody. Send role coordinates and leaf material to their
approved destinations through the protected paths. Never publish private keys,
session material, object keys or credentials in Git, plan output or logs.

The web adapter sends a single `PutObject` with `If-None-Match: *`,
`ServerSideEncryption: AES256` and the base64 SHA-256 checksum. It stores opaque
keys under `v1/pending/` and `v1/active/`. Preserve the returned version ID and
verify the bytes and digest from that exact version before committing a
publication reference. After an ambiguous write or conditional conflict, use
HEAD to resolve the current version and verify it before accepting the retry.
Recovery reads only explicit versions from an independently protected manifest.

The lifecycle rule aborts incomplete multipart uploads after seven days.
Completed versions have no automatic expiry. Track abandoned objects and
storage growth against #444. Any later cleanup requires independent
verification of the replacement copy and proof that no catalog entry, job or
retained recovery point references the exact version. Keep those results
private and use a separately approved cleanup operation.

After authorization and the protected apply, allow 15 minutes for initial
versioning to propagate before writing. Verify with disposable bytes from each
eligible worker. Confirm an attempted overwrite leaves the previous
version readable, a bad checksum is rejected, and missing encryption and
conditional headers are denied. Check refreshed web credentials, wrong-subject
and cross-role issuance denial, unsigned and cross-app request denial, and
that neither role can delete or invoke S3 archive restore. Verify the recovery
role reads only known versions and independently confirm that the existing
archive and AI Chat continue to work. Record only redacted outcomes and obtain
a follow-up no-op plan before closing #445.

Rotate a leaf by adding the next exact CN for the same role, testing both
signers during overlap, deploying the next signer, then removing the old CN.
For rollback, switch Studio back to its retained legacy configuration and
disable the affected profile and trust anchor through a protected plan.
Allow existing sessions to expire before treating access as revoked. Keep the
bucket and its versioning configuration in state.

### Stage Roles Anywhere credentials offline

Create separate owner-only passphrase files for each issuer and leaf. Each file
contains one passphrase on its first line. From an offline operator session,
issue into new directories outside the repository on encrypted storage.

```sh
python3 scripts/gemini-active-storage.py issue --role web --suffix current \
  --directory "$CUSTODY/web" --issuer-pass-file "$PINS/web-issuer" \
  --leaf-pass-file "$PINS/web-leaf"
python3 scripts/gemini-active-storage.py issue --role recovery --suffix current \
  --directory "$CUSTODY/recovery" --issuer-pass-file "$PINS/recovery-issuer" \
  --leaf-pass-file "$PINS/recovery-leaf"
python3 scripts/gemini-active-storage.py public-input \
  --web-issuer "$CUSTODY/web/issuer.pem" --web-leaf "$CUSTODY/web/leaf.pem" \
  --recovery-issuer "$CUSTODY/recovery/issuer.pem" --recovery-leaf "$CUSTODY/recovery/leaf.pem" \
  --output "$CUSTODY/active-input.json"
```

Keep issuer keys offline. Store the recovery leaf and its separate passphrase
in operator custody. Import only the web leaf and its corresponding signer
into the protected web credential path when deploying it. The helper encrypts
both keys for custody and verifies each leaf against its dedicated issuer.
It uses 30-day leaves. Renew ahead of expiration and pass `--web-leaf` or
`--recovery-leaf` twice to stage exact old and new subjects during rotation.

After #444 and #445 approval, upload only `active-input.json` into the GitHub
`prod` environment secret `GEMINI_ACTIVE_STORAGE`. The JSON contains public CA
certificates, exact permitted common names and enable flags. Both profiles
are disabled unless `public-input` receives `--enable-web` or
`--enable-recovery`. Update the same protected input to disable issuance.

Ordinary pull request plans and applies exclude active storage and catalog
backup resources. They do not receive the protected inputs.

After enrollment is authorized, dispatch **Gemini storage rollout** on
`main` with mode `plan`. The protected job checks that effective input values
match the environment secrets, including when either input is absent. The
run summary lists resource addresses and actions with a review digest. Private
plan data stays in runner scratch and is removed after the job.

Review that run, then dispatch mode `apply` on `main` with its reviewed digest.
The job builds a fresh saved plan and compares the digest, including the
`main` revision, effective inputs and each change's before and after values.
Unrelated changes, drift, deletions, replacements and a changed digest stop
the rollout. After any code, input or plan change, review a new summary.
A missing secret after provisioning cannot delete enrolled resources. Retain
the protected inputs while those resources are enrolled.

### Stage catalog backup identities

Use the same offline process for private catalog backups. Issue three separate
issuer and leaf pairs with `issue --group catalog --role writer`,
`issue --group catalog --role monitor` and `issue --group catalog --role restore`.
Use independent custody directories and passphrase files for each pair. Keep
the restore key and its passphrase in operator custody.

```sh
python3 scripts/gemini-active-storage.py catalog-public-input \
  --writer-issuer "$CUSTODY/writer/issuer.pem" --writer-leaf "$CUSTODY/writer/leaf.pem" \
  --monitor-issuer "$CUSTODY/monitor/issuer.pem" --monitor-leaf "$CUSTODY/monitor/leaf.pem" \
  --restore-issuer "$CUSTODY/restore/issuer.pem" --restore-leaf "$CUSTODY/restore/leaf.pem" \
  --output "$CUSTODY/catalog-input.json"
```

Upload the catalog input as the separate `prod` environment secret
`GEMINI_CATALOG_BACKUP` when the approved backup deployment is ready. The
writer, monitor and restore profiles are disabled unless their individual
`--enable-*` flags are supplied. Catalog enrollment requires
`GEMINI_ACTIVE_STORAGE` in the same protected plan, with distinct issuers
across all five roles. Retain both secrets while catalog backup is enrolled.
Omitting either input cannot remove an enrolled role. Disable issuance by
setting the relevant flag to false while keeping its public configuration.
