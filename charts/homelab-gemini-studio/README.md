# Gemini Studio chart

The release values select the existing worker-local deployment. The isolated
migration path mounts the retained claims and exposes no ingress. The chart's
disabled defaults, live legacy render and isolated migration render are
unchanged by the portable templates.

## Portable render for isolated validation

Render the portable chart with `enabled=true`, `portable=true`, and all
legacy mode and ingress switches false. Supply synthetic digests for render
tests. For an isolated executable rehearsal use four distinct private image
digests from one reviewed source revision. The current protected release
validator accepts only the legacy object inventory, so applying a portable
render through the production release workflow remains gated.

The mode renders these objects with zero desired replicas or embedded Job specs.

| Role | Producer | Admission | Dependencies |
| --- | --- | --- | --- |
| Studio web | `gemini-studio` Recreate Deployment | Interactive | Durable database and active objects. Generation and historical transfer are separate internal services. |
| Generation | `gemini-generation` Recreate Deployment | Interactive | Durable database, active objects and the independently enrolled generation federation subject. |
| Historical reader and transfer owner | `gemini-sync-owner` Recreate Deployment | Coordinator-owned | Fenced MEGA and archive identity. Only Studio web can access it. |
| Compression | `compression.yaml` in `gemini-background-jobs` | Standard | Bounded Job calls Studio's private codec endpoint. |
| Background sync | `sync.yaml` in `gemini-background-jobs` | Standard | Bounded Job calls Studio's private sync endpoint. |

The foreground pods share the coordinator's Studio owner selector. The
coordinator supplies the fenced ownership token as a pod annotation before
scaling. Generation exposes an internal service on port 3004. The web service
accepts user traffic and activity checks only from the existing private
gateway. The admitted Jobs access only the private work API and DNS. They
have distinct workload service accounts and authentication keys, with no
database, signing or provider credentials. The queue chart owns the
generation, compression and sync service accounts.

The Job templates are data for the trusted dispatcher. It must assign stable
names with the `gemini-compression-` or `gemini-sync-` prefix, leave each
Job suspended at creation, and check existing names after ambiguous writes.
Kueue owns desuspension. The templates request one pod, process at most four
claims and have a ten-minute deadline and zero Kubernetes retries. A new
Job uses the app's durable retry state. Keep Job queue labels on the Job
metadata for native admission. The dispatcher requires native Job integration,
trusted admission rules, a read-only backlog source available with both
workers asleep and measured submission limits before it can run.

## Promotion and rollback gates

Before activating the portable release, verify matching image provenance and
private pull policy, protected database and object roles, generation federation,
coordinator fencing and the application admission rules. Test the requests
and limits on both eligible workers. The resource defaults in this chart are
trial budgets pending measured acceptance.

The existing Google provider accepts the legacy web subject. The disabled
`portable_generation_enabled` input in `live/google/gemini-studio` adds a
separate provider for the exact `gemini-generation` subject and token
audience. It uses the existing prediction account and role. Review a plan
that adds only the provider and its exact subject binding. Verify the pool
contains only the reviewed providers because principal bindings are scoped to
the pool. Project the
`generation_federation_config` output through the
`gemini-generation-federation` ConfigMap. The generation pod has the only
portable ADC mount. Verify token exchange for generation and denial when using
the wrong subject, provider or audience before enabling its replica. A valid
local ADC file and a Ready probe alone do not prove provider authorization.

Mount separate Roles Anywhere leaf credentials and configuration in
`gemini-active-objects` and `gemini-generation-active-objects`. Keep the
credential process helper pinned inside the private images. The published
application uses one Studio runtime login per environment. Web, generation
and remote owner request at most two, one and one PostgreSQL connections
respectively. The remote owner keeps its one session connection for the MEGA
advisory lock. The two batch Jobs call the web API and have no database
credentials. The dispatcher uses its separately enrolled read-only role.

Supply the portable archive identity via `gemini-portable-archive` with the
bucket, config and enrolled leaf files. Its signing config uses paths under
`/archive`. Supply the exported MEGAcmd session as the sole projected key
`session` in `gemini-portable-mega`. Only the remote owner receives either
identity. The portable web and remote owner share a new bearer token in
`gemini-portable-transfer`. Keep the legacy transfer token separate. Confirm
a controlled session handoff after the legacy owner and its
MEGAcmd process have stopped. Verify the private database's MEGA singleton has
no unresolved owner and use the reviewed handoff procedure to initialize it.
Do not clear an unresolved token by hand or use MEGA logout for handoff. The
remote process checks that all mounted identity files are nonempty before
attempting the database lock. Verify the enrolled identities and a read-only
historical object request on each eligible worker before opening ingress.
The private sync implementation uses its MEGAcmd path in this chart.
Favorite synchronization through the separate MEGAJS path requires its own
reviewed mode and session handoff.

