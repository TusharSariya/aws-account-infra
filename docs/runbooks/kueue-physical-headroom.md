# Physical interactive image measurement

This #459 workflow stages a single credential-free Pod on one already
available worker. It uses the exact configured Open WebUI and LiteLLM images
and the reviewed Gemini web image. It uses the web image to host the local
generation stub. The application processes run against new emptyDir volumes,
with loopback requests and no external database, object storage or provider.
The Pod uses cache-only image policy and carries no pull secret, API token,
or application credential.

## Review and run

1. Pick one worker. Quiesce applications and submitters using their established
   owner-specific workflows and hold the already-running worker through the
   measurement. An operator-authenticated, acknowledged freeze must already
   exist. The workflow neither changes that hold nor performs power actions.
2. Dispatch [the protected workflow](../../.github/workflows/kueue-physical-headroom.yml)
   with `plan`, the selected worker and a fresh 32-character lowercase
   hexadecimal run ID. The plan requires the known Ready worker, a fresh
   kubelet filesystem sample, immutable cached images, no active queue
   Workloads, no unrelated Pods on the target, and verifiable network policy
   isolation. A missing image ID in the kubelet report stops review. Use the
   existing separately authorized image verification path if caching is
   required.
3. Review the images, resources and target. Dispatch `apply` at the same
   infrastructure revision with the reviewed plan digest. If any bound
   worker, freeze, capacity envelope or fixture input changes, produce a
   new plan. The script installs and checks the deny policy before creating
   a Pod. It rechecks the worker and queue while sampling. Keep submitters
   quiesced until cleanup completes because the sampler does not lock them.
4. Review startup and active peaks, local readiness and all eight verified
   loopback rounds. Repeat on the other worker in a separate run. If the
   kubelet counters miss short-lived filesystem writes, capture a longer
   approved sample before using scratch results for sizing.

The fixture's Pod has a 150-second deadline independent of the operator
connection. Cleanup deletes only matching run names and creation UIDs, with
fresh resource-version preconditions. It keeps the deny policy until the
Pod is gone. If cleanup fails, inspect the exact run and retained policy
before retrying. The existing operator freeze stays in place.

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
