# AI Chat rehearsal backup

Run from a private workstation with the reviewed main checkout, Python 3.12+
with SQLite serialization, age, and the enrolled laptop SSH host key.
Use a private directory and a separate offline age identity. Keep a second
protected copy of that identity. Never upload decrypted records or keys to
Actions, issues or Git.

    python3 backup.py capture --identity "$KEY" "$DIRECTORY"
    python3 backup.py verify --identity "$KEY" "$SNAPSHOT"

The helper checks the main API address and original volume, reads the live
SQLite databases with the online backup API and packages uploads, database
relationships, configuration, authentication records and WEBUI_SECRET_KEY.
The encryption and restore checks run on the workstation. Only encrypted
bytes go to a temporary file, and the final link appears after successful
decryption and full comparison. Provider keys remain in llm-chat-secrets.
A changed database, stray upload, nonempty vector collection or failed
integrity check blocks the rehearsal.

This online snapshot is for rehearsal. For the final copy freeze writes,
confirm all gateway and application work is drained, keep the original pod
running through capture and verify the final encrypted backup independently.
Keep the original PVC and existing runtime Secret unchanged. Never replay
a rehearsal copy over newer writes.

## Offline migration rehearsal

Run `./rehearse.sh "$KEY" "$SNAPSHOT"` on a trusted Docker host with
amd64 support. The script shares loopback between two containers in an
isolated network namespace with no external interfaces or published ports.
The same Open WebUI digest as production runs Alembic against a disposable
PostgreSQL 17 database with pgvector. The private key stays on the host.
Database storage and the upload mirror use tmpfs. Container logs are disabled.
Use encrypted swap or a host with swapping disabled.

The importer checks the source table set and revision, rejects unsupported
populated tables and translates only the file paths. It compares every row
including credentials, session data, settings and JSON text after conversion.
Object checks use the full target keys and SHA-256. The rehearsal forces
corruption during verification, retries after transaction rollback and rejects
a second import into the populated database. It removes the database on exit.

This drill makes no external writes. The separate Roles Anywhere test covers
real object storage with synthetic bytes. Before final transfer require a new
drained capture, real S3 readback for every object, verified TLS to the
dedicated project, an empty destination and the unchanged signing Secret.
Keep the PVC through recovery acceptance. If any new writes have reached
PostgreSQL, freeze and reconcile those writes before considering PVC rollback.

The rehearsal now also boots two independent containers in sequence against
the restored PostgreSQL copy. Each uses the same activity adapter, restored
signing material, fresh in-memory caches, offline models and the pgvector
client. Neither can reach an external network. The test requires readiness,
an idle activity report, denial of anonymous conversation access, preserved
settings, authentication and association records and an empty initialized
vector table. Startup output stays on tmpfs. This does not test a live user
login, remote S3 access or a worker failover.

## Offline document embedding rehearsal

Run `./rehearse.sh --offline-embeddings` with Docker and amd64 support.
It needs no snapshot or credentials. It seeds two independent model caches
from the pinned app image. A synthetic account uploads and indexes a text
file against disposable PostgreSQL 17 and pgvector. A fresh WebUI container
with fresh app storage signs in and retrieves that passage from the same
database using the persisted local embedding settings. The app and database
share an isolated loopback interface. Use the existing S3 verification for
object storage acceptance.

The chart takes its read-only cache from the verified
[Apache-2.0 MiniLM revision](https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2/tree/1110a243fdf4706b3f48f1d95db1a4f5529b4d41)
in the pinned Open WebUI image. The retained settings are the local
SentenceTransformer engine and `sentence-transformers/all-MiniLM-L6-v2`.
An image or model update requires checking the snapshot, file digests and
license, then rerunning the offline rehearsal. The protected rollout should
check the memory request on both eligible workers, observe the seed and
readiness times, and confirm the persisted model and engine settings.

## File transfer during the protected cutover

Use objects.transfer_s3 only inside the drained transfer with a fresh verified
snapshot, the TLS-verified chat_runtime connection and the WebUI S3 client
using the enrolled Roles Anywhere credential process in us-east-1. There is
no standalone upload command. Do not log SDK events, exception details,
snapshots or object names.

The importer checks database identity, schema, destination emptiness and
row equality before asking for files. A missing key gets one conditional
write with an explicit SHA-256 checksum and SSE-S3. Each current object must
have a version, match the expected size and pass byte-level digest comparison
before PostgreSQL commits. The current version must also match any version
just created. An existing matching object permits resuming an interrupted
copy without a new write.

S3 writes survive a database rollback. Keep writers frozen, retain the
encrypted snapshot and inspect both destinations before retrying. On a
conflict or ambiguous commit, reconcile the database and current versions
first. Never delete an object or force an overwrite as part of a retry.

## Protected first release

