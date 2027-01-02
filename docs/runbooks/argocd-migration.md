# Argo CD application migration

**Status: complete.** Checked on 2026-12-24. Argo CD runs on the control plane and manages
AI Chat (`homelab-llm-chat`) and Gemini Studio (`homelab-gemini-studio`). Both now run on
worker 02. The release workflow pins each app to a reviewed revision and asks Argo CD to
sync it. Nothing deploys automatically on merge.

Still current: [Dashboard and release access](#dashboard-and-release-access) and
[Recovery](#recovery). The load test in [Platform sequence](#platform-sequence) is still the
gate for control-plane changes. Everything else is the December 2026 migration record, and
its worker 01 placement no longer applies. Don't run the transfer steps again.

The platform installer owns Argo CD. Monitoring, logging, Nexus, PostgreSQL,
wake gateways, ARC, Kueue and Argo Workflows keep their existing owners.
At the time, all five application Deployments stayed on worker 01. The files under
`live/kubernetes/homelab/transfers/` were copied into the parent
root in separate reviewed PRs. Never apply the Application templates directly.

## Baseline and stop condition

On 2026-12-20 the main cluster had no Applications. Both retained Helm
manifests matched the rendered application specs and live API dry runs.
The three PVCs were bound to worker 01 with Retain. Recheck before adoption.

The existing ten-minute test took 41 samples over 604.6 seconds. Minimum
MemAvailable was 1,436 MiB on the host and 1,203 MiB in Talos. Swap activity
totalled 68 KiB. In a separate overlapping series all 40 API ready checks passed,
with no ARC runner or admitted Kueue workload observed. This is an idle baseline.
It cannot authorize placement.

| Control-plane component | Peak sampled CPU (m) | Peak working set (MiB) |
| --- | ---: | ---: |
| ARC listener, highest of five | 1.4 | 11 |
| ARC controller | 3 | 32 |
| Workflows controller / server | 4 / 3 | 31 / 37 |
| Tailscale operator | 10 | 46 |
| Kueue controller | 28 | 133 |
| Coordinator | 211 | 70 |
| API server | 731 | 1,581 |

The coordinator inventories 16 resource kinds every 15 seconds, or every
five seconds during wake/restore, plus fresh safety checks at transitions.
The API recorded 5,869 requests over about 614 seconds including the probes.
Lease PUTs accounted for 2,056, Lease PATCHes for 243 and Application LISTs
for 38. These counters cover all clients. They do not attribute individual
calls to the coordinator. Preserve the freshness deadline and shutdown
interlocks. Correlate client audit records with a busy interval before
changing the polling cadence.

### Concurrent CI baseline

A second 600-second run on the original VM included 41 capacity samples,
80 local Helm renders and 40 successful API probes. ARC pods and admitted
Kueue work overlapped for 39 of 40 observations. Peak runner pod count was
29 including gated pods. Peak admitted workload count was 11. Minimum
available memory was 1,401 MiB on the host and 1,164 MiB in Talos, with
104 KiB of swap traffic. The overlapping API counter interval recorded 9,446
requests, including 2,007 Lease PUTs and 253 Lease PATCHes.

| Component | Peak CPU (m) | Peak working set (MiB) |
| --- | ---: | ---: |
| ARC listener | 4.5 | 20.4 |
| ARC controller | 51.2 | 42.4 |
| Workflows controller / server | 3.4 / 1.9 | 32.6 / 32.4 |
| Tailscale operator | 8.4 | 54.1 |
| Kueue controller | 128.2 | 203.8 |
| Coordinator | 365 | 85.8 |
| API server | 1,000 | 1,560 |

Keep Kueue at 100m and 256 MiB. Its sampled working set exceeded the
proposed 192 MiB. The four other values files save 500m and 416 MiB while
keeping limits unchanged. Preserve both CoreDNS replicas and the API server
requests. The original VM had 2,000m and 4,065,564 KiB allocatable, with
1,735m and 3,276 MiB requested. Adding 650m/1,024 MiB for Argo CD and
10m/32 MiB for the proxy after those savings leaves only 105m and about
54 MiB. A single repo-server surge needs 200m and 256 MiB. Serialize future
controller upgrades and verify the remaining capacity against active pods.

### First resize trial

Worker 02 returned to Ready and passed the network check before maintenance.
Its automatic mains cutoff remains disabled pending separate recommissioning.
Do not use a physical power cycle to test this migration.

The 3 vCPU, 5632 MiB guest recovered with the same etcd member, four node
identities and 30 persistent volume and claim identities. Both DNS replicas
recovered after transient Cilium endpoint creation throttling. The five Helm
releases were unchanged after the baseline deployment.

The 605-second trial **failed**. Three of 41 host samples fell below 512 MiB
between 60 and 90 seconds. The minima were 497 MiB on the host and 1943 MiB
in Talos. Swap traffic totalled 6980 KiB. All 39 recorded API probes passed.
There were 80 local Helm renders and up to nine admitted workloads. Startup
working sets were higher than steady usage. Keep existing limits, check for
restarts and OOMs and repeat the gate before accepting lower requests.

A second 605-second trial on the same VM passed after the cold start.
Across 41 samples, minimum available memory was 814 MiB on the laptop and
1878 MiB in Talos. Swap traffic totalled 7764 KiB without sustained swapping.
All 40 API probes passed during simultaneous CI and scheduling. There were
80 local renders, up to 16 runner pods and 15 admitted workloads. The API
recorded 11960 requests, including 2063 Lease PUTs. The API server peaked
at 1043m and 1505 MiB, the coordinator at 398m and 77 MiB, and Kueue at
95m and 167 MiB. The operator peaked at 68 MiB with 27 MiB resident at
the steady-state spot check. Check memory pressure on rollout. The steady
result does not erase the cold-start failure.

At 5632 MiB the live scheduling projection left only 605m and 141 MiB after
Argo CD and its proxy. Returning 256 MiB to the host and applying the proposed
request changes projects about 1105m and 301 MiB free. Recheck actual
allocatable memory and pod requests before installation. A projection alone
does not authorize placement.

## Revised VM and request measurements

After the request reductions, the 5632 MiB trial peaked at 21 runner pods
and 20 admitted workloads. Minimum available memory was 743 MiB
on the host and 1909 MiB in Talos. All 40 readiness probes passed.

The revised VM ran with 3 vCPUs and 5376 MiB after a verified etcd snapshot
and graceful restart. The etcd member, four node UIDs and 30 persistent
claim and volume pairs matched. Cilium briefly rate-limited endpoint creation
during startup. Wait for both DNS replicas, all five listeners and gateway
health before releasing the restart freeze.

The ten-minute pre-placement test had 41 memory samples and 80 Helm renders.
Minimum available memory was 774 MiB on the host and 1740 MiB in Talos.
Swap traffic totalled 4 KiB. All 40 API probes passed. Runners and admitted
work overlapped in 24 samples and both counts peaked at three. This was
lighter CI traffic than the previous trial. Repeat under load after placement.

Kubernetes reported 4323256 KiB allocatable and requests of 1235m and
2860 MiB. The four components and proxy leave 1105m CPU and 305 MiB of
scheduling headroom. A 256 MiB repo-server surge leaves just 49 MiB.
Serialize upgrades and verify current requests before each rollout.

## Platform sequence

1. Use the main kubeconfig, VIP `10.0.0.231` and a primary maintenance hold.
   Publish the reviewed Gemini baseline separately, with the private gitlink,
   three digests and current coordinator pin intact. Do not publish private
   application sources, data, tokens or unreviewed working files. Keep both
   Helm resources active. Inspect the normal plan and use the reviewed
   `apply` label and prod workflow for each staged change.
2. Trial the request changes with unchanged limits. During simultaneous ARC
   builds, Kueue scheduling and Helm renders, run the following on the laptop
   from a checkout with the private Talos credentials. Record readiness,
   OOMs, restarts and pod working sets from the kubelet stats summary,
   including the API server. Require both DNS replicas, healthy etcd, Cilium,
   Kueue, ARC, Tailscale and gateways. Record a fresh monitoring acceptance
   with `component` set to `monitoring`, an ISO-8601 UTC `completed` timestamp
   and true values for `passed`, `concurrent_ci`, `scheduling`, `helm_rendering`
   and `services_healthy` only after observing the corresponding checks.

   ```sh
   umask 077
   python3 platform/main-control-plane/capacity.py --seconds 600 --output "$PRIVATE/before.json"
   python3 kubernetes/platform/main/argocd_capacity.py
   ```

   Require at least 512 MiB available on both machines throughout, no sustained
   swapping and enough surge capacity. Revert unsuccessful trials through
   reviewed values. If necessary arrange a **separate maintenance window** for
   3 vCPUs and at most 5.5 GiB RAM. Verify host reserves, preserve original
   VM configuration and take and verify an etcd snapshot before the API outage.
   Repeat all gates after resizing. Restore the previous configuration on failure.
3. Ensure no unfinished power journals. Keep worker 01 held awake across the
   coordinator upgrade and placement. Use `homelab-coordinator-image` on the
   reviewed controller revision. Verify the runtime tests, scan and immutable
   digest before changing `coordinator.image`. Ship the new image and removal of
   the worker-era scale Role together. Confirm the coordinator can list Applications
   and cannot patch Argo CD Deployments or StatefulSets. Keep its gateway
   permissions unchanged. Never replay a pre-cutover journal against new placement.
4. Save the prior Kustomize render, RBAC and private configuration. Use the
   existing installer from the checkout. The destination Secret specifies only
   namespace scope and uses in-cluster ServiceAccounts. The public infrastructure
   repository needs no credential. Git submodules remain disabled.

   ```sh
   python3 kubernetes/platform/main/install.py argocd --kubeconfig "$KUBECONFIG" \
     --acceptance "$PRIVATE/monitoring.json" --capacity "$PRIVATE/before.json"
   python3 kubernetes/platform/main/accept-argocd.py --kubeconfig "$KUBECONFIG" --output "$PRIVATE/core.json"
   python3 platform/main-control-plane/capacity.py --seconds 600 --output "$PRIVATE/after.json"
   python3 kubernetes/platform/main/argocd_capacity.py
   ```

   Repeat the concurrent load and service checks. Verify every active Argo CD pod
   on talos-cp-01, GitHub access only from repo-server, no unexpected external
   egress and no Applications yet. If placement fails, restore the previous
   platform render and coordinator image/RBAC while held, remove only newly
   introduced access bindings and stop. Preserve Redis, admin credentials and CRDs.

## Dashboard and release access

Use the localhost TLS port forward in the platform README. Run the initial
acceptance before rotating the bootstrap password. Use Argo CD account
management to set a unique password for `dashboard`, mint an expiring token
for `release-ci`, rotate admin into protected emergency storage and remove the
initial password Secret after checking recovery. Never store passwords in
Git, command arguments or CI logs. Verify the dashboard can read the project
and cannot sync, override, update or delete an Application. Check that anonymous
requests to the Applications API fail.

Run `python3 kubernetes/platform/main/dashboard.py`
on the owner's signed-in machine. Review the exact current login. Back up the
existing tailnet policy and merge the generated fragment privately. Remove
overlapping grants, ACLs and Funnel access only after reviewing other consumers.
Run the owner test and all three tagged-device denial tests. If there is a second
member, include `--denied-login "$OTHER_LOGIN"` in both commands. With a
read-only policy token in `TS_POLICY_READ_TOKEN`, rerun with `--enable`.
This validates the active policy before applying the separate Ingress.
Check https://argocd.tail2f646b.ts.net with TLS verification, confirm denials
from a second identity and verify no primary wake lease results from browsing.
If access differs, remove the dashboard Ingress and restore the saved policy.

Use the existing prod job. Require the owner to apply the `apply` label to
the exact reviewed head, after reviewing the plan. Only that label event
may release. Pushes require removal and reapplication of the label. Check
the active merge SHA, same repository, main target and outstanding reviews.
The existing prod environment permits PR merge refs and has no separate
required reviewers. Keep the Argo CD token and backup receipt scoped to prod.
The short-lived apply job token creates the tag. Checkout does not persist it.
Require an active ruleset matching `refs/tags/homelab-release-*` with no
bypasses or exclusions and both update and deletion disabled. If a release
fails after the hold is acquired and handoff begins, the hold remains active.
Match its UID and GitHub run ID before releasing after verified recovery.

## Transfer one release (completed)

1. Start with `unit=gemini`. Keep the worker held and exclude concurrent writes
   during backups. Create and restore-test an application-consistent private
   export including Gemini saved chats, catalog and generated data, or Open WebUI
   database and conversation history. Capture representative conversation IDs
   privately. Do not copy a running SQLite database without its consistent backup.
2. With an initialized OpenTofu application root and a private directory outside
   the checkout, run the following. The second invocation saves state and Helm
   revision Secrets and hashes the independently verified data export. Protect
   all files and keep an encrypted off-host copy.

   ```sh
   python3 scripts/argocd_release.py "$unit"
   python3 scripts/argocd_release.py "$unit" --backup "$PRIVATE/$unit" --verified-data "$EXPORT"
   ```

   Set the temporary prod secret `ARGOCD_BACKUP_RECEIPT` from the resulting
   `receipt.json`. The receipt expires within 24 hours and binds the release,
   state, retained manifest, live pod and storage identities. A changed backup
   or restarted pod requires fresh verification.
3. In the handoff PR copy `live/kubernetes/homelab/transfers/$unit.tf.tmpl` over
   `live/kubernetes/homelab/$unit.tf`. Require exactly one forget and all
   remaining resources unchanged. No deletes, replacements or other deploys.
   The existing apply workflow acquires and verifies the primary hold, checks
   the backup, stores the reviewed merge SHA under a protected tag, applies
   the saved plan, then requests a manual sync at that SHA. No automatic sync,
   force, prune, replacement or cascading finalizer. The five named replica
   exclusions apply during diff and sync. See the [Argo CD sync options](https://argo-cd.readthedocs.io/en/release-3.5/user-guide/sync-options/).
4. Require Synced and Healthy for the exact revision, annotation tracking,
   unchanged pods, PVC/PV UIDs, worker affinity and images. Check existing
   conversations. Verify an empty follow-up OpenTofu plan and remove the receipt.
   Repeat from step 1 with `unit=llm-chat` only after Gemini passes.
5. Exercise a reviewed application change via CI. While awake, introduce a
   reversible, reviewed non-replica change to a tracked field. Require OutOfSync
   without remediation, undo the change and verify recovery. Simulate sleep
   and restore using the coordinator tests and a controlled replica exercise.
   Check that sync blocks shutdown, replica-only changes are ignored, browsing
   and refresh cause no wake, gateways still signal demand, and Kueue still
   gates dispatch. Never physically shut down or wake a host as part of this test.

## Recovery

Freeze further deploys and hold the worker. For a failed release, select the
previous verified protected tag and verify its SHA. Use the protected release
identity to reset the Application target to that SHA and explicitly sync that
revision without prune, force or replacement. Check readiness, conversations
and volume identities before unfreezing. Never retarget the protected tag.

For a failed handoff, stop synchronization, wait for in-flight operations to
finish and inspect finalizers. Require no cascading finalizer. Remove only the
Application with `--cascade=orphan`. Check every retained object and release
revision. Restore the previous Helm resource definition in the reviewed
checkout. Preview an import block for `helm_release.gemini[0]` with ID
`homelab-services/homelab-gemini-studio` or `helm_release.llm_chat` with ID
`homelab-services/homelab-llm-chat`. Require import only, no mutation or
replacement. Reimport the retained release through the controlled recovery
procedure and verify a second empty plan. Never run Helm uninstall, delete
claims, force-push state, or use a normal deployment to recreate missing state.

## Monitoring capacity adjustment

The subsequent laptop rollout measured peak working sets of 6.7 MiB for
Redis, 29.7 MiB for the API, 30.2 MiB for repo-server and 186.5 MiB for the
application controller. Reserve 64, 96, 128 and 256 MiB respectively. These
544 MiB free 480 MiB compared with the initial reservations above. Keep CPU
and memory limits unchanged and continue to budget 200m and 256 MiB extra
for a serialized rollout. Check live headroom before adopting monitoring.
