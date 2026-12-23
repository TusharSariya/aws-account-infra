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

The existing generation federation subject is bound to the legacy web
account. The portable generation identity requires its own reviewed
federation config. Supply its explicit `gemini-generation-federation`
ConfigMap and access through the dedicated generation service account. Mount
separate Roles Anywhere leaf credentials and configuration in
`gemini-active-objects` and `gemini-generation-active-objects`. Keep the
credential process helper pinned inside the private images. Provision the
per-role database connection and CA through private enrollment.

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
The record binds `head`, `reviewedAt` (epoch seconds) and `planSha256`.
Its `frozen` object contains `legacy_deployments`, `pods`, `endpoints`,
`claims` and `volumes` from a fresh read after closing ingress. Map deployments
and claims by name and volumes by PV name. Include both Retain bindings from
the pre-freeze record as `originalBindings` keyed by claim name, with values
containing claim UID, PV name and PV UID. Do not include Secret data. The
preview validates a fresh no-op plan, zero legacy writers and matching
rollback volume identities. It neither grants release authorization nor
runs production operations.

The staged Argo Application uses the existing name, explicit synchronization
and no prune or delete. On the three portable Deployments, it ignores only
replicas, the selected hostname and the two coordinator generation
annotations. Legacy policy remains unchanged. The destination overlay grants
only named patch permissions to the Argo controller and stays outside the
active install. Argo cannot create missing resources under this policy.
Bootstrap the reviewed named objects at zero replicas in a separate protected
promotion after proving single ownership and freeze.

Production requires the existing protected owner event, current exact
checkout and reviewed plan, protected immutable release tag, power holds and
the release-ci identity. A successful preview is never an authorization to
apply. The existing production path rejects portable mode until a reviewed
cutover defines the bootstrap and post-sync checks for all integrations.
