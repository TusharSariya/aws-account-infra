# Retained application-server power

The live installation uses automatic mode with a 30-minute idle threshold. New
installations remain in observation until their private acceptance gates pass. The laptop hosts the control-plane VM, which runs DNS, access proxies, submission controllers and the power coordinator. The two worker VMs and their disks are retained across physical power cycles.
An [earlier design](https://github.com/TusharSariya/aws-account-infra/blob/d890853/docs/plans/disposable-worker-lifecycle.md) deleted and recreated
workers on demand. It was prototyped in `prototypes/` and not adopted.
The coordinator host keys identify physical machines.

| Location | Services |
|---|---|
| Ubuntu laptop | Main VM, retained-host coordinator, direct IMM/Proxmox management |
| Laptop control-plane VM | Kubernetes API/etcd, CoreDNS, node networking, Cilium operator, Tailscale operator/proxies, wake gateways, AI lifecycle, Kueue, ARC controller/listeners, Argo Workflows controller/server, Argo CD, Prometheus, Alertmanager and Grafana after placement acceptance |
| Worker 02 (`secondary`, VM 103) | Preferred cold-wake and queue host. PostgreSQL/CNPG, Nexus and its database, Gemini Studio, local storage, backups, Loki and Alloy. |
| Worker 01 (`primary`, VM 102) | Eligible disposable overflow compute with local scratch. Original worker-local data remains fenced for rollback. |

Use the main cluster context. The in-cluster coordinator on the control plane
owns the live journal. The old laptop user service can show stale status.

```sh
powerctl() {
  kubectl -n homelab-platform exec deploy/retained-host-coordinator -- \
    powerctl --config /run/coordinator-private/private/coordinator.json "$@"
}
powerctl status secondary
powerctl status primary
```

Normal shutdown leaves demand-driven wake armed. `pause HOST` persists maintenance
intent and prevents a new wake; `resume HOST` clears it. Pause before physical work,
then request shutdown. An already committed orderly shutdown finishes before wake.
Active work is never cancelled to satisfy a shutdown request.

The configured idle period is **30 minutes**. The management release sets
`coordinator.idleSeconds` in `live/kubernetes/homelab-management/always-on.tf`.
After orderly host shutdown, mains control requires another **hour** of verified
off observations before cutting outlet power. Interrupted observations reset that hour.

Only continuous, complete observations count as idle. Active requests, streaming
connections, user jobs, backups, maintenance holds, and unknown workloads block
retirement. The two registered housekeeping monitors must finish before retirement,
but do not restart the application-idle clock or wake a sleeping host. AI's verified idle window uses the same setting. After that window,
applications stop gracefully, then Talos shuts down, and finally Proxmox powers off.
This adds shutdown time to the configured idle period.

The existing private application URLs terminate on laptop gateways. A cold request
gets HTTP 503 with `Retry-After: 10`; browser GET requests may refresh automatically.
Uploads and API writes are never replayed. Retry them after startup. Existing
authentication passes through unchanged. Health probes do not wake an application.
Kueue prefers worker 02 (`secondary`). Worker 01 (`primary`) can serve
disposable overflow and depends on Nexus on 02. Leave 01 eligible during
the known single-member degradation in #419. Investigate new failures and
keep its original data fenced. See [operator guidance](../../AGENTS.md).
After the [monitoring migration](monitoring-placement.md), Loki and Alloy
sleep with worker 02. The other three monitoring forwards and Argo CD use localhost
without a wake hold. To inspect Loki from the private operator workstation,
acquire a named hold on `secondary`, wait for readiness, and use
`kubectl -n monitoring port-forward --address=127.0.0.1 svc/loki 3100:3100`.
Release the same hold when finished. The existing wrapper's Loki path holds
worker 01.
An active sync blocks retirement. Drift and dashboard reads do not request wake.

## LLM Chat

The laptop gateway and Tailscale ingress remain available while either worker
sleeps. Both Chat deployments share a single coordinator-owned worker label.
When placement can change, the coordinator prefers an eligible Ready worker.
If both are cold and eligible, it chooses worker 02. It keeps a healthy owner
through ongoing use. PostgreSQL/CNPG, Nexus and Gemini remain on 02 during Chat
handoff. Chat uses its dedicated Supabase PostgreSQL and versioned S3 uploads.
The original `open-webui-data` PVC is retired from serving and remains protected
as a rollback artifact. Both serving pods use ephemeral local storage.

Opening or reloading a sleeping chat wakes it. A cold write wakes the server and
returns 503. Wait for readiness and retry once. The gateway never replays writes.
Viewing an already loaded conversation, Socket.IO traffic, version checks,
notifications, session renewals and automatic browser timezone updates do
not extend the idle window.

The gateway reports in-flight writes and polls the private Open WebUI run registry
every five seconds. Runs can outlive the HTTP acknowledgement. The last completion,
including cancelled tasks and file processing, starts a new idle period on the next
coordinator observation. Other workloads can extend it. The gateway closes admission
during drain and acknowledges only after a fresh empty sample. New work cancels
retirement before shutdown commits. Open WebUI stops before LiteLLM and returns
after LiteLLM and remote storage are ready. Keep one Open WebUI replica and one Uvicorn
worker because the run registry is process-local.

```sh
for host in secondary primary; do
  powerctl status "$host" | jq --arg host "$host" '{
    host: $host, observed_at: .observation.observed_at,
    state: .state | {phase, reason, paused},
    host_observation: .observation.hosts[$host] |
      {power, identity_ok, maintenance, mains, mains_transition, demand, blockers, chat}
  }'
done
kubectl get nodes -l homelab.tfdraw.dev/llm-chat-owner=true
kubectl -n homelab-services get pods -l 'app in (open-webui,litellm)' -o wide
kubectl -n homelab-services get lease llm-chat-gateway -o json |
  jq '{renewed: .spec.renewTime, activity: .metadata.annotations |
    with_entries(select(.key | startswith("homelab.tfdraw.dev/")))}'
```

The `chat` summary contains epoch seconds for `last_activity`, active HTTP `requests`,
background `runs`, unfinished writes (`pending`) and `idle_remaining_seconds`.
A null countdown means the host is not counting down. If activity is unavailable,
check gateway readiness, Lease owner and renewal, and the configured WebUI wrapper.
A missing or stale sample while WebUI is expected to run blocks retirement. The
private endpoint is intentionally inaccessible through the public proxy.

### Release and cold wake

1. Start with a reviewed revision and protected deployment checks. For a
   coordinator change, verify placement support in the management release before
   deploying the Chat release that depends on it. Run changes between requests.
   Check Argo health and sync, the original PVC and PV binding, and one owner for
   both Recreate deployments without application PVC mounts. Keep one replica
   per component when serving. Confirm fresh gateway Lease samples, private
   activity endpoint access from the gateway, and 404 for that path over Tailscale.
2. Take a private baseline of the dedicated database and object data before
   testing. Reuse the encrypted cutover baseline for migrated records and record
   legitimate later changes. Verify the same signing identity without printing
   keys. Keep the original claim and backup through acceptance.
3. Release only the validation holds from this run. Wait for 30 minutes of
   genuine inactivity with both workers eligible and no unrelated demand. Check
   Open WebUI stops before LiteLLM, then track the orderly worker and physical host
   shutdown. Watch both workers from the laptop. A health-only request may
   return 503 while asleep and must leave demand clear. If validating mains
   retirement as well, wait for the additional hour of verified off observations.
4. Open the private Chat page. Record the initial 503 and retry header,
   selected host, wake request, LiteLLM readiness, WebUI readiness and the
   first 200 over TLS. In a clean cold cycle with both eligible and fresh demand,
   verify worker 02 starts first and worker 01 stays off. Verify the post-boot
   data, application and streaming checks below. Report the starting state and
   deployed revisions with the timing. The earlier
   [cold-wake record](https://github.com/TusharSariya/aws-account-infra/issues/387#issuecomment-7958956872)
   predates the worker 02 service cutover.

### Isolated operation and handoff

Schedule a maintenance window. Turning off worker 02 takes its local services
offline, including the registry. Drain their users, jobs and backups first.
Check both hardware incident records in [AGENTS.md](../../AGENTS.md), fresh
controller observations, absence of concurrent applies and unresolved power
operations, and recovery points for 02's bindings. Keep the original 01
data volume fenced. Confirm the target is independently eligible and can
start the pinned Chat images, reach the LiteLLM providers in scope and access
Supabase and S3 without Nexus.

1. For each direction, start with the current Chat owner serving and the target
   Ready and eligible. Start with worker 02 as owner to qualify worker 01.
   Pause the outgoing physical host using `powerctl pause HOST` during the
   test, verify the recorded pause, and request `powerctl shutdown HOST`. Wait
   for the normal drain, service shutdown on 02 if applicable, and old Chat pods
   to exit. Issue fresh Chat demand after drain and shutdown have settled.
2. Require a fresh IMM observation with the outgoing chassis physically off,
   the registered identity verified, and no external maintenance interlock
   or mains transition. Keep standby AC available during the handoff so IMM
   can report the chassis state. The coordinator's pause inhibits wake and
   mains retirement. A disconnected management interface, a stopped VM or a
   NotReady node alone cannot qualify the old owner. An off or unknown relay
   also blocks handoff. Wait if evidence is ambiguous or an old pod remains
   assigned. Keep ownership and scaling under the coordinator. Never force
   power, force-delete a pod, or edit owner labels to advance the test.
3. Confirm that the old owner label clears before the target receives it.
   Check both new pod UIDs and Ready conditions on the target, their pinned
   revisions, zero application PVC mounts and the other chassis still off.
   When testing Chat on worker 01, verify PostgreSQL/CNPG, Nexus, Gemini and
   service-host-dependent admissions remain held on worker 02. Chat recovery
   does not qualify those services to run on 01.
4. Repeat for the reverse handoff after returning the target to readiness.
   Use the approved maintenance sequence to bring 02 back and verify its
   persistent claims, database, Nexus, Gemini, monitoring and backups.
   Confirm the laptop DNS, private ingress and API stayed available.
   Restore admission and retire test-only pauses and holds. Confirm no
   pending placement intent or temporary CI hold remains.

### Data, authentication and streaming checks

- On each isolated worker, make a read-only comparison through the running
  application identity. Verify database TLS and the restricted runtime role,
  migrated rows and relationships, and read back each expected encrypted S3
  version with its size and SHA-256. Confirm the original binding and signing
  identity. The [cutover evidence](https://github.com/TusharSariya/aws-account-infra/issues/386#issuecomment-7957194772)
  covers 529 migrated rows and three objects at baseline. Keep object names,
  row contents, credentials and signing material private. The protected transfer
  probe targets worker 02 and requires an empty destination. Use a separate
  read-only check for post-cutover acceptance.
- Confirm private HTTPS and successful authenticated access to existing
  history, an attachment and the model list. Verify anonymous history returns
  401. With an authorized account and a permitted model that incurs no
  purchase or paid upgrade, send one synthetic request through the real
  gateway. Observe incremental response chunks and completion. Verify the
  request or run keeps the owner awake, then clears and restarts the idle
  window. Record counts, status and timing without message text or credentials.
- Record each direction, cold wake, streaming and storage comparisons as
  distinct evidence in #384, #386, #387 and #468. Check Argo health and sync,
  required CI and the applicable protected follow-up plans. Keep #425's
  offline document indexing evidence separate.

### Recovery

If ownership, isolation or data cannot be verified, suspend the acceptance
run and keep Chat traffic closed using the approved gateway controls. Inspect
both host journals, `chat-placement.json`, the gateway Lease, deployment and
pod identities, and remote storage health. Reconcile any in-flight transition
before resuming. Use the last reviewed compatible portable release and
coordinator digest for a release rollback. Verify one owner and data before
reopening. Recover forward from PostgreSQL and versioned S3 after migration.
A return to the retired SQLite path would require a separate freeze and
reconciliation of all newer writes. Never replay the importer or remove
journals, the rollback claim, source volumes or object versions. For
worker-local service recovery see [worker 02 data recovery](worker-02-data-migration.md).

CI infrastructure operations use named Kubernetes Lease holds through
`scripts/homelab-power-hold.py`. Holds do not expire silently after runner failure.
An interrupted CI run may therefore keep a host awake until its hold is reviewed
and explicitly released. Read-only management plans do not require a worker wake.

Recovery uses the coordinator PVC mounted under
`/state/journal/`. Inspect `observations.json`, `HOST.json`,
`HOST-platform.json`, `HOST-transition.json`, and `kubectl -n homelab-platform logs deploy/retained-host-coordinator` before
resuming a blocked transition. Restoration checks resource UIDs and storage bindings
and clears only its own cordon. Never delete a journal to make a blocked transition
proceed. Never start retired VM100, replace worker disks, or force BMC power off.

`commission-sleep.py` is a manual first-cycle validation tool, requiring a stopped
coordinator and explicit observe mode. It does not create an automatic-shutdown
acceptance receipt. Once commissioning is complete, use `powerctl` for normal work.

## Recovery after management races

The coordinator reobserves transient transport errors and Kubernetes conflicts
within a bounded recovery window. New demand detected in the final pre-shutdown
check cancels retirement and restores services. Proxmox autostart and the
coordinator can both attempt VM startup; a failed start is accepted only when a
fresh direct query proves the worker is running.

Kubernetes throttling, server timeouts, internal errors and transient connection
failures also reobserve within that same deadline. A generic JSON-patch rejection
can conceal a failed resource-version check: the coordinator rereads the object
and retries only if its UID is unchanged and its resource version has advanced.
Unchanged invalid patches, replaced resources, permission failures and certificate
errors remain blocking. Retry attempts do not extend the recovery deadline.

On coordinator restart, platform restoration/quiescing resumes from its existing
snapshot with fresh identity and ownership checks. A possibly committed shutdown
is observed, never blindly repeated. If completion cannot be proved within the
recovery window, status remains blocked for explicit inspection. Restart does not
clear an existing identity/storage block.

`HOST-transition.json` and the service journal retain the action, operation number,
outcome phase and sanitized failure category. Captured API object bodies, private
configuration and raw SSH output are not logged.

For a legacy blocked start, first verify the registered VM identity and current
state, inspect the platform snapshot and protected storage, and confirm no
conflicting operator maintenance. Then use `powerctl resume HOST` with the
verified physical host key. Observe restoration and demand processing to
completion and check the resulting service health. Preserve the journal.

For durable firmware/IMM maintenance locks and optional Globe Suite mains switching,
see [server mains control](server-mains-power.md). Mains switching is disabled until
plug identity, wiring and supervised cold-cycle acceptance have been verified.