Run from a clean reviewed PR checkout on the enrolled private workstation.
Use the live laptop cluster and hold both workers through acceptance. Confirm
both Ready, storage readable, controller placement support deployed, Argo
synchronized and no active Chat requests or runs. Do not proceed if either
destination contains unaccounted data. Keep the encrypted backups outside Git.

1. Verify the public client leaf with the dedicated certificate check. Use
   `python3 apps/platform/llm-chat/operator_cutover.py enroll` once. This
   creates the storage Secret only if absent. The CA signing key stays offline.
   Rehearse the current source and check access from worker 02.
2. After CI and plan review, run
   `python3 apps/platform/llm-chat/operator_cutover.py freeze --head "$(git rev-parse HEAD)"`.
   The private operator closes the gateway Service, checks fresh idle telemetry,
   captures and independently decrypts a new backup, and stops the original
   writers. The immutable receipt binds the PR, live identities and fingerprint
   for one hour. The selector remains closed through verification.
3. Request the protected apply on this head. The release checks the signed-in
   owner label event, protected release tag and exact plan. A disposable pod
   on worker 02 checks the destination using verified TLS and temporary S3
   credentials. The transfer pod mounts the original volume read-only on
   worker 01. It verifies the frozen source against the receipt, runs the pinned
   application migrations and imports into the private schema. Neither backup
   contents nor signing keys are sent to Actions logs or artifacts.
4. Check Argo revision, single owner, both application pods and the retained
   volume. Verify the account, conversations, settings, messages, uploads and
   signing material against the encrypted backup. Recreate the pods and
   repeat the checks. Run `python3 apps/platform/llm-chat/operator_cutover.py reopen`
   only after successful verification. Verify private access and remove the
   used receipt and operator holds.

On any failure keep traffic closed. Inspect the source, current object versions,
target row counts, application revision and durable hold before retrying. Never
blindly rerun a transaction whose outcome is unknown. Before any destination
writes, the original Deployments can be restored to one replica on primary,
then the gateway selector restored to app=llm-chat-gateway after checking the
retained PVC and health. After commit, recover forward from verified PostgreSQL
and S3 data. Reconcile new writes before considering a return to SQLite.

## Authenticated streaming acceptance

On the private workstation, confirm the gateway health, Chat owner and both
ready pods for the worker under test. Use an existing authorized Open WebUI
credential and verify that the selected plain chat model and provider account
can serve the test without charges. Run the probe once against the same HTTPS
origin used by the browser.

    python3 apps/platform/llm-chat/stream_probe.py "$CHAT_ORIGIN" --model "$CHAT_MODEL"

Enter the existing Open WebUI bearer credential at the hidden prompt. Keep
the credential out of the shell history, arguments, environment and evidence.
The probe first checks anonymous model access is denied. It then sends a
synthetic prompt with no saved-chat or browser session identifier and requires
multiple text frames, a finish reason and the SSE completion marker. The only
success output contains the frame count and elapsed times. Compare the first
text and completion times when investigating gateway buffering. If the gateway
reports startup, verify readiness before running the probe again.

The browser uses a separate Socket.IO path for interactive completions.
During the approved live test, sign in normally and use a dedicated synthetic
test conversation with the same model. Observe text arriving in the browser
before completion and confirm the reply finishes without a reconnect. Observe
the gateway Lease or coordinator Chat summary while generating and after the
reply. Record the active request or run, its return to zero, and the updated
last-activity time. Correlate the UTC timestamps with the worker, pod
readiness, Argo revision and outcome. Keep response text, browser traffic
captures and credentials out of the evidence.

### Isolated streaming rehearsal

Run the pinned WebUI and its activity adapter with a disposable account and
synthetic provider. This uses no production credentials, data or provider
account. The container has only loopback networking and stores its database
in tmpfs. Run from the repository root on a Docker host with amd64 support.

```sh
docker run --rm --network none --log-driver none --platform linux/amd64 \
  --read-only --tmpfs /tmp:rw,size=256m --tmpfs /app/backend/data:rw,size=256m \
  -v "$PWD/charts/homelab-llm-chat/chat_activity.py:/opt/chat-activity/chat_activity.py:ro" \
  -v "$PWD/apps/platform/llm-chat:/rehearsal:ro" \
  -e HOME=/tmp -e PYTHONPATH=/app/backend -e OFFLINE_MODE=true \
  -e HF_HUB_OFFLINE=1 -e TRANSFORMERS_OFFLINE=1 -e ENABLE_OLLAMA_API=false \
  -e ENABLE_SIGNUP=true -e ENABLE_PERSISTENT_CONFIG=false \
  -e ENABLE_VERSION_UPDATE_CHECK=false -e RAG_EMBEDDING_ENGINE=openai \
  --entrypoint python3 \
  ghcr.io/open-webui/open-webui@sha256:60a7f8f23f1bbc06771a55c304d2144c0839ecd0733dd19c564e80867ee00e40 \
  /rehearsal/rehearse_stream.py
```

