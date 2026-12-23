# Physical interactive image measurement

This #459 workflow stages a single disposable Pod on one already
available worker. It uses the exact configured Open WebUI and LiteLLM images
and the reviewed Gemini web image. It uses the web image to host the local
generation stub. The application processes run against new emptyDir volumes,
with loopback requests and no external database, object storage or provider.
The worker checks each digest in its cache. The two private Studio containers
use `IfNotPresent` and reference the existing `gemini-ghcr` pull secret so
the kubelet can authorize the private image. Application containers receive
no production credentials or Kubernetes API token. LiteLLM and Open WebUI
share a fixture-only key over loopback.

## Review and run

1. Pick one already-running worker during a quiet window. Let active jobs
   and requests finish, and keep submitters quiet through cleanup. Leave the
   resident services running. The existing `homelab-power-hold.py` operator
   path must have obtained an acknowledged freeze for that worker. Obtain
   that hold separately if authorized, since acquiring one can wake a host.
   This workflow only reads the acknowledged hold.
2. Dispatch [the protected workflow](../../.github/workflows/kueue-physical-headroom.yml)
   with `plan`, the selected worker and a fresh 32-character lowercase
   hexadecimal run ID. The plan requires the known Ready worker, a fresh
   kubelet CPU, memory and filesystem samples, and verifiable network
   policy isolation. The digest-pinned references must be listed under
   their normalized `repository@sha256:…` names in the worker cache. Use
   the existing separately authorized image verification path if caching
   is required.
3. The plan accounts for ready platform commitments such as Cilium Envoy,
   CNPG and Nexus. Pending or active work on the target blocks the plan.
   This includes unresolved queue assignments and ARC reservations that
   depend on the registry worker. Resident Chat and Studio require current
   idle gateway reports. Existing effective requests plus fixture limits
   must fit Node allocatable and observed headroom. The check also keeps
   2 GiB of available memory and 8 GiB of free space on each reported
   filesystem above the fixture limits. Plan output lists the known roles
   and the worker's allocatable resources.
4. Review the images, resources and target. Dispatch `apply` at the same
   infrastructure revision with the reviewed plan digest. If any bound
   worker, freeze, capacity envelope or fixture input changes, produce a
   new plan. The script installs and checks the deny policy before creating
   a Pod. It rechecks the worker and queue while sampling. Keep submitters
   quiesced until cleanup completes because the sampler does not lock them.
5. Review startup and active peaks, local readiness and all eight verified
   loopback rounds. Repeat on the other worker in a separate run. If the
   kubelet counters miss short-lived filesystem writes, capture a longer
   approved sample before using scratch results for sizing.

The fixture's Pod has a 150-second deadline independent of the operator
connection. Cleanup deletes only matching run names and creation UIDs, with
fresh resource-version preconditions. It keeps the deny policy until the
Pod is gone. If cleanup fails, inspect the exact run and retained policy
before retrying. The existing operator freeze stays in place.

Startup failures report fixed categories for known image pull, container
configuration, process exit and readiness states. The workflow omits raw
kubelet messages and application logs.

The workflow uses the protected production environment and the shared
`tofu-apply` concurrency group. It runs on GitHub-hosted Ubuntu or the separate
`homelab-operator` Mac, according to `CI_OPERATOR`.

## Evidence boundary

This is an exact-image physical fixture with a synthetic startup profile.
Open WebUI uses disposable SQLite, the Studio web process runs its local
backend, and generation uses a mock. The profile omits the real credential
and model init path, hosted pgvector and S3, and remote generation. It
uses one Pod because the services communicate over loopback. The report
does not establish the three-Pod admission footprint. The suite for real
Kueue scheduling and four-role synthetic load remains the
[isolated contention harness](../../prototypes/kueue-contention/README.md).
Rehearse physical Kueue admission only with isolated authorized producer
identities and confirmed quota state. The protected probe leaves production
queues and producer settings unchanged.