Before reconciling a portable release, drain and stop all legacy writers and
verify that their Pods have exited. Preserve the old claims under Retain and
keep both outside the prune path. Before rolling back, stop portable
dispatch and all writers, reconcile newer durable writes, verify the legacy
restore point, and reopen ingress only after validating single ownership.

### Protected release preview

Use `studio-release/studio-release.json` from a reviewed manual dispatch of
the private Studio workflow on `homelab/kubernetes`. Verify its source revision,
provenance subjects and anonymous manifest denial
for each pinned image before handing the metadata to the operator. Keep the
metadata outside the public checkout. Public CI uses synthetic fixtures. The
preview checks metadata against the exact four image pins and the private
gitlink in the checked-out commit.

```sh
python3 scripts/argocd_release.py gemini \
  --portable-values "$PRIVATE_STUDIO_VALUES" \
  --portable-artifacts "$PRIVATE_STUDIO_ARTIFACTS"
```

Version 1 of the artifact JSON records `sourceRepository`, `sourceRef`,
`sourceRevision`, the successful `runId` and `runAttempt`, the workflow
path, image repository, `anonymousPullDenied` and a `roles` map. Each role records the OCI index,
linux/amd64 manifest, config and provenance digests as `indexDigest`,
`manifestDigest`, `configDigest` and `provenanceDigest`. The preview checks
the supplied metadata. Authenticate and verify the build evidence in the
private workflow before use.

For a handoff rehearsal, also pass `--portable-review` with private JSON
evidence and `--portable-plan` with the exact reviewed binary OpenTofu plan.
The record binds `head`, `reviewedAt` (epoch seconds), `planSha256` and
`candidateSha256` for the exact rendered values file. After closing ingress,
record `observedAt` from the fresh freeze observation and the
`gemini-gateway` Service as `gateway`. Require
`homelab.tfdraw.dev/gemini-cutover: closed` as its entire selector and verify
that it selects no Pods. Its `frozen` object contains `legacy_deployments`, `pods`, `endpoints`,
`claims` and `volumes` from a fresh read after closing ingress. Map deployments
and claims by name and volumes by PV name. Include both Retain bindings from
the pre-freeze record as `originalBindings` keyed by claim name, with values
containing claim UID, PV name and PV UID. Record the previous SHA-pinned Argo
revision as `legacyRevision` and the exact staged rollback Application as
`rollbackApplication`. Include the live legacy-only objects as
`legacyParking`. With legacy full backup enabled, include all four backup
resources and the stopped monitor in the freeze inventory as well.
Keep the receipt private and omit Secret data.
The preview validates a fresh no-op plan, a closed gateway, zero legacy
writers, exact parking ownership and matching rollback volume identities. It neither grants release authorization nor
runs production operations.

The staged Argo Application uses the existing name, explicit synchronization
and no prune or delete. On the three portable Deployments, it ignores only
replicas, the selected hostname and the two coordinator generation
annotations. Legacy policy remains unchanged. The destination overlay grants
only named patch permissions to the Argo controller and stays outside the
active install. Argo cannot create missing resources under this policy.
Bootstrap only the eight reviewed candidate additions after proving single
ownership and freeze. The two new Deployments must start at zero replicas.
Keep the global no-prune and no-delete options. For forward sync, park only
the two old background Deployments, the old sync Service, the legacy Ingress
and the two retained claims. For an active legacy full backup, also park its
ConfigMap, Service, NetworkPolicy and stopped monitor Deployment as one set.
For rollback, freeze the portable writers and dispatcher, park only the eight
portable additions and remove the parking annotation from the legacy inventory
before sync. Hold the legacy backup monitor at zero through the rollback sync
with the exact monitor-only replica ignore in the staged rollback Application.
Reconcile the normal monitor policy only after standalone backup verification
and an explicit protected release. Parking uses tracked object identity,
resource version, `IgnoreExtraneous` and an object-level `Prune=false,Delete=false`
hold. Unparking removes only the hold added by the parking operation. Pre-existing
protection and health checks remain enforced.
[Argo CD compare options](https://argo-cd.readthedocs.io/en/stable/user-guide/compare-options/)

The isolated Argo v3.5.3 rehearsals used local fixture Git endpoints and
synthetic bound Retain volumes. Forward sync and rollback in each legacy mode
reached Synced and Healthy with object-level no-prune holds, zero Studio pods
or Jobs, a closed gateway and unchanged claim and volume UIDs. The backup
monitor remained at zero replicas through full-backup rollback. The fixture supplied synthetic Ingress
status in place of a Tailscale controller. Real ingress, private image
startup, data transfer and recovery remain cutover acceptance checks.

Production requires the existing protected owner event, current exact
checkout and reviewed plan, protected immutable release tag, power holds and
the release-ci identity. A successful preview is never an authorization to
apply. The existing production path rejects portable mode until a reviewed
cutover defines the bootstrap and post-sync checks for all integrations.
