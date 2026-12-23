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
