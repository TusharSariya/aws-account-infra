# Private homelab catalog

Node 24 and the pinned Yarn release build the app. Use the backstage-image
workflow to check PRs. Dispatch it on reviewed main to publish a GHCR digest.
The image carries the Git-managed catalog. Rebuild it for catalog changes.
Never bake credentials into the bundle. See the chart for the exact Secret
keys. The TLS CA is a PEM string from the database provider. Use a dedicated
role and the session pooler on port 5432. The PostgreSQL search index and
plugin tables use separate private schemas in the same project.

Register the private GitHub OAuth app with homepage
`https://backstage.tail2f646b.ts.net` and callback
`https://backstage.tail2f646b.ts.net/api/auth/github/handler/frame`.
Only users with a matching GitHub node ID in the reviewed local catalog
can resolve an identity. No guest provider, scaffolder or catalog registration
API is enabled. The service account needs namespace-scoped read grants from
the platform release. Never grant access to secrets, exec, logs or proxy
subresources. The portal must not request Chat URLs to determine status.

## Local check

Run `corepack yarn install --immutable`, `corepack yarn tsc`, then
`corepack yarn build:backend`. Copy the reviewed catalog/applications and
catalog/shared directories into the ignored catalog directory here before
running `docker build -f packages/backend/Dockerfile .`. Test with a separate
PostgreSQL instance, valid CA and test-only OAuth values. Check readiness,
unauthenticated API rejection, catalog relations, PostgreSQL search documents,
cgroup memory.peak and memory.current. Remove the test database after use.

The AI Chat system card reads only named Deployments and the Argo CD
Application via the authenticated Kubernetes plugin. It uses the rotating
projected token and the cluster CA. An unknown state means the control plane
could not be read. Sleeping requires both deployments observed at zero, a
ready gateway, synchronized desired state and healthy Argo status. Worker
health and provider availability still need their separate acceptance tests.
No status handler connects to an application URL or performs a wake request.

The image smoke test also runs a disposable TLS provider and Kubernetes API
on the same internal Docker network. Both callbacks use the same synthetic
login and differ only in the GitHub node ID. The test requires rejection
of the unknown identity and a valid catalog identity for the allowed one.
It searches for AI Chat, checks all seven system relationships, and
asserts the exact API reads for sleeping, running and unavailable replicas.
Those fixtures run only during testing. Live OAuth registration, Tailscale
access and physical no-wake acceptance still require the target deployment.

## Measuring memory under load

The smoke test records the Docker server architecture and cgroup peak after
a cold startup and after 40 rounds of two concurrent catalog, inventory,
search and status requests. Each round waits three seconds. The test stays
on the internal network with disposable credentials. It checks the expected
API reads, readiness and the 640 MiB cgroup limit. The peak includes the
initial catalog import and the entire authenticated workload.

Use results from native Linux AMD64 for the control-plane sizing decision.
Record emulated runs separately. Leave room for variation between runs
and the private ingress proxy. Recheck the actual Pod under load on the
target machine before accepting placement.
