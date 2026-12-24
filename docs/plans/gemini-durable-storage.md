# Gemini Studio durable storage decision

**Status: adopted.** Gemini Studio switched to this design on 2026-12-24. Its chats, library and favorites are in PostgreSQL, and its active files are in S3. The original data on worker 02 is kept untouched for rollback. The first backup of the real data was restored on 2026-12-24 and [matched the live database](https://github.com/TusharSariya/aws-account-infra/issues/443#issuecomment-8041837852). Loading a restored copy into Supabase and pointing Studio at it hasn't been rehearsed.

The rest of this page is the decision as written on 2026-12-23, before the switch. Its measurements, cost limits and acceptance targets are from that date. For how Studio runs now, see [the Studio runbook](../runbooks/gemini-studio.md). [Storage decision #444](https://github.com/TusharSariya/aws-account-infra/issues/444) · [Stateless Studio #441](https://github.com/TusharSariya/aws-account-infra/issues/441) · [Object stack #505](https://github.com/TusharSariya/aws-account-infra/pull/505).

## Durable layout

```mermaid
flowchart LR
    Owner["Owner via the private gateway"] --> Web["Studio web on an eligible worker"]
    Web --> PG["Private gemini schema in free production Postgres"]
    PG --> Queue["Durable jobs, leases and outbox"]
    Queue --> Jobs["Kueue batch pods with disposable scratch"]
    Web --> Active["S3 Standard pending and active versions"]
    Jobs --> Publish["Fenced publication through the Studio boundary"]
    Publish --> PG
    Publish --> Active
    Publish --> Archive["Existing S3 archive and MEGA"]
    PG --> Backup["Encrypted recovery generation"]
    Active --> Backup
    Backup --> Recovery["Independent read-only recovery operator"]
    Sandbox["Free sandbox Postgres"] --> Fixture["Disposable fixture and restore rehearsal"]
```

- PostgreSQL owns stable chat, message, library, favorite and deletion IDs. Preserve existing IDs. Order messages by durable position within a chat and enforce uniqueness in that scope. Unique operation IDs and an outbox committed with the state change deduplicate enqueueing, callbacks and retry. PostgreSQL records the admitted job's lease, attempt and fencing token. A stale attempt may complete computation, but its token cannot commit a result, advance a job or acknowledge a callback. Kueue admits compute. It does not own application state.
- S3 Standard holds newly accepted pending objects and the small set of active bytes needed immediately. Confirm checksum, size and exact version on conditional write before committing a publication receipt. Use the immutable version on reads and retries. Retain pending data until the authoritative successor can be verified independently. A tombstone makes a record unavailable and fences delayed jobs from republishing it. Keep object versions and prior receipts during migration and rollback.
- Existing originals, JPEG XL copies and receipts retain their current paths and handles. Preserve the S3 archive and MEGA authority for their respective bytes. A recorded handle or receipt establishes a pointer. Use previously verified retrieval evidence or a separately approved bounded sample to establish recoverability. A missing remote object is a recovery incident. Preserve the record and report the missing version or handle in private evidence.
- Store search source rows and metadata durably. Rebuild full-text postings from those rows, with a recoverable generation marker before switching the served index. Thumbnail regeneration is derived work. Reuse verified thumbnails or regenerate a bounded set on demand. Gallery requests do not initiate a bulk rebuild. Browser drafts, caches and worker scratch are disposable.
- Run web and jobs on eligible workers. Keep the lightweight gateway on the control plane and add zero always-on database processes on the laptop. Limit cloud object credentials to the reviewed web publication and operator recovery identities. Keep Google federation, archive delivery and MEGA identities separate. [Active object stack](../../live/aws/staging/workloads/homelab-recovery/gemini-active.tf).

## Capacity and isolation

The #495 follow-up verified both environments with unchanged project refs, distinct credentials, TLS and project health. Production retains the original AI Chat schema and login. Sandbox uses independent Chat and Gemini credentials. Backstage remains deferred (#483) and the production Portal login is disabled. The Gemini schema has separate migration, application and read-only recovery logins in each environment. The migration login owns schema changes (applied by the [`gemini-schema` workflow](../../platform/databases/README.md#gemini-schema-and-backlog-login), which also creates a two-connection backlog-view login that raises each app-role budget by two), the application login performs scoped DML, and production pods do not receive recovery or migration credentials. [Protected configuration and role verification](https://github.com/TusharSariya/aws-account-infra/issues/495#issuecomment-7975382508) · [Follow-up inventory](https://github.com/TusharSariya/aws-account-infra/issues/495#issuecomment-7975427883).

| Measurement | Production | Sandbox |
| --- | ---: | ---: |
| Observed database size | 15.6 MB | 11.1 MB |
| Provider database limit | 500 MB | 500 MB |
| PostgreSQL connections, including reserved | 60 | 60 |
| Reserved connections | 3 | 3 |
| Configured app-role budget | 20 | 30 |
| Gemini runtime / migration / recovery ceilings | 6 / 1 / 1 | 4 / 1 / 1 |
| Other client sessions sampled | 6 | 5 |
| Sampled headroom after subtracting reservations and the full app-role budget | 31 | 22 |

The residual connection counts are snapshots. Before migration, measure peak active and idle server sessions, client pooling, reconnect bursts, failed acquisition and Chat latency under concurrent use. Keep the production Gemini runtime pool at no more than four aggregate sessions at first, including overlap across replicas, and obtain migration and recovery sessions separately. Require at least ten unreserved slots at observed peak after accounting for all role ceilings and other sessions. Verify backend certificate and hostname with `verify-full` on both workers. Prove other app roles, the wrong environment and public API roles cannot access Gemini. Stop if a stage changes Chat behavior, privileges or credentials. [Capacity and isolated Chat restore](https://github.com/TusharSariya/aws-account-infra/issues/495#issuecomment-7975251008) · [Role definitions](../../platform/databases/bootstrap.py).

| Studio source measurement | Observed |
| --- | --- |
| SQLite catalog | 86,044,672 bytes with five fingerprinted tables |
| Library | 7,050 live entries and 7,051 storage records including one tombstone and recorded remote references |
| Job history | 4,414 completed compression jobs and 61,048 completed remote operations |
| Pending payloads | Zero observed original or encoded payloads in their active directories |
| Saved chats | 136,624 KiB of active files |
| Thumbnails | About 1.04 GB |
| Active manifest | 33,258 files with a reproducible logical fingerprint from read-only inventory |

The online inventory provides an aggregate baseline. Capture a new, consistent write-fenced generation before import. Compare pending job and lease state again, including remote-side duplicates and unknown writers. Missing payload bytes or mismatched inventory stop migration. Save only aggregates in the issue. [Live inventory #442](https://github.com/TusharSariya/aws-account-infra/issues/442#issuecomment-7975867218) · [Inventory procedure](../runbooks/gemini-inventory.md).

Stage the approved representative import and restore in isolation. Measure PostgreSQL table, TOAST, full-text index, job and outbox sizes separately after import, plus peak space during index rebuild and migration. Record queued bytes at peak and backup bytes across completed generations. Two dated finalized snapshots establish growth, with fresh samples for burst and version retention. Project 90 days using the highest measured sustained growth and add concurrent rebuild and restore overhead where they share an environment. Require the projected database peak in each environment to stay at or below **350 MB** including all applications. Size the initial dataset again after any schema change. SQLite and saved-file sizes alone cannot establish how much will fit.

Supabase Free allows two active projects and has 5 GB/month of uncached egress shared by the organization. Check actual dashboard usage and project health before each rollout. Forecast account-wide uncached use, including both apps and recovery, at no more than **3.5 GB/month** before migration. Projects may pause after a week of low activity. On an unavailable project, halt publication and preserve pending bytes and receipts. Recheck TLS, capacity, authoritative generation and Chat health after operator recovery. A pause drill is outside this decision. [Free plan and egress](https://supabase.com/docs/guides/platform/manage-your-usage/egress) · [Pricing](https://supabase.com/pricing) · [Project pausing](https://supabase.com/docs/guides/platform/free-project-pausing).

## Ordinary S3 cost bounds

Use the existing AWS account and a general-purpose S3 Standard bucket in US East (N. Virginia). The #505 configuration blocks public access, requires TLS, uses SSE-S3 and versioning, and aborts incomplete multipart uploads after seven days. Completed versions remain billable. Count all current and noncurrent versions, retries, listing and range requests. Use only approved free Supabase and ordinary small S3. No new paid SKU, paid certificate authority, storage upgrade or archival retrieval is part of this decision. [S3 pricing](https://aws.amazon.com/s3/pricing/) · [Reviewed object configuration #505](https://github.com/TusharSariya/aws-account-infra/pull/505).

AWS Price List API on 2026-12-23 UTC returned $0.023 per billing GB-month for S3 Standard, $0.005 per 1,000 PUT/COPY/POST/LIST, $0.0004 per 1,000 GET-class requests and $0.09 per GB for the first paid internet egress tier. The model charges all egress at that rate and assumes no account credits or free egress. Pricing excludes taxes and existing unrelated AWS costs. The operator enforces these bounds with preflight sizing and measured usage. AWS meters actual consumption. [AWS Price List API](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/using-price-list-query-api.html) · [S3 pricing](https://aws.amazon.com/s3/pricing/).

| Case | Total versioned storage | PUT-class | GET-class | Egress | Modeled USD |
| --- | ---: | ---: | ---: | ---: | ---: |
| Monthly incremental ceiling, including fallback and backups added by this change | 10 billing GB-month | 10,000 | 100,000 | 5 GB | $0.770 |
| One-time isolated import and verification ceiling, including one download | 2 billing GB-month | 10,000 | 20,000 | 2 GB | $0.284 |
| One Standard restore, included in the one-time row if run as part of it | Already stored | 0 | 20,000 | 2 GB | $0.188 |

Use **$0.80/month recurring** and **$0.30 one-time** as proposed maximum incremental estimates. Track the trial bytes and requests before each batch and reconcile usage after delayed billing data arrives. If a projected restore or retained generation exceeds a bound, stop expansion and keep the existing source of truth. Do not remove data to reach a budget. Do not treat the 10 GB storage bound as permission to seed the historical catalog's media into Standard. Price any later archive recovery using measured bytes and exact object counts per storage class, restore requests, retrieval charges, temporary Standard copies, egress, and existing provider quotas before separate approval. Bulk rehydration remains out of scope. [S3 archive restores](https://docs.aws.amazon.com/AmazonS3/latest/userguide/restoring-objects.html).

## Acceptance and rollback

The thresholds below are proposed acceptance targets. Record repetitions, p50/p95 and worst observed value with the reviewed releases and limited fixture in private evidence. Test the same eligible-worker configuration on 02 and 01. Use at least ten samples per warm path and three verified-off cold starts per worker. A missing observation blocks the corresponding claim.

| Path | Target |
| --- | --- |
| Cold start through the private gateway | App ready within 5 minutes from verified-off, with pod readiness and power delay measured separately |
| Search and gallery on a representative catalog | Warm p95 search and first gallery page at or below 1 second and first thumbnail at or below 2 seconds on the owner path |
| Streaming | Mocked warm p95 first chunk at or below 2 seconds. Record provider latency separately and prove multiple chunks arrive before completion |
| Resources | Stay within the reviewed chart limits on both workers during streaming plus a representative 4K job. No OOM, scratch exhaustion or Chat regression. Capture peak CPU, memory and scratch from a constrained batch and prove concurrency fits after reserves |
| Recovery | Changed data protected within 24 hours and before sleep, with an independent freshness alert and an isolated restore within 60 minutes for the approved bounded generation |

1. Keep the current writer and both claims intact until #442 inventory, growth, #443 independent backup and #445 disposable access checks are verified. Exercise first-run and repeat plans against exact resources. Verify workload certificates, rotation overlap, denial cases and exact-version reads on both workers with synthetic data before any production credential wiring. Keep raw inventories, paths, remote handles, digests, connection strings, IAM private keys and recovery identities outside Git.
2. Hold the current worker for the migration window and reconcile all writers, including sync, compression, recovery jobs and old clients. Fence writes, drain or checkpoint, finish the encrypted generation and independently restore it with archive writes and production mounts unavailable. Publish a completion manifest only after verifying every chunk. Compare chat order, library identities, deletion state, checksums, durable jobs and index counts against the source. Keep the last verified generation and current and historical claims.
3. Stage an idempotent import with exact version receipts. Re-run it with zero duplicate writes before switching. Activate one authoritative writer for each operation, advance the authority generation only after the staged checks pass, then prove streaming, search, gallery, callback fencing and Chat health. Keep replay disabled until pending state, controller intent and ownership agree.
4. Before the new writer accepts changes, revert the reviewed configuration and re-enable the original writer after proving the new one is fenced. After new writes, fence both sides, take a consistent new backup and reconcile all post-cutover mutations, versions and tombstones before pointing traffic back. Keep the forward recovery point if reconciliation cannot be proved. Disable new web credential issuance when needed and preserve the recovery identity, ownership records and bucket versions. A failing capacity, cost, identity, durability or performance gate stops the rollout without deleting data.

[#443 recovery acceptance](https://github.com/TusharSariya/aws-account-infra/issues/443) · [#445 resource acceptance](https://github.com/TusharSariya/aws-account-infra/issues/445) · [Gemini Studio recovery procedure](../runbooks/gemini-studio.md#backup-and-recovery).
