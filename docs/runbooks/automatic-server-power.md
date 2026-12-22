# Retained application-server power

The live installation uses automatic mode with a 30-minute idle threshold. New
installations remain in observation until their private acceptance gates pass. The laptop hosts the control-plane VM, which runs DNS, access proxies, submission controllers and the power coordinator. Worker VMs
102 and 103 and all application disks are retained across physical power cycles.

| Location | Services |
|---|---|
| Ubuntu laptop | Main VM, retained-host coordinator, direct IMM/Proxmox management |
| Laptop control-plane VM | Kubernetes API/etcd, CoreDNS, node networking, Cilium operator, Pi-hole, Tailscale operator/proxies, wake gateways, AI lifecycle, Kueue, ARC controller/listeners, Argo Workflows controller/server, Argo CD, Prometheus, Alertmanager and Grafana after placement acceptance |
| Worker 01 | Open WebUI and LiteLLM, PostgreSQL/CNPG, Nexus/database, local storage provisioner, backups, capacity collectors, Loki and Alloy, preferred job/runner and AI compute |
| Worker 02 | Eligible overflow job/runner compute and node networking while awake |

Use the main cluster context. The in-cluster coordinator on the control plane
owns the live journal. The old laptop user service can show stale status.

```sh
powerctl() {
  kubectl -n homelab-platform exec deploy/retained-host-coordinator -- \
    powerctl --config /run/coordinator-private/private/coordinator.json "$@"
}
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
without a wake hold. Use the Loki forward for logs during a sleep cycle.
An active sync blocks retirement. Drift and dashboard reads do not request wake.

## LLM Chat

The laptop gateway and Tailscale ingress remain available while the primary sleeps.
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
after storage and LiteLLM are ready. Keep one Open WebUI replica and one Uvicorn
worker because the run registry is process-local.

```sh
powerctl status primary | jq '{state: .state | {phase, reason}, primary: .observation.hosts.primary | {demand, blockers, chat}}'
kubectl -n homelab-services get lease llm-chat-gateway -o json | jq '.metadata.annotations | with_entries(select(.key | startswith("homelab.tfdraw.dev/")))'
```

The `chat` summary contains epoch seconds for `last_activity`, active HTTP `requests`,
background `runs`, unfinished writes (`pending`) and `idle_remaining_seconds`.
A null countdown means the host is not counting down. If activity is unavailable,
check gateway readiness, Lease owner and renewal, and the configured WebUI wrapper.
A missing or stale sample while WebUI is expected to run blocks retirement. The
private endpoint is intentionally inaccessible through the public proxy.

### Rollout and acceptance

1. Reconcile outstanding chat chart changes before deploying. Check the existing
   PVC identity, models and worker readiness. Avoid restarting a busy WebUI.
2. Deploy the application chart through the application workflow first. Check that
   the gateway pod can read `http://open-webui:8080/_power/chat-activity` and
   that the same path through Tailscale returns 404. Verify authentication.
3. After the image workflow passes, pin its digest. Apply the management release
   from main via `homelab-ci-admission` with a primary hold during validation.
   Use `powerctl hold primary --token chat-rollout --reason chat-validation`
   before rollout, then check status. Inspect gateway and coordinator readiness,
   fresh counts while sending a test message, and unchanged activity during
   background refreshes. Release only this hold with
   `powerctl release primary --token chat-rollout` when verified.
4. With no other demand, leave the tab open through the full 30-minute idle
   period. Confirm orderly worker and host shutdown, then an hour of continuous
   off before mains retirement. Verify no passive re-wake. Reopen chat and
   verify the same PVC, conversation history, model list and response streaming.
5. If validation fails, retain the hold on an awake host and restore the previous
   management chart and coordinator digest before reverting the WebUI wrapper.
   Check for an unfinished transition first. Never remove journals or the PVC.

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
conflicting operator maintenance. Then use `powerctl --config PRIVATE.json resume
primary`. Observe restoration and demand processing to completion; a successful
command submission alone is not proof of recovery. Never delete the journal.

For durable firmware/IMM maintenance locks and optional Globe Suite mains switching,
see [server mains control](server-mains-power.md). Mains switching is disabled until
plug identity, wiring and supervised cold-cycle acceptance have been verified.
