# Gemini Studio on the primary worker

Check the active switches in `config/environments/kubernetes/homelab/gemini-values.yaml` before every rollout. The public repository contains only a private Git pointer. Authorized developers can run `git submodule update --init apps/platform/gemini-studio`. Change Studio on its private `homelab/kubernetes` branch, wait for the Homelab Studio workflow and copy all three digests from that same run. Check package visibility and anonymous denial. Update the gitlink and sourceRevision together. Public CI reads the index without cloning Studio.

## Conditions for rollout

* Studio runs on worker 01. Verify that the primary reports fresh Proxmox observations and that the coordinator sees both gateways. Keep the existing network acceptance and apply gates from #355. Publish the updated homelab-coordinator image using the existing private image workflow and pin the verified digest in coordinator-values.yaml before registering Studio. Follow [automatic server power](automatic-server-power.md) for the deployment hold, management reconciliation and recovery. Keep the primary held during migration.
* Read current available XFS bytes, project limits, thin pool data and metadata from the capacity collectors while the primary is awake. Require room for a retained 64 GiB claim after the existing reserve, the namespace budget, and current CPU and memory requests plus 4750m and 5632Mi. Recheck under a representative 4K batch. The Kubernetes quota alone cannot establish physical capacity.
* Back up the active tailnet policy. Give tag:k8s-operator ownership of tag:gemini. Grant only the owner's exact login to tag:gemini on tcp:443. Remove overlapping wildcard, group, network-range and legacy ACL access after reviewing the other services that depend on it. Check the effective policy with Tailscale's policy tests, including a denied non-owner and a denied tagged device. A narrow grant alone cannot override a broad grant. Keep Funnel unavailable. Verify identity headers from the operator and test a spoofed login from a denied device. Compare the gateway Lease before and after denial. The app must stay asleep. See [operator tags](https://tailscale.com/docs/kubernetes-operator/reference/tags).
* Keep Secrets out of chart values, manifests on disk, workflow output and state. Use the existing private main-cluster kubeconfig for all commands. Create resources in homelab-services. Provision gemini-ghcr as a dockerconfigjson pull Secret with read-only access. Set gemini-access key login to the exact owner login. Create independent random bearer tokens of at least 32 bytes for gemini-codec and gemini-transfer, both under key token. Rotate on a held host with admission closed.

## Identities

Use the actual project from the Mac Studio configuration. Store the Google root's local state in a protected working directory and back it up. Supply project and jwks_path to live/google/gemini-studio. Obtain the public JWKS using `kubectl get --raw /openid/v1/jwks` and compare the discovery issuer to the pinned issuer. Check the Vertex AI, STS, IAM and IAM Credentials APIs. Review the six-resource plan and apply separately. Convert the output to the projected ConfigMap.

```sh
tofu -chdir=live/google/gemini-studio output -json federation_config |
  jq '{apiVersion:"v1",kind:"ConfigMap",metadata:{name:"gemini-federation",namespace:"homelab-services"},data:.}' |
  kubectl apply --server-side -f -
```

Before rotating the cluster signer, upload the union of current and replacement public keys through the same root. Verify both key IDs, switch signing, test a newly projected token, wait until old tokens have expired and remove retired keys. Check the subject and audience and verify another service account cannot impersonate Studio. Validate regional Gemini streaming, attachments, Nano Banana edits and Imagen with the new identity and confirm actual billing eligibility before cutover. See [Kubernetes federation](https://cloud.google.com/iam/docs/workload-identity-federation-with-kubernetes).

The homelab-recovery root accepts gemini_archive with the existing bucket, public CA PEM and enabled flag. Use a separate issuer and a leaf with CN gemini-sync. Inspect the resolved trust anchor and policy before enabling. The gemini-remote Secret holds bucket, cert.pem, key.pem, config and a session. With `megaCmd: true`, mount the exported MEGAcmd session as `session`. The sync process copies it into private temporary storage. Never call logout on the shared session. Favorites stay in stars.json and catalog backups. To enable remote favorite sync and explicit starred imports, supply a dedicated MEGAJS session as `session.json` and set `megaCmd: false`. Use the returned ARNs in the AWS SDK config mounted in the sync worker.

```ini
[default]
region = us-east-1
credential_process = /usr/local/bin/aws_signing_helper credential-process --certificate /remote/cert.pem --private-key /remote/key.pem --trust-anchor-arn TRUST_ANCHOR --profile-arn PROFILE --role-arn ROLE
```

Test credential refresh and an upload of a unique disposable original. Confirm DEEP_ARCHIVE and content hash using the independent recovery identity. Exercise a bulk restore with that identity and compare the recovered SHA-256 before accepting backup. The sync role has GetObject on originals for HeadObject verification on lost acknowledgements. This also allows reading temporarily restored originals. Recovery requests belong to a separate operator. The sync role cannot request a restore or delete objects. See the [AWS credential helper](https://docs.aws.amazon.com/rolesanywhere/latest/userguide/credential-helper.html).

## Protected runtime credential delivery

Review the protected OpenTofu outputs and privately issue the exact role leaf
before preparing a bundle. Set only the matching repository `prod` environment
secret using a protected file piped to `gh secret set NAME --env prod < "$bundle"`.
The JSON bundle has exactly `bucket`, `trust_anchor`, `profile`, `role`,
`certificate`, and `private_key` string fields. Use the active bucket output
except for `archive`, which takes the `gemini_archive` bucket. For web and
generation use the `gemini_active_storage.identities.web` coordinates. For
writer and monitor use the corresponding `gemini_catalog_backup` coordinates
after the dedicated identities are provisioned. For archive use `gemini_sync`
and the enrolled `gemini-sync` leaf.

| Dispatch target | GitHub environment Secret | Kubernetes Secret |
| --- | --- | --- |
| `web` | `GEMINI_WEB_CREDENTIAL_BUNDLE` | `gemini-active-objects` |
| `generation` | `GEMINI_GENERATION_CREDENTIAL_BUNDLE` | `gemini-generation-active-objects` |
| `archive` | `GEMINI_ARCHIVE_CREDENTIAL_BUNDLE` | `gemini-portable-archive` |
| `writer` | `GEMINI_WRITER_CREDENTIAL_BUNDLE` | `gemini-backup-writer` |
| `monitor` | `GEMINI_MONITOR_CREDENTIAL_BUNDLE` | `gemini-recovery-monitor` |
| `portable-writer` | `GEMINI_PORTABLE_WRITER_CREDENTIAL_BUNDLE` | `gemini-portable-backup-writer` |
| `portable-verifier` | `GEMINI_PORTABLE_VERIFIER_CREDENTIAL_BUNDLE` | `gemini-portable-backup-verifier` |

In both delivery workflows below, `apply` takes the [apply lock](apply-lock.md) and stops
while anyone else holds it.

From `main`, dispatch **Gemini runtime credentials** with `plan` for the selected
target and review the redacted server dry run. Dispatch `apply` through the same
production approval gate. Apply repeats the dry run and uses the same in-memory
bundle. It creates or updates only the selected Secret in `homelab-services`.
An existing field ownership conflict stops the update for review. Record the
target and outcome without exposing the bundle. Delivery stages credentials
independently of the application release. Follow the reviewed role rotation
procedure and verify issuance before retiring the former generation. Keep
Google generation federation and all independent restore identities in
their separate protected custody paths.

The portable backup bundles use the `gemini_portable_backup` output
coordinates and the active bucket. The other Secrets that portable mode mounts
come from [Release Secret delivery](#release-secret-delivery).

## Release Secret delivery

**Gemini release secrets** creates or rotates one object per dispatch, from
`main` only, through the `prod` environment. Each run receives only the inputs
of its selected target.

| Target | `prod` environment secrets | Kubernetes Secret and keys |
| --- | --- | --- |
| `runtime-database` | `SUPABASE_GEMINI_PROD_RUNTIME_PASSWORD` | `gemini-studio-database`, `gemini-generation-database`, `gemini-sync-owner-database`: `url`, `ca.crt` |
| `backlog-observer` | `SUPABASE_GEMINI_PROD_BACKLOG_PASSWORD` | `homelab-platform/gemini-backlog-observer`: `url`, `ca.crt` |
| `backup-database` | `SUPABASE_GEMINI_PROD_RECOVERY_PASSWORD` | `gemini-portable-backup-database`: `url`, `ca.crt` |
| `backup-custody` | `GEMINI_PORTABLE_LEDGER_KEY`, `GEMINI_PORTABLE_VERIFY_IDENTITY` | `gemini-portable-backup-custody`: `ledger.key`, `verify.agekey` |
| `generation-api` | `GEMINI_GENERATION_API_TOKEN` | `gemini-generation-api`: `token` |
| `background` | `GEMINI_BACKGROUND_COMPRESSION_TOKEN`, `GEMINI_BACKGROUND_SYNC_TOKEN` | `gemini-background`: `compression`, `sync` |
| `portable-transfer` | `GEMINI_PORTABLE_TRANSFER_TOKEN` | `gemini-portable-transfer`: `token` |
| `portable-mega` | `GEMINI_PORTABLE_MEGA_SESSION` | `gemini-portable-mega`: `session` |
| `image-pull` | `GHCR_READ_USER`, `GHCR_READ_TOKEN` | `gemini-ghcr`: `.dockerconfigjson` |
| `owner-access` | `GEMINI_ACCESS_LOGIN` | `gemini-access`: `login` |

Objects are in `homelab-services` unless shown otherwise. Tokens and database
passwords are 32 to 256 URL-safe characters. The ledger key is 64 lowercase hex
characters. The verification identity is a dedicated age identity, never the
offline recovery identity.

Dispatch `plan`, review the object names, key names and actions, then dispatch
`apply` with the printed `plan_digest`. The digest is keyed, binds the revision,
the input values and the live object version, and reveals none of them. A
database target first signs in with the new value and stops if that fails. Apply
is a server-side apply that deletes nothing and then verifies the key names.
`backup-custody` is create-only: replacing the ledger key orphans the ledger and
its retained points.

An update never leaves a Secret missing, but it is not a full rotation:

- Environment-variable tokens are read at Pod start. Restart both ends together.
- A database role has one password. Changing it in the database stops new
  sign-ins until the Secret is applied and the Pods restart.
- The API, background and transfer tokens have no previous-token acceptance.
- An object first created by hand may report a field ownership conflict. Review
  it rather than forcing.

## Portable backup

`gemini-portable-backup` is a small Deployment on the always-on control plane. It
is disabled by default, never wakes a worker, and nothing in Studio waits for
it. Cadence, budgets, health and restore are documented in the private
repository's `docs/PORTABLE_DATABASE_RECOVERY.md`.

Objects live under `v1/catalog/portable/` in the versioned active bucket. The
writer can only create them, the verifier and restore identities only read, and
the bucket policy refuses their deletion and every other principal's access.
Versioning keeps an overwritten or delete-marked object recoverable. It does not
stop an administrator from changing the policy and deleting versions; there is
no Object Lock and no second copy.

Activation, each step reviewed on its own:

1. Issue three identities with `gemini-active-storage.py issue --group portable`
   and `portable-public-input`, set `GEMINI_PORTABLE_BACKUP`, and run the Gemini
   storage rollout. Keep it set afterwards.
2. Deliver `portable-writer`, `portable-verifier`, `backup-database`,
   `backup-custody` and `image-pull`.
3. The `gemini-portable-backup` volume is in the control plane's Talos patch and
   the storage guard requires it. Its PersistentVolume belongs to the always-on
   release through `geminiPortableBackupVolume.enabled`.
4. Confirm the control plane has 768 MiB of memory headroom.
5. The scrape job and alerts are part of main-cluster monitoring. Allow the four
   new objects in the Argo CD release checks, then set `portableBackup.enabled`, the image digest and the
   public recovery recipient.
6. Initialize the ledger once inside the Pod, run one capture, and restore it
   with the offline identity before relying on it.

### Generation leaf

Generation publishes objects with the same S3 calls as web, so it uses the web
role with its own key. Its subject starts `gemini-active-web-generation-`. Sign
it with the existing web issuer, add it as a second `--web-leaf` when preparing
the protected `GEMINI_ACTIVE_STORAGE` input, and roll out that input.

```sh
python3 scripts/gemini-active-storage.py issue --role web --suffix generation-a \
  --issuer-directory "$web_custody" --directory "$new_custody" \
  --issuer-pass-file "$issuer_pass" --leaf-pass-file "$leaf_pass"
```

### One-time migration identity

The optional `migration` entry in `gemini_active_storage` creates a disabled
role that can create, resolve and verify objects under one prefix and read
bucket versioning. It cannot delete, list or change the bucket. IAM cannot
require versioning on a write, so the stager must stop unless versioning reads
`Enabled`. The prefix is `v1/active` for production or `v1/active/sandbox` for
rehearsal. One identity serves one prefix at a time. The web role covers both.

Issue it with `issue --role migration`, then pass `--migration-issuer`,
`--migration-leaf`, `--migration-prefix` and, after review, `--enable-migration`
to `public-input`. No cluster Secret or workflow delivers this credential. The
operator keeps the key and supplies the stager a dedicated config containing a
`[profile studio-migration]` `credential_process` with
`--session-duration 900`. After migration, set `enabled` false through the
protected rollout. Keep the entry: that rollout rejects deletions.

## Two-pass migration

1. For the initial 64 GiB transfer, set enabled and migration true. Keep compact, expose, gatewayEnabled and syncEnabled false. Apply the application root. Only a network-isolated copy Pod and retained claim should consume primary storage. Verify the claim's node and disk.
2. Prepare the stage and run the transfer below. Keep the source path private. The stage contains personal data, including the review report. The transfer requires Python 3.11 or newer. It rechecks the destination, copies changes, quarantines removed files outside the live trees and verifies all SHA-256 hashes.

```sh
set -eu
umask 077
stage="$HOME/.local/share/gemini-homelab/stage"
python3 apps/platform/gemini-studio/cluster/migrate.py ../googleCloudAgentPlatformStudio "$stage"
python3 scripts/gemini-transfer.py "$stage" --kubeconfig "$KUBECONFIG"
```

3. Inspect review.json and failed jobs privately. Preserve unexplained extras. Stop the Mac app and all independent sync or backfill processes, check outstanding operations and repeat both commands. If the source count changed, review the difference before specifying --expected. Never use the old full database reset on this snapshot. Verify the keyword count, SQLite integrity, jobs, stars and chats.
4. Complete the inventory and catalog cutover below before starting the new web image. With the updated coordinator pinned, enable the gateway through homelab-management. Keep the hold while telemetry is unavailable. Set migration false and compressionReplicas to zero for the first web start. Keep ingress closed until access checks pass. Verify retained data before raising compressionReplicas to two. Enable sync only after confirming exclusive ownership of both remote destinations. Test generation, conditional archive delivery, MEGA retrieval, search, favorites and deletion through a temporary loopback port forward. Restore a fresh backup and complete the volume transition below. Enable expose last. Confirm https://gemini.tail2f646b.ts.net on the owner's device.
5. In MEGAJS mode, exercise MEGA upload, favorite/unfavorite conflicts and explicit import twice with a standalone starred fixture. Confirm handle deduplication and preservation of the standalone file. Stop an encoder mid-job and confirm a new token replaces the expired lease. Check dimensions, S2, sidecars and one publication per image.
6. Confirm the operator assigned only tag:gemini, the endpoint is tailnet-only and a tagged client cannot reach it. Release only the primary migration hold using its receipt. Confirm no shutdown during active work. Leave both tabs open through 30 minutes of genuine inactivity, check fresh independent drain acknowledgements and worker shutdown before web. Confirm the additional verified-off hour before mains retirement. Cold open, submit a draft while asleep and verify manual resubmission is required. Recheck retained hashes after recovery.

## JPEG XL catalog cutover

Run the following in the private Studio checkout on the workstation with the original storage configuration and a private working directory. The inventory expects the 7,026-image stage, its SHA256SUMS and a completed transfer. Keep this directory outside Git.

```sh
set -eu
umask 077
work="$HOME/.local/share/gemini-homelab"
mkdir -p "$work/verify-mega"
mega-find /banana/jpegxl-max/images --show-handles >"$work/mega.paths"
mega-get /banana/jpegxl-max/images "$work/verify-mega/"
node --import tsx cluster/reconcile.ts "$work"
# After reviewing the missing count and resolving conflicts
node --import tsx cluster/reconcile.ts "$work" --backfill
node --import tsx cluster/reconcile.ts "$work"
node --import tsx cluster/inventory.ts "$work"
```

For duplicate filenames, fetch each matching handle separately with `mega-get "H:$handle" "$work/$handle/"` into its own empty directory. The inventory selects one matching content hash. Review duplicate nodes manually and leave unrelated nodes alone. Keep the original stage immutable. Compare a sorted `find generated-images saved-chats -type f -exec sha256sum {} +` inventory from /data with the stage manifest to avoid idle timeouts during a silent checksum pass.

Copy catalog.sqlite into /data/catalog.new in the isolated pod. Verify both its SHA-256 and the old database hash against the workstation. Save the old database as /data/before-jxl.sqlite and atomically rename the new file into /data/generated-images/library-index.sqlite. Never repeat the original transfer against the live catalog. Confirm the restored backup and the count of unique verified handles before running the following from the infrastructure repository.

```sh
kubectl -n homelab-services exec -i gemini-migration -- node - <scripts/gemini-evict.cjs
kubectl -n homelab-services exec -i gemini-migration -- node - --verified-restore <scripts/gemini-evict.cjs
```

The eviction pass rechecks local checksums and keeps pending work. The web pod stores only verified JPEG XL data under /cache. Removing that emptyDir is safe. Ordinary downloads use `?download=1`. The standard image URL returns native JPEG XL to clients accepting image/jxl and PNG otherwise. Missing thumbnail sizes use another local size. Never use a gallery request to rebuild an entire thumbnail collection.

## Pre-migration inventory

Use the [Gemini Studio inventory procedure](gemini-inventory.md) to establish a read-only baseline before changing storage or placement.

## Backup and recovery

The scheduled and pre-drain catalog receipts cover SQLite, saved chats,
favorites and selected metadata. They omit pending original and encoded
payloads. Keep both claims available for rollback and use the full recovery
procedure below to validate a protection point for the active claim before
moving Gemini data or changing writers.

### Full active-claim recovery

Use the reviewed procedure in the private Studio checkout under
`cluster/full-recovery.md` for [#443](https://github.com/TusharSariya/aws-account-infra/issues/443).
Inventory the claims separately and record which volume receives writes.
Fence all writers and checkpoint SQLite before capturing the filesystem
boundary. Use the same boundary for the catalog and saved chats. Record the
application release and configuration revisions. Keep the age recovery
identity and required authentication and signing material in separate
protected custody.

Full-generation capture writes age-encrypted chunks under `v1/catalog/`
on the versioned Studio active-storage bucket using conditional Standard
uploads. It publishes an
immutable manifest with exact S3 version IDs only after S3 confirms all
chunks. Review the byte budget, versioning and lifecycle before use. Retain
the earlier verified recovery reference if a new capture fails.

Give the independent restore operator read-only version access. Restore
into a new directory on an isolated machine without the production mounts
or write credentials. Compare catalog integrity, chats, pending payload
hashes, remote references and deletion records with the private inventory.
Approve representative archive retrieval separately. Keep production and
historical claims fenced from rehearsal. Record sanitized evidence in
[#443](https://github.com/TusharSariya/aws-account-infra/issues/443).

### Protected FullBackup bootstrap

Enable the feature only after legacy Studio has transferred to Argo CD.
Install the reviewed destination patch permissions through the main-platform
release before the separate FullBackup application release. Its protected
no-op infrastructure plan checks the retained Helm inventory and required
backup credentials first. FullBackup mode and pod template changes trigger
the Recreate fence even when all image digests match. The protected release
claims the gateway drain and closes its Service before staging any backup
resources. It dry-runs all missing objects, creates the monitor at zero
replicas and verifies the same resource identities after Argo CD adopts them.

The drain token names the target revision. The gateway must publish fresh
zero-work telemetry after Argo and the serving pod identities converge.
The runner checks the exact web Pod's `/live` and drain status directly.
A FullBackup capture can extend a normal three-minute drain to at most
15 minutes when the gateway continues to report fresh background work with
no foreground work. The release reuses its token across Recreate so an
acknowledged first capture is only charged once. When the old process
already uses FullBackup, account for its pre-release drain capture as
well. After the drain clears,
the gateway Service stays closed until the same new Pod reports `/ready`.
The release hold remains in place if any verification fails.

For rollback, stop the Argo-owned monitor through the protected application
maintenance path and verify its Pods are gone. Restore the reviewed
disabled configuration under the same fence. Argo CD retains the four
tracked backup objects and the release verifies their identities and specs.
Keep the backup ledger, retained claims and object versions. After an
interruption, inspect the exact Argo revision, gateway Lease and closed
Service under the retained hold before attempting to resume or roll back.
A readiness failure can leave the release token cleared with the Service
still closed. Check the backend and its ownership before reopening.


### Scheduled protection

Stage a verified private web and sync release containing full-generation
support. Leave `fullBackup.enabled` disabled until the active inventory,
write barrier, budget and restore rehearsal are reviewed. Set the public age
recipient, maximum input and encrypted output bytes, and the three immutable
recovery configuration revisions. Keep the recovery private key off the
cluster. The dedicated backup writer verifies that its target bucket has
versioning enabled before uploading. Inventory all current and noncurrent
Standard versions, including prior attempts and fallback generations. Keep
both claims throughout rollout. Leave the historical archive bucket's
versioning and lifecycle settings as they are.

Preflight the finite allocation in the private procedure before enabling the
chart. Estimate the maximum raw and ciphertext bytes per generation and
reserve separate capacity for scheduled and pre-sleep attempts, including
failures. Include the existing shared usage and monitor LIST requests within
the bounds in [the durable storage decision](../plans/gemini-durable-storage.md).
The active thumbnails alone are about 1.04 GB. Sixty unchanged full captures
would write about 62.4 GB of thumbnail input before SQLite, chats or drains.
Use `fullBackup.incremental` only with the reviewed incremental release
and trial plan. It encrypts bounded chunks separately and reuses an exact
version only after the sync role confirms its length, checksum, storage
class and age. Replacements leave older versions available. Estimate the
first complete capture and the largest changed set from two fenced,
representative fixtures. A failed size, request, timing or restore gate
keeps automation disabled. Preserve retained objects.

A synthetic fixture with 1.04 GB of thumbnail input and about 137 MB of chat
files produced 235 encrypted chunks totaling 1.148 GB. One metadata edit
reused 234 exact versions and added one 7.30 MB chunk. The local disk-backed
versioned restore took 4.4 seconds. The modeled trial reserved 1.617 GB.
Use measured operator captures and real S3 restore timing before activation.

With the legacy app fenced, initialize the reviewed allocation once under
`recovery-budget/ledger.sqlite` on the active claim, outside the application
roots. An incremental trial reserves the generation attempt before version
checks and the worst-case sizes of all new chunks before the first upload.
A full capture reserves the complete generation. Both paths reserve each
state marker before upload. Ambiguous or failed attempts keep the reservation. Backup-specific S3 calls make
one SDK attempt. A fresh app process opens the existing ledger. Preserve it
independently across rollbacks and never recreate it to extend a trial.
When changing to the dedicated backup bucket, start with a fresh reviewed
allocation or reconcile the ledger against exact versions in the new
bucket. A receipt issued by the historical destination cannot establish
that a chunk exists in the dedicated bucket.

An enabled web process normally admits writes after its awake marker is stored.
See below for what happens when it cannot be stored.
The active timer runs at startup and after 12 hours. It fences web and codec
admission, waits for admitted writers, checkpoints SQLite and captures the
two durable roots. A coordinator drain remains pending through that capture
and until the quiesced marker confirms the exact completed generation. If
sleep is canceled, Studio stores a new awake marker before it resumes writes.
Images from before the fail-open change also block coordinated sleep while
capture keeps failing. Newer images fall back to the catalog backup, and only
its failure or an unreachable sync service holds the drain. Check
upload time and idle maintenance impact against the measured byte budget.

### When full protection is unavailable

Studio images built with the fail-open change keep serving when full backup
cannot run. An expired, unstarted or exhausted allocation, or a missing,
damaged or mismatched ledger, opens the database at once. An unreachable sync
service or a failing marker upload delays writes by 30 seconds first. Studio
then records that it is unprotected and keeps the daily catalog backup running.
Only images from before that change answer 503 once the allocation has expired.
Check the running web digest before assuming either behavior.

### Backup status alerts

Prometheus scrapes `/metrics` from the web telemetry port through the
`metrics` port of the `gemini-studio` Service. The Service port, the web
ingress rule and the monitoring scrape exist only with `fullBackup.enabled`.
The same pod listener serves `/activity`, and NetworkPolicy cannot filter by
path, so Prometheus can reach both. `/activity` accepts a drain token. Keep
the scrape on `/metrics`.

Studio sleeps with its worker. The alerts read values that Prometheus carries
forward from the last scrape, so an alert can describe the state before sleep.
Wake Studio to refresh it, including after a renewal.

| Alert | Meaning | Action |
| --- | --- | --- |
| `GeminiStudioBackupUnprotected` | The last scrape reported no full backup protection: an unconfirmed awake marker, a failed capture or an unusable allocation. New work may have no full recovery point. | Wake Studio. Check the sync service, the backup identity, S3 and the ledger allocation. It clears after a scrape reports protection restored. |
| `GeminiStudioBackupAllocationEnding` | The allocation ends within 24 hours. | Renew it as below. |
| `GeminiStudioBackupAllocationEnded` | The last known allocation end has passed. No further full capture is possible until renewal. | Renew, wake Studio and confirm a new full completion. |
| `GeminiStudioBackupStatusNotScraped` | The backup monitor reports, but Prometheus has no Studio status target. The three alerts above are blind. | Install the rendered monitoring manifests, restart Prometheus and check the Service `metrics` port. |

`GeminiFullBackupUnhealthy` and `GeminiBackupMonitorUnavailable` are
independent and still apply. These alerts have known gaps. A scrape that
fails while the web Pod runs looks like sleep. A failure during the drain can
happen between the last 30 second scrape and power off, and then appears at
the next wake. Held values are lost with the Prometheus data, or after
monitoring is down for 47 hours, until Studio wakes again. Alertmanager only
has its private UI, so someone has to look at it.

### Renewing an allocation

The allocation is finite and never renews itself. Write a private plan for the
new work only, following `cluster/full-recovery.md` in the private checkout.
Keep `generationBytes` equal to `fullBackup.maxBytes` and keep the incremental
mode. Include everything the ledger already reserved in `retainedBytes` and
`usedAndReservedPutClass`. Wake Studio and hold the service worker. Run the
dry run against the ledger on the active claim first.

```sh
node --import tsx cluster/recovery-budget.ts renew "$private_plan" "$ledger_path" --dry-run
node --import tsx cluster/recovery-budget.ts renew "$private_plan" "$ledger_path"
```

Run both inside the web container, where `ledger_path` is
`/recovery-budget/ledger.sqlite` and `private_plan` is a temporary private copy
under `/tmp`. Review the dry run's totals before the second command. A rejected
dry run changes nothing. Never delete or recreate the ledger. A running writer
picks up the new plan. Keep the Pod awake for at least a minute so that
Prometheus records the new end. This command needs the same images as the
fail-open change.

### Installing the monitoring change

Argo CD does not manage monitoring. Regenerate and validate the manifests with
`monitoring/render.py` and `validate.py` under `kubernetes/platform/main`, then
use the gated `install.py monitoring` release described in that directory's
README. Prometheus has no reload endpoint and a ConfigMap change does not roll
the Deployment, so restart `deployment/prometheus` in `monitoring` afterwards
and confirm the loaded rules and targets. Changing `fullBackup.enabled` changes
the rendered monitoring manifests, so regenerate them in the same pull request
and install them again.

### Backup credentials

Review a protected plan with `gemini_catalog_backup` set to three entries
named `writer`, `monitor` and `restore`. The active storage stack must already
define its versioned bucket. Each entry takes one public CA certificate,
one or two exact role-specific leaf common names, and an `enabled` switch
that defaults to false. Use separate offline issuers for these roles. Keep
their private keys in protected custody. Sign each short-lived client leaf
with its corresponding issuer. Use a leaf common name beginning with
`gemini-catalog-writer-`, `gemini-catalog-monitor-` or
`gemini-catalog-restore-` as appropriate. Confirm the issuer fingerprint,
chain and leaf subject before staging. Keep private keys and credential
configuration out of Git and plan artifacts.

- The legacy sync Deployment mounts `gemini-backup-writer` at
  `/backup-identity`. The writer can check bucket versioning, create
  catalog objects conditionally, and verify exact incremental ciphertext
  versions. Legacy image archival and v1 catalog writes continue through
  the separate archive identity.
- The control-plane monitor mounts `gemini-recovery-monitor` at
  `/recovery-identity`. Its identity can list only `v1/catalog/full-`, read
  the current state and completion records, and verify exact encrypted
  object versions. Keep the decryption key outside the monitor.
- Give the separate restore operator an exact manifest key and version from
  the private recovery record. The restore identity can read exact
  completion and chunk versions. It has no current-object lookup, list,
  write, delete, or archived-original retrieval permission. Load its leaf
  and the age identity only on the isolated recovery workstation.

The writer and monitor Secrets each contain the bucket name, an AWS
`config` file, and their own leaf certificate and key. Stage them through
the protected credential workflow. The config uses the named profile
`[profile studio-backup]`, the bucket region, and the pinned
`aws_signing_helper credential-process`. Set the command's certificate and
key paths to the respective read-only mount and supply the profile, trust
anchor, and role from the matching OpenTofu output. Set session duration to
900 seconds. The restore operator uses the same config shape with private
local paths and points `STUDIO_BACKUP_AWS_CONFIG`, `STUDIO_BACKUP_AWS_REGION`
and `STUDIO_BACKUP_BUCKET` at the dedicated recovery profile and destination.
Review exact version read permissions and the planned
policy with IAM Access Analyzer before protected attachment.

Install the reviewed Prometheus discovery policy and confirm
`GeminiFullBackupUnhealthy` and `GeminiBackupMonitorUnavailable` in the
private Alertmanager UI. The monitor polls every 30 minutes with at most two
S3 LIST pages per poll. Account for exact-version HEAD checks as GET-class
requests. The monitor checks newly referenced chunks and repeats the check
after six hours, with a maximum of 384 chunks per manifest. Prometheus
separately detects a broken scrape or a stopped poll. The monitor reports a
verified quiesced generation as unchanged during sleep. Verify that all
versions referenced by retained completion records remain available. Alertmanager
in this environment has local UI routing.

An isolated fixture rehearsal verifies tooling. A live run still needs to
verify the real writer barrier, planned drain and freshness transitions, and
restore the exact completion version with a separate recovery operator.
Record evidence in #443 before accepting the 24-hour objective.

### First dedicated incremental recovery point

Keep both full backup switches off until the activation prerequisites are
verified. Record the exact running legacy web and sync pins, the active
`gemini-catalog` binding and the historical claim separately. Confirm
the existing dedicated Standard bucket is versioned and its retained
versions, lifecycle and shared requests are inside the reviewed S3 budget.
Preserve the historical archive configuration. Verify the independent
writer, monitor and restore IAM boundaries through their protected paths.
Stage only writer and monitor Secrets in Kubernetes. Keep the restore
identity and the age private key on separate recovery infrastructure.

1. Review a representative fenced inventory and initialize one finite
   incremental allocation. Budget the first complete capture, changed
   frames, schedule, pre-sleep capture, retries, markers, exact-version
   verification, and one Standard restore. Match the ledger generation
   ceiling to the intended `fullBackup.maxBytes` value. Use the private
   `cluster/recovery-budget.ts plan` and `initialize` commands. Keep the
   private plan and any pre-existing ledger and retained versions intact.
2. In a separate reviewed maintenance operation, hold the service worker
   and fence writers. Use the protected Gemini recovery ledger initialization
   plan and reviewed-digest apply from the disabled main revision before
   merging the activation values. It uses the approved
   image in a disposable Pod confined to `gemini-catalog`'s
   `recovery-budget` subpath to initialize the ledger
   at `recovery-budget/ledger.sqlite` under UID and GID 1000. The disabled
   web pod does not mount that subpath. The enabled process needs the
   existing ledger for full backup, and older images need it to start. Verify the exact active claim, mode and
   ownership. Keep the historical claim out of the Pod and avoid mounting
   the catalog or chat tree. Remove the disposable Pod before activation.
   If the ledger already exists or initialization was interrupted, reconcile
   it privately before proceeding.
3. Review the gateway fence before changing the application values.
   Enabling FullBackup triggers the protected Recreate fence for the web
   and sync Pod templates even with those same images. The release acquires
   the drain and closes the gateway under the worker hold before staging
   the monitor. Budget the capture the new web process performs while
   parked. Set the approved public age
   recipient, byte limit and the three immutable recovery revision fields.
   Record the actual applied Argo revision separately. Keep legacy and
   compact mode. Verify writer and monitor delivery, the lifecycle and
   retained bindings, the web process's awake marker and `/ready`, and
   independent monitor metrics. The chart's web `/live` probe can pass
   while the app still refuses writes. A healthy Argo Application alone
   does not establish a completed backup. Monitor polling can take 30
   minutes to observe the first completion.
4. Follow `cluster/full-recovery.md` in the reviewed private proof
   checkout. The monitor operator selects the first incremental completion
   key from the approved window and records its exact version and manifest
   checksum in a private handoff. An independent restore operator uses the
   version-only identity and age key on a separate host with no production
   claims or application writer. Restore once into a new directory on
   encrypted storage, then compare application state against the reviewed
   capture inventory with outbound access disabled. Keep object keys,
   version IDs, raw hashes and application records in private custody.
   Record only sanitized counts, integrity results and elapsed time.
5. Before allowing scheduled sleep, verify that a normal drain produces a
   fresh quiesced marker with the exact completed manifest version, that
   the monitor independently verifies the retained versions, and that a
   subsequent wake resumes through a confirmed awake marker. Keep the
   worker held if protection or the write barrier is uncertain. Complete
   #443 acceptance only after the isolated restore, independent alerts,
   and capture and drain timing are all verified.

Keep prior recovery point references, both claims and the ledger if the
trial fails or its allocation expires. Use the protected monitor stop and
disabled-configuration rollback procedure above. Historical archive
retrieval requires separate approval.

The activation values bind the verified Studio release in
`fullBackup.sourceRevision` and the reviewed release guard commit in
`fullBackup.infrastructureRevision`. Compute `fullBackup.configRevision`
from the entire parsed production values file with only that field
removed. Serialize to UTF-8 JSON with sorted keys, compact separators and
no trailing newline, then hash those bytes.

```sh
uv run --no-project --with PyYAML==6.0.3 python - <<'PYCODE'
import hashlib
import json
from pathlib import Path

import yaml

path = Path("config/environments/kubernetes/homelab/gemini-values.yaml")
values = yaml.safe_load(path.read_text())
values["fullBackup"].pop("configRevision", None)
config = json.dumps(values, sort_keys=True, separators=(",", ":")).encode("utf-8")
print(hashlib.sha256(config).hexdigest())
PYCODE
```

The activation change carries `PENDING_NEW_STUDIO_RELEASE` in place of the
release values. Its tests and chart render fail until they are filled.
Publish the fail-open Studio build, keep its `studio-release` artifact private
and run the following with the full commit of the reviewed release guard. It
fills `sourceRevision`, the three image digests, the gitlink and the three
revision fields, including `configRevision` as defined above.

```sh
uv run --no-project --with PyYAML==6.0.3 python scripts/gemini-fullbackup-fill.py \
  "$private_dir/studio-release.json" --infrastructure-revision "$release_guard_commit"
python3 kubernetes/platform/main/monitoring/render.py
```

Rerun it after any other edit to the values file. Commit the values, gitlink
and rendered monitoring manifests together. Merge, then install monitoring as
described under Installing the monitoring change.

### Catalog-only recovery

The sync role writes conditional encrypted Standard objects under v1/catalog/. OpenTofu expires only that prefix after 30 days. One completed JSON manifest references all SHA-256 checked chunks of a gzip tar bundle. Ignore incomplete bundles. Daily backup runs when Studio is awake. A fresh snapshot gates each coordinator drain. Keep the retained PVC for pending source and encoded bytes.

Run these operations in the private checkout with an independent S3 recovery profile and S3_BUCKET set. Use a new restore directory. Inspect pending uploads against the retained volume before starting any workers.

```sh
node --import tsx cluster/recover.ts catalog "$manifest_key" "$restore_dir"
node --import tsx cluster/recover.ts request "$original_name"
node --import tsx cluster/recover.ts status "$original_name"
node --import tsx cluster/recover.ts fetch "$original_name" "$new_path" "$restore_dir/generated-images/library-index.sqlite"
```

Bulk restoration is asynchronous and can incur retrieval and temporary storage charges. Fetch verifies the original against the catalog. Restore thumbnails from the retained copy or run the following once the restored web and sync services are ready. This may download the entire JPEG XL collection.

```sh
kubectl -n homelab-services exec deploy/gemini-studio -- node --import tsx cluster/rebuild-thumbnails.ts
```

## Moving to the 10 GiB claim

Measure the working set and backlog. Keep the primary held, close ingress and verify a fresh catalog restore. Drain all queues before copying. Set `compact: true` and `migration: true` with both `syncEnabled` and `expose` false. Apply the application root and wait for the web, compression and sync pods to exit. The isolated migration pod mounts the original gemini-data at /data and the new empty gemini-catalog at /catalog.

```sh
kubectl -n homelab-services exec -i gemini-migration -- node - <scripts/gemini-compact.cjs
```

This one-time copy requires 7,026 live entries, a completed backup and no pending files. It checks SQLite integrity and verifies each copied file by SHA-256. Investigate any mismatch before continuing. Keep `compact: true`, set `migration: false` and `syncEnabled: true`, then apply again. Confirm the web pod mounts gemini-catalog, its empty cache repopulates on demand, and all handles and archive receipts remain present. Preserve the old 64 GiB claim and Mac library for rollback. Once the new claim has accepted writes, the old claim is a historical snapshot.

## Rollback

Hold the primary, disable ingress and drain active work. Stop all cluster writers and snapshot the retained claim before restarting any Mac process. Reconcile post-cutover changes and queued paths in a separate restore copy, including new stars and saved chats. Keep the original Mac copy intact. Verify no web or sync Pod can restart by keeping the release in migration mode with sync and ingress disabled. Restore from the verified copy and enable one Mac writer. Keep the claim and manifests until rollback acceptance.

### Legacy image releases

The protected legacy Recreate release supports one reviewed image update at a
time under the service-host power hold. Before changing the Argo revision, the
release checks the healthy current Application and the exact no-op
infrastructure plan. It verifies that the three ready workload groups belong
to their existing Deployments and that web and sync each have one ready
Service endpoint.

The release claims the gateway Lease with a run-owned `parked:` token. It
requires fresh transport and Studio acknowledgements from the same ready
gateway pod, with zero active requests, runs, pending work and background
work. It then fences the gateway Service and waits for its endpoints to clear.
The coordinator preserves the parked token while the rollout runs. Studio
remains closed until Argo reports the reviewed revision healthy, the retained
claim bindings match, the new pods and endpoints pass verification and the
new web process acknowledges the drain. The release clears only its own token
and restores only the original selector. The legacy gateway does not count
passive HTTP reads without the Studio action header. Those responses can be
interrupted by Recreate. Ensure external MEGA writers are stopped before the
rollout because this gate verifies the in-cluster sync owner.

On interruption or ambiguous ownership, use the retained power hold for the
affected workflow run. The Lease's `parked:gemini-release:` prefix includes
the run ID. Check the recorded Argo operation, gateway Lease owner, fenced
selector, tracked Deployments and protected bindings before resuming or
rolling back. Reopen the gateway only after a verified release or rollback.

## Portable cutover

`Protected Gemini Studio portable cutover` (`gemini-portable-cutover.yml`, run from
`main`) moves Studio from SQLite and files on worker 02 to PostgreSQL and S3, and
back. It is off. Every mutating operation needs `enabled: true` and a fresh `id` in
`config/environments/kubernetes/homelab/gemini-cutover.yaml`. Progress is recorded
in ConfigMap `homelab-platform/gemini-portable-cutover`. Rerunning an operation
resumes it. A red run is never success: `WAITING` names the next human step, and
`STOPPED` keeps every hold and fence. `operation=status` prints the stage.
Every operation except `preflight` and `status` takes the [apply lock](apply-lock.md),
`rollback` too. If a pull request holds it, the run stops before changing anything, and
only the owner can release it. The lock is free again between operations.

Protected secrets in `prod`: `GEMINI_STUDIO_RELEASE_RECEIPT` (the build's
`studio-release.json`), `GEMINI_CUTOVER_PUBLICATION`, and, only for a late
rollback, `GEMINI_CUTOVER_ROLLBACK_EXPORT`.

### Full claim backup during the cutover

Full backup is a legacy feature, and the chart refuses it in portable mode.
The portable values must set `fullBackup.enabled: false` and
`fullBackup.incremental: false`; preflight fails if they do not. The mode to
restore is read from the live legacy Deployment at the freeze.

- With legacy full backup on, the freeze drain may run a capture. It gets the
  same bounds as an ordinary release: 180 seconds, extended to at most 15
  minutes while the gateway keeps reporting fresh background work and no
  foreground work. A stalled capture stops the freeze with the fence in place.
  The final drain of a rollback allows the same for the restored Studio.
- After the drain, the freeze stops the legacy writers and then
  `gemini-backup-monitor`. It records the monitor's replicas and template and
  the identity of all four retained objects: ConfigMap `gemini-full-backup` and
  the monitor Deployment, Service and NetworkPolicy. A changed, missing or
  foreign object stops the cutover.
- The portable sync does not render the four objects. They are marked
  `IgnoreExtraneous` and `Prune=false,Delete=false`, and Argo CD lists them as
  requiring pruning. Never prune or delete them, the backup ledger or the
  claims.
- A rollback starts Studio web first and the monitor afterwards. Its legacy
  sync ignores the monitor replicas, then restores the recorded Application.
- If full backup had been turned off earlier and the four objects were kept,
  the monitor stays stopped, and after a rollback from a synced state they stay
  marked as above.

No recovery point of the portable database or objects is made by this backup.
The application repository has a separate scheduled PostgreSQL backup, but this
chart does not deploy it.
The last legacy capture does not contain anything written after the switch. The
monitoring rules still expect the legacy monitor, so
`GeminiBackupMonitorUnavailable` and the Studio backup status alerts should be
expected to fire or go blind while Studio is portable.

### Before the window

1. Merge `portableRelease.sourceRevision` and the four image digests into
   `gemini-values.yaml` with `portable` still false. The source revision must be
   the infra gitlink, and therefore also the legacy `sourceRevision`.
2. Provision the Secrets and ConfigMaps the preflight names, the queue
   ServiceAccounts and `geminiJobs.enabled: true`.
3. Merge the switch (`enabled: true`, `id`, `portableGateway: false`) and dispatch
   the management apply. This only adds the coordinator's `studioPlacement` RBAC.
4. `operation=stage` creates the portable Argo RoleBinding and the inert Job
   template ConfigMap. Deploy the dispatcher with that ConfigMap's UID, the
   template checksums and every `maxOutstanding` value at 0.
5. `operation=preflight` until every line says PASS. It changes no workload; its
   database check creates one short-lived read-only Pod and NetworkPolicy. A new
   database is expected to be empty here: the final publication cannot exist yet.

### In the window

Merge the reviewed portable values (`portable: true`; `migration`, `compact`,
`expose`, `syncEnabled`, `megaCmd`, `fullBackup.enabled` and
`fullBackup.incremental` false). In the same change run
`python3 kubernetes/platform/main/monitoring/render.py` and commit
`monitoring/resources.json`, which follows the backup setting; `validate.py`
fails otherwise. Switch with no queued compressions: one that is
queued at the switch and then rolled back can create a second MEGA copy. While
the switch is on, ordinary application releases skip Studio. Do not run a
management apply until asked. Times are estimates that no live run has measured. The publication approval
expires one hour after review, so have the staged objects ready first.

| Step | Who | Expected | Studio users see | AI Chat |
| --- | --- | --- | --- | --- |
| `freeze`: hold, wake both workers, preflight, fence, drain (and any capture), stop writers and backup monitor | workflow | 5-30 min | Unavailable from the fence on: first a "starting" 503, then an ingress error | Unaffected; both workers are held awake |
| Publish the final catalog with the printed `writerFenceDigest`, set `mega_ownership.handoff_initialized = true`, store the publication record | operator | 15-60 min | Unavailable | Unaffected |
| `activate`: verify receipt, sync stopped portable manifests | workflow | 2-15 min | Unavailable | Wake and sleep decisions pause until the next step |
| Merge `portableGateway: true`, dispatch the management apply | operator | 5-15 min | Unavailable | Decisions resume |
| `activate`: start web, owner access and integrity checks behind closed ingress | workflow | 5-25 min | Unavailable | Unaffected |
| Raise the dispatcher caps with a management apply | operator | 5-15 min | Unavailable | Unaffected |
| `activate`: check admission and failed Jobs, reopen, release the hold | workflow | 2-5 min | Available | Unaffected |

The publication record is JSON with exactly: `version` (1), `sourceDigest`,
`stageDigest`, `writerFenceDigest`, `recoveryProofDigest`, `rollbackProofDigest`,
`catalogChanges`, `chats`, `images`, `jobs`. Set `handoff_initialized` with the
`gemini-schema` workflow, `operation=handoff-on` after the catalog is published
and the legacy sync Pod is gone, or `handoff-off` when a rollback asks for it. The database receipt does not store
the writer fence, so that binding rests on the operator's record plus the
observation that the database was empty at the freeze.

### Updating Studio after the cutover

Argo CD never synchronizes portable Studio from an ordinary release. The merge
run only announces the change, and `operation=status` reports it as not deployed.

1. Apply any schema release first. It must also work with the running version.
2. Merge the new gitlink and `portableRelease` pins, and set the
   `GEMINI_STUDIO_RELEASE_RECEIPT` secret to the matching build receipt. If the
   Job templates changed, include the new `studioRevision` and `templateSha256`
   in `coordinator-values.yaml` and dispatch the management apply. The
   dispatcher starts nothing until its settings match the deployed templates.
3. Dispatch `operation=update`. It verifies the render, pins and receipt while
   Studio still serves, then closes ingress, drains, stops every role,
   synchronizes the stopped release, repeats the web checks and reopens.
4. After an interruption dispatch `operation=update` again. It says when
   `operation=activate` is the next step. If the new version does not start,
   ingress stays closed: merge a revert or a fix and dispatch `operation=update`.

### Abort points

| Stage | State | To abort |
| --- | --- | --- |
| `holding` | Nothing fenced | `rollback`; the same id can be reused |
| `fencing`, `drained` | Legacy stopping behind a fence | `rollback` restarts legacy. It needs the release-ci token if the monitor already stopped; the workflow supplies it |
| `frozen`, `publication-verified` | No writer anywhere | `rollback`; reset `handoff_initialized` when asked |
| `syncing`, `synced` | Portable objects stopped | `rollback`, then `portableGateway: false` and a management apply when asked, then `rollback` again |
| `web-starting`, `web-ready`, `verified`, `background-ready` | Portable running, ingress closed | Same. Background results derived from the frozen files are discarded |
| `reopening`, `complete` | Users may have written | `rollback` refuses. `quiesce`, export the later writes, then `rollback` with the manifest |

A second attempt after a publication needs a new `id` and an empty database.
Rollback needs the database reachable: it proves what was written and that the
MEGA claim is released. `quiesce` closes ingress, suspends the dispatcher, lets
running Jobs finish and stops every portable role; `activate` reverses it while
nothing has been rolled back. Set `geminiDispatcher.enabled` false after a
rollback. After it completes, merge `portable: false` and the switch `enabled: false`,
`id: ''`, restore the reviewed `fullBackup` values and render monitoring again.
The retained PVCs and PVs are never modified.

The export manifest is JSON with exactly: `version` (1), `cutoverId`,
`sinceCatalogGeneration` (the publication's `catalogChanges`),
`throughCatalogGeneration`, `jobs`, `jobEvents`, `generationRequests` (current
database counts after `quiesce`), `exportSha256`, `reviewedAt` (Unix seconds, at
most one day old), `reviewer`, and `legacyWillNotContainLaterWrites: true`.

The exporter is `cluster/migration-rollback.ts` on `homelab/kubernetes` in the
private application repository. A checkout older than that change, including the
revision pinned here when this was written, does not have it. After `quiesce`:

```sh
node --import tsx cluster/migration-rollback.ts export <env> <run> <export-dir> <cutover-id> <approval> [digest]
node --import tsx cluster/migration-rollback.ts verify <export-dir>
node --import tsx cluster/migration-rollback.ts convert <export-dir> <new-directory>
```

`<env>` is `production` or `sandbox`, `<run>` is the migration run directory and
`<approval>` the object approval file. Run `export` without a digest to see what
it would read, then again with the reviewed approval digest. The export leaves
`reviewer` and `reviewedAt` empty in `manifest.json`; the operator fills them
after review and stores that file as `GEMINI_CUTOVER_ROLLBACK_EXPORT`.
`convert` writes the later items in the old file layout. No tool merges the
converted files into the old Studio data yet, so a rollback after reopening
serves legacy without the later writes until someone merges them by hand.
