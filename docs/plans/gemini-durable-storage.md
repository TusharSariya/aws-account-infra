# Gemini Studio durable storage decision

Status on 2026-12-23 UTC. The environment split is live. The versioned active bucket passed disposable access checks, and protected readback confirmed that all five profiles and trust anchors were disabled again. Portable Studio and full backup activation remain gated. This record keeps the existing Free and ordinary S3 budgets and holds production data migration pending the evidence below. [Storage decision #444](https://github.com/TusharSariya/aws-account-infra/issues/444) · [Stateless Studio #441](https://github.com/TusharSariya/aws-account-infra/issues/441) · [Object stack #505](https://github.com/TusharSariya/aws-account-infra/pull/505).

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

### Capacity decision update

**Hold production migration.** The optimized read path fixes the original
unpaged transfer problem in the synthetic fixture. It leaves room for
offline rehearsal and review under the existing cost envelope. Growth,
hosted peak database space, the backup cadence, and combined worker
performance still determine whether production fits. No user data, cloud
resources, or settings changed during this update.

#### Database size and 90-day runway

The combined paging candidate was rerun at private Studio revision
`2c1ce9d` on disposable PostgreSQL 18 with the actual restricted migration
login. Synthetic counts and history assumptions match the earlier sizing
record. Size figures below use decimal units. The cluster disk peak includes
local WAL and engine files. Use it to budget isolated scratch, and measure
managed project occupancy separately. [Private sizing methodology](https://github.com/TusharSariya/googleCloudAgentPlatformStudio/blob/72b931e/docs/DURABLE_SIZING.md).

| Synthetic load | Final DB size | Local allocated peak | WAL generated | Compressed dump |
| --- | ---: | ---: | ---: | ---: |
| 1× inventory | 118.53 MB | 306.74 MB | 148.92 MB | 9.39 MB |
| 3× inventory | 336.25 MB | 828.98 MB | 444.86 MB | 28.07 MB |

Subtracting the empty fixture baseline of 8.57 MB and adding the existing
project measurements gives approximately **125.55 MB production** and
**121.05 MB sandbox** at 1×. At 3× the corresponding estimates are
**343.28 MB** and **338.78 MB** before overlapping maintenance. Production
would have about 6.72 MB left against the 350 MB gate at 3×. These synthetic
scales test capacity sensitivity. Two dated finalized snapshots are still
needed to forecast 90-day growth.

Use this gate separately for each project.

`existing project bytes + imported Studio bytes + peak overlap bytes + 90 × upper observed daily net growth ≤ 350 MB`

Include existing Chat growth and migration, projection rebuild, restore, and
index maintenance that could overlap in the same project. As an initial
stress allowance, reserve 190 MB, rounded up from the difference between the
1× local allocated peak and its final DB size. Under that allowance, 1× has
34.45 MB of growth room in production and 38.95 MB in sandbox, or roughly
0.38 and 0.43 MB/day for 90 days. This uses a local disk measurement to set a
conservative allowance. Replace it with approved measured hosted peak overlap
before cutover. Stop if either project would exceed 350 MB. Keep the retained
claims and versions.

#### Organization egress and recovery

The 23 December dashboard observation covered **All projects**, with
**0.055 GB uncached** and **0 GB cached** in the 09 December to 09 January
cycle. The largest bar across the last three activity days was **33 MB**.
Use **1.023 GB** as a stress allowance for the existing combined workload,
including Chat, by extending that maximum to all 31 days of an example
billing month. The partial-cycle observation may lag an hour. Recheck the
all-project totals and a representative workload window immediately before
cutover. Cached and uncached egress have separate quotas. [Dashboard evidence in #444](https://github.com/TusharSariya/aws-account-infra/issues/444) · [Supabase egress accounting](https://supabase.com/docs/guides/platform/manage-your-usage/egress).

Bounded 50-item local PostgreSQL responses measured 6.68 KB for search,
6.58 KB for gallery and 11.88 KB for saved chats at 1×. The original regular
workload model produced 59.92 MB/month for Studio SQL before shared usage.
The current image viewer requests 150 items and can walk multiple pages
when opened on an older image. A fresh 150-item fixture measured 18.68 KB for search and 18.38 KB for a
gallery page at 1×. With 50 search and 50 gallery pages per day, substituting
these sizes puts the regular SQL model at about 0.10 GB for 31 days. Reserve
**0.25 GB/month** for regular SQL traffic, including chats and job queries,
and **0.30 GB** for repeated full-depth navigation. The second allowance rounds
up 47 gallery pages per walk at ten walks per day for 31 days. These are
planning allowances and increase with measured use or catalog growth. The projection fallback
uses the original full-snapshot path until rebuilding finishes. Verify the
projection and paged behavior before routing traffic. Keep unbounded API
calls and bulk export out of the interactive budget.

A 1× independent recovery login exported **74.12 MB** of local PostgreSQL
response bytes while writing a **9.39 MB** compressed logical artifact.
The plain SQL artifact was **71.86 MB**. Metering the artifact alone would
miss most of the response traffic. Budget **0.089 GB per export equivalent**
with 20% reserve. Define one equivalent as a full catalog read across the
pooler. Count validation reads and exports against the budget; writes into
PostgreSQL and a local restore from already downloaded bytes do not generate
the same database response volume. The fixture excludes hosted TLS, retries
and provider accounting.

| 31-day scenario | Existing combined allowance | Studio reads including navigation | Migration and independent recovery reads | Recurring full SQL exports | Total uncached |
| --- | ---: | ---: | ---: | ---: | ---: |
| One bounded migration cycle with four export-equivalent reads | 1.023 GB | 0.55 GB | 0.356 GB | 0 | 1.929 GB |
| Same cycle plus up to five full SQL exports | 1.023 GB | 0.55 GB | 0.356 GB | 0.445 GB | 2.374 GB |
| Same cycle plus one full SQL export each day | 1.023 GB | 0.55 GB | 0.356 GB | 2.759 GB | 4.688 GB |

Daily full SQL exports exceed the 3.5 GB rollout gate in this model.
The five-export row shows cadence sensitivity. The recovery design must
still protect changed data within 24 hours and before sleep. Price and
measure the actual logical export or incremental recovery cadence before
enabling it. The #443 legacy-filesystem recovery rehearsal exercises a
separate filesystem data boundary. Measure hosted PostgreSQL transfer independently.

#### Connections, worker performance and remaining gates

The chart's initial allocation is two runtime connections for web, one for
generation and one for the remote owner. Admitted batch workers use the
reviewed RPC boundaries. The four-session aggregate fits the Studio role's
production ceiling of six and exactly fills the sandbox ceiling of four.
Migration and read-only recovery use their one-session logins separately.
An independently provisioned backlog observer must be included in the
project-wide calculation. Verify the 10 unreserved-slot floor under
combined Chat and Studio demand, including idle sessions, reconnects and
rolling starts. A sandbox extra runtime connection would exceed the chosen
allocation. Keep a single owner and preserve existing Chat behavior.

Existing physical #445 evidence verifies one certificate-checked database
connection on each worker, measured at 623 ms on 01 and 447 ms on 02, and
separate disposable create-only S3 and exact-version read checks. Concurrent
peaks, renewal after natural expiry, and issuer overlap remain unverified. Local 1× search, gallery and saved-chat 50-item p50 were
39.8 ms, 30.6 ms and 3.9 ms. The scaled 3× search and gallery maxima
exceeded one second. Both figures are local fixtures; record owner-path
p95 under the existing acceptance protocol before committing to the budget.
[Physical sandbox evidence and protected disable](https://github.com/TusharSariya/aws-account-infra/issues/445).

The scoped independent recovery login dumped the synthetic schema into a
second disposable PostgreSQL cluster. The restored catalog retained
4,270 chat revisions, 9,166 image revisions, 65,590 jobs, 196,514 job events
and 9,165 gallery projections. Clearing and rebuilding the derived table
in that disposable restore reproduced the aggregate counts and the digest
of all projected rows in 46 batches of at most 200. The source fixture stayed
intact. The local candidate also passed four fault cases and the encrypted
migration and rollback rehearsal. Its synthetic 4K archive and active download
test peaked at approximately 334 MiB of local process RSS. The both-worker
resource gate still requires combined interactive and batch samples. A write-fenced
representative capture, off-site restore, independent alerts, and
production-specific recovery access remain required.

Before releasing the production gate, record all of the following together.

1. A fresh aggregate source inventory and two dated finalized snapshots, with
   growth in catalog, TOAST, indexes, jobs, pending media and all object
   versions. Use the model above with actual per-project occupancy and
   measured overlapping rebuild/restore peaks.
2. An all-project billing recheck, observed page and deep-link transfer, and
   a measured recovery cadence that keeps uncached traffic at or below
   3.5 GB per cycle, including Chat. Keep projections fully rebuilt at
   admission and test fallback behavior after a restore.
3. Owner-path search, gallery and streaming samples, both-worker cold starts,
   mixed Chat and Studio peak connections and latency, and 4K CPU, memory and
   scratch peaks. Use the repaired exact-image fixture on both workers.
   [Fixture readiness repair #552](https://github.com/TusharSariya/aws-account-infra/pull/552).
   Check independent writer, monitor and restore identities
   plus credential refresh and read denial. Confirm the monitored recovery
   result meets the existing 24-hour protection and 60-minute restore gates.
4. The bounded Standard storage and restore allowance below, the exact
   protected release and admission evidence, a fenced rollback rehearsal,
   and confirmation that all retained source and recovery data remain
   available.

## Ordinary S3 cost bounds

Use the existing AWS account and a general-purpose S3 Standard bucket in US East (N. Virginia). The #505 configuration blocks public access, requires TLS, uses SSE-S3 and versioning, and aborts incomplete multipart uploads after seven days. Completed versions remain billable. Count all current and noncurrent versions, retries, listing and range requests. Use only approved free Supabase and ordinary small S3. No new paid SKU, paid certificate authority, storage upgrade or archival retrieval is part of this decision. [S3 pricing](https://aws.amazon.com/s3/pricing/) · [Reviewed object configuration #505](https://github.com/TusharSariya/aws-account-infra/pull/505).

AWS Price List API on 2026-12-23 UTC returned $0.023 per billing GB-month for S3 Standard, $0.005 per 1,000 PUT/COPY/POST/LIST, $0.0004 per 1,000 GET-class requests and $0.09 per GB for the first paid internet egress tier. The model charges all egress at that rate and assumes no account credits or free egress. Pricing excludes taxes and existing unrelated AWS costs. The operator enforces these bounds with preflight sizing and measured usage. AWS meters actual consumption. [AWS Price List API](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/using-price-list-query-api.html) · [S3 pricing](https://aws.amazon.com/s3/pricing/).

| Case | Total versioned storage | PUT-class | GET-class | Egress | Modeled USD |
| --- | ---: | ---: | ---: | ---: | ---: |
| Monthly incremental ceiling, including fallback and backups added by this change | 10 billing GB-month | 10,000 | 100,000 | 5 GB | $0.770 |
| One-time isolated import and verification ceiling, including one download | 2 billing GB-month | 10,000 | 20,000 | 2 GB | $0.284 |
| One Standard restore, included in the one-time row if run as part of it | Already stored | 0 | 20,000 | 2 GB | $0.188 |

Use **$0.80/month recurring** and **$0.30 one-time** as proposed maximum incremental estimates. Track the trial bytes and requests before each batch and reconcile usage after delayed billing data arrives. If a projected restore or retained generation exceeds a bound, stop expansion and keep the existing source of truth. Do not remove data to reach a budget. Do not treat the 10 GB storage bound as permission to seed the historical catalog's media into Standard. Price any later archive recovery using measured bytes and exact object counts per storage class, restore requests, retrieval charges, temporary Standard copies, egress, and existing provider quotas before separate approval. Bulk rehydration remains out of scope. [S3 archive restores](https://docs.aws.amazon.com/AmazonS3/latest/userguide/restoring-objects.html).

The #443 incremental filesystem proof wrote a 1.148 GB encrypted baseline
and one 7.30 MB new chunk on the next metadata-only capture, reusing 234
exact versions. At one such new chunk per capture and two captures per day
for 90 days, the retained baseline and new chunks would total about 2.46 GB.
Adding about 1.04 GB of active thumbnails, 0.14 GB of chat payloads and
0.51 GB of modeled pending payloads gives **4.15 GB of stored-byte exposure**
before new media, additional changed chunks, retries or noncurrent versions.
This is a synthetic retention scenario. Budget using the measured growth
and peak pending counts before approving capture. Completed versions remain
retained.

The prior model allocated 4.50 GB for regular monthly Standard object
reads. An additional 1.15 GB Standard restore in the same cycle would bring
object egress to approximately **5.65 GB**, exceeding the 5 GB policy
allowance even when the dollar estimate fits. The revised partition below
reserves recovery bytes within the same cycle. The 2 GB one-time trial
envelope includes one bounded download. Keep Deep Archive
and MEGA rehydration, production activation, and paid plan changes outside this
decision. [Incremental recovery evidence in #443](https://github.com/TusharSariya/aws-account-infra/issues/443).

### Bounded object reads and a recovery reserve

The existing legacy gallery virtualizes thumbnails and lazy-loads offscreen
rows. The portable candidate uses a 256-pixel WebP preview, a 128 KiB receipt
limit, and at most three automatic metadata pages when seeking a file. It
checks current ownership and tombstones before using its bounded in-process
cache, and uses only the verified exact active preview version after a miss.
It reserves one active S3 request and expected bytes before each attempted
read. The candidate passed hosted disposable and packaging checks. Cold
worker and representative thumbnail timing remain unverified for this path.
[Private Studio preview and active-read accounting](https://github.com/TusharSariya/googleCloudAgentPlatformStudio/pull/19).

For review, use a **128 KiB stored preview cap** for the default thumbnail
path and a **400 S3 preview-miss/day** cold-cache planning case. Over 31 days
that is at most **1.625 GB** of S3 preview payload before retries. At the
legacy import's 2 MiB per-thumbnail maximum the same traffic could use
26.0 GB. Enforce bytes as well as count. A local test generated six synthetic
4K sources using structured and noisy textures and passed them through the
existing WebP thumbnail encoder. The maximum at width 256 was **35,930
bytes**. One width-512 sample reached **131,146 bytes**, slightly over 128 KiB.
Use a reviewed small default rendition, retain existing media, and test the
visible quality and first-thumbnail latency with approved representative
samples. Larger detail views and downloads draw from the explicit read budget.
The six synthetic inputs establish feasibility of the size target. They do
not establish a library-wide distribution.

1. Create the small preview at publication or through a separately admitted,
   measured backfill. Accept only an exact version with verified size and
   digest. For cards without an eligible preview, render an unavailable
   placeholder. Keep intentional original and detail requests separate.
   Prevent a viewport, scroll, or search from fetching original bytes or
   performing archive or MEGA retrieval.
2. Preserve lazy rendering, accumulate metadata one page at a time, and cap
   automatic page walks for old deep links. Prefer a targeted authorized lookup
   for an explicitly requested filename. Keep the snapshot cursor for
   continuation and refresh the listing after a mutation.
3. Reuse a bounded private cache on disposable web scratch keyed by bucket
   and exact verified object version and digest. Resolve authorization and
   current catalog state before each cache hit, including tombstone checks.
   Keep browser responses private no-store. Coalesce duplicate misses.
   Eviction or an ownership handoff can make the cache cold. Budget zero
   required hits and measure cold and warm behavior independently.
4. Reserve receipt bytes plus request classes before issuing a provider miss,
   including allowed retries and ambiguous attempts. Persist counters across
   restart and ownership changes. Use role ceilings that preserve the read-only
   monitor and independent operator credentials. The existing backup ledger
   and dashboard are evidence inputs. Reconcile the candidate's active
   counters with the separately metered monitor, backup and recovery
   operations before activation. Exercise a cold worker, scrolling, a
   cache-miss burst, retries, and a concurrent bounded restore before approving this profile.

Use **nested limits** for the same billing cycle. The $0.80 recurring ceiling
and its 10 billing GB-month, 10,000 PUT-class, 100,000 GET-class and 5 GB
transfer allowances cover all incremental Studio requests and retained bytes,
including that month's trial activity. The $0.30 one-time trial ceiling
limits a labeled subset to 2 billing GB-month, 10,000 PUT-class, 20,000
GET-class and 2 GB egress. Unused trial capacity expires with the review.
A trial consumes capacity from both ledgers and creates billable retained
versions. If either cap would be exceeded, defer the activity and preserve
the last verified recovery point and retained objects.

| Monthly recurring profile | Limit | What counts |
| --- | ---: | --- |
| Preview GET data | 1.80 GB | Cold misses, repeated views, and every billed attempt |
| Saved-chat object data | 0.20 GB | Payload and attachments |
| Explicit ordinary active reads | 0.60 GB | Generated images and selected originals or details |
| Worker reads, polling and ordinary overhead | 0.40 GB | Verification, control reads and already reserved routine retry bytes |
| One independent Standard restore reserve | 1.50 GB | The reviewed exact-version download, with at most 0.35 GB above the 1.15 GB representative capture |
| Contingency reserve | 0.50 GB | Uncertain or unexpected transfer within the common limit |
| **Maximum combined egress** | **5.00 GB** | **3.00 GB routine, 2.00 GB held back** |

The GET-class partition is 28,000 routine, 52,000 monitor, and 20,000 for
independent restore and reconciliation. At a six-hour recheck, 384 parts and
two current-state GETs per half-hour, monitoring could use about 50,592
GET-class operations per 31 days. New manifests and retries can raise that
count. Stop before consuming the partition and surface the missed verification
as a freshness failure. At up to two LIST pages per half-hour reserve 2,976
LIST calls from the 10,000 shared PUT-class operations, leaving 7,024 for
uploads and retries. The restore identity uses only its independently
approved version reads. Reserves can transfer within the shared approved
limits after review. They cannot authorize a second full restore.

For a dedicated **one-time trial**, plan a 1.15 GB restore, 0.35 GB for selected
verification reads, 0.25 GB for bounded retries, and 0.25 GB unused margin.
That totals the 2 GB trial egress limit and fits inside the cycle's 2 GB
held-back partition. An overlapping trial and recurring recovery draw from
the same held-back bytes and request allowances. For example, a 1.15 GB
first trial restore leaves at most 0.85 GB of the complete reserve and leaves
a second 1.15 GB restore outside the approved cycle. Recheck projected
storage-months, charges and available request counts before the first
capture or restore. With both limits met, the existing upper costs stay
$0.770 for the cycle and $0.284 for the trial subset. Charge actual metered
usage and keep approval for Standard-only activity. [Amazon S3 pricing](https://aws.amazon.com/s3/pricing/).

### Initial activation transfer admission

The 33,258 files in the legacy manifest describe the retained filesystem and
the backup input. They include SQLite, sidecars and multiple cached
renditions. Measure the active S3 object count separately. The private
migration rehearsal has an injected disposable object store. It serializes
saved chat payloads, stages verified originals still present locally and
stages verified encoded bytes required by reconciled pending MEGA operations.
Archived images carry catalog receipts. The legacy fixture additionally
copies one default thumbnail of up to 2 MiB per matching catalog row.
Production import remains blocked. The source inventory and fixture lack a
production importer, a protected migration identity and approved admission.

A clean versioned upload followed by exact readback takes one PUT and one
GET per new object. Ambiguous attempts and reconciliation HEAD requests add
to that estimate. A 1.30 GB full readback would be 3.25 times the routine
worker allocation of 400 MB per UTC month. If a candidate really needed
33,258 new objects it would exceed 7,600 worker GET-class requests and the
7,024 shared PUT-class requests remaining after the proposed LIST allowance.
Even an estimate using 7,051 legacy thumbnails at one request each leaves
only 549 worker GET-class requests, before chat payloads, other work or
retries. The count of eligible live default previews and the actual pending
bytes need fresh measurements.

Use an authenticated local recovery tree to make a dry object plan by
kind. Report planned puts and full exact-version readback bytes and
requests, including the baseline, changed delta, retries, retained versions
and repeat-pass reconciliation. Count a source Standard restore separately.
Defer cache-only previews during baseline and delta while retaining their
legacy bytes and the historical image receipts. A later preview batch can
admit currently live cached defaults within the 128 KiB bound, or produce
new small previews from already-local bytes. Neither path requires restoring
historical originals.

Treat required initial object verification as one-time migration spending
inside the existing cycle limits, with a separately approved, expiring
reservation. The 1.15 GB representative Standard restore leaves at most
0.85 GB of the combined 2 GB held-back pool in the same cycle, before other
debits. A further 1.30 GB verification would exceed that reserve by at
least 0.45 GB. Compare the narrowed mandatory plan with **actual unused**
byte, PUT-class, GET-class and retained-storage allowance. Retain the source
and defer optional work when a partition cannot fit. Additional scheduling
across billing cycles requires its own reviewed plan and does not replenish
the one-time trial allowance. Keep the routine worker partition and approved
overall caps unchanged.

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
3. Review the mandatory object plan and its separately reserved migration allowance before any staging. Stage an idempotent import with exact version receipts. Re-run it with zero duplicate writes before switching. Activate one authoritative writer for each operation, advance the authority generation only after the staged checks pass, then prove streaming, search, gallery, callback fencing and Chat health. Keep replay disabled until pending state, controller intent and ownership agree.
4. Before the new writer accepts changes, revert the reviewed configuration and re-enable the original writer after proving the new one is fenced. After new writes, fence both sides, take a consistent new backup and reconcile all post-cutover mutations, versions and tombstones before pointing traffic back. Keep the forward recovery point if reconciliation cannot be proved. Disable new web credential issuance when needed and preserve the recovery identity, ownership records and bucket versions. A failing capacity, cost, identity, durability or performance gate stops the rollout without deleting data.

[#443 recovery acceptance](https://github.com/TusharSariya/aws-account-infra/issues/443) · [#445 resource acceptance](https://github.com/TusharSariya/aws-account-infra/issues/445) · [Gemini Studio recovery procedure](../runbooks/gemini-studio.md#backup-and-recovery).