The rehearsal checks anonymous access denial, an authenticated completion
with delayed text frames, work counted during generation and a return to idle.
Use the live steps above to verify the ingress, LiteLLM, browser, and worker
placement.

## Verify independent serving and failover

Use a reviewed checkout and the same enrolled workstation as the cutover. Start
with worker 02 serving and worker 01 physically off. Confirm host identity and
physical power through the coordinator's enrolled management observation.
Kubernetes readiness alone cannot establish isolation. Leave the retained PVC
fenced. Coordinate the normal managed drain and shutdown with the Nexus,
PostgreSQL, Gemini and CI owners before isolating worker 02. Confirm those
services recover on 02 afterward. Keep the other worker available to wake.

Keep the Chat application idle and avoid logins, uploads and writes during the
comparison. From the repository root, use a private directory outside Git.

```sh
umask 077
receipt_dir=$(mktemp -d)
python3 apps/platform/llm-chat/verify_topology.py capture talos-worker-02 "$receipt_dir/chat.json"
```

Once the coordinator has confirmed physical isolation of 02, let it place both
Chat pods together on 01. Use ordinary private gateway demand if needed. Check
that the previous owner's pods have exited and that only the new worker holds
the owner label. An unreachable kubelet is insufficient to transfer ownership.
If the handoff stalls, recover the previous owner through the managed path and
investigate the coordinator's guard. Never force-delete old pods or move the
owner label manually to make the drill pass.

```sh
python3 apps/platform/llm-chat/verify_topology.py compare talos-worker-01 "$receipt_dir/chat.json"
```

Each sample requires one ready replica of each application on the indicated
owner, Argo Synced and Healthy, and the same retained, unmounted claim bound
to the worker 02 copy. The verifier also checks the original Released PV on 01.
The probe uses the live WebUI pod's TLS-verified database connection in read-only
mode and downloads existing encrypted, versioned S3 objects with temporary
credentials. It checks the migrated record minimums and compares the observed
rows, object versions and contents, and the active signing key. S3 reads are
bounded to 100 referenced paths and 64 MiB. The receipt stays private. Record
only the observed workers, aggregate counts and pass or fail in the issue.
Recheck unexpected data changes privately before continuing the drill.

Confirm authenticated streaming separately after the data comparison. Recheck
normal gateway health, absence of temporary power holds and the required
service placements after restoring normal operation. Compare again on 02 if
moving Chat back before allowing new writes. Keep the original backup and PVC.

## Protected interactive release

Apply the shared Kueue policy and the updated private gateway and coordinator
through their protected management release first. Verify the interactive
priority is 1000, the host-ready admission check is active, and measured quota
can fit the grouped requests on both eligible workers. Use a separate reviewed
application change to set `groupedAdmission: true`.

1. In a maintenance window, close the gateway Service selector using the
   existing `app=llm-chat-gateway,homelab.tfdraw.dev/chat-maintenance=true`
   fence. Put a new unique `parked:<uuid>` value in the gateway Lease annotation
   `homelab.tfdraw.dev/chat-drain`. Confirm the Service endpoints disappear.
2. While the writers are still running, require a fresh
   `homelab.tfdraw.dev/chat-status` sample with zero `pending` and `runs` and
   `drained` equal to the token. Require `homelab.tfdraw.dev/active=0`. Then
   park both Deployments at zero replicas. Wait for their Pods and Chat Kueue
   Workloads to disappear, and for both `homelab.tfdraw.dev/chat-startup-ack`
   and `homelab.tfdraw.dev/chat-parked-ack` to equal the current token.
3. Run the SHA-pinned protected release with an empty infrastructure plan.
   It verifies the parked fence, writer identities, existing Helm and Argo
   ownership and retained PVC before and after sync. The worker 02 copy is
   Bound with reclaim policy Retain. The original worker 01 PV is separately
   Released with reclaim policy Retain. It leaves ingress fenced and the
   Deployments parked. The original importer is excluded.
4. Verify the protected release succeeded before clearing the Lease token and
   restoring the original gateway Service selector. A fresh private browser
   navigation should create one interactive Workload. Observe its assigned
   worker, both container probes, the ready gateway path and foreground
   streaming. Keep a record of expiry and release of Pod and quota after
   a failed startup before acceptance.

For rollback, revert the grouped value in a reviewed release that retains
the parked release tooling. Repeat the drain and park steps. The protected
rollback removes the grouped hostname pin while parked and restores the prior
split portable layout against the same remote data. Keep ingress fenced if
a preflight or sync fails, and use the live evidence to resolve the failure
before retrying. The original local PVC remains a separately fenced recovery
source.
