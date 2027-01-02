# Keep metrics available while the workers sleep

Keep service names, private ClusterIPs and Grafana datasource UIDs stable.
The table describes placement after the worker 02 service cutover.

| Component | Target | Request | Data |
| --- | --- | --- | --- |
| Prometheus | Laptop, talos-cp-01 | 250m / 288 MiB | New 10 GiB retained volume |
| Alertmanager | Laptop, talos-cp-01 | 50m / 64 MiB | New 1 GiB retained volume |
| Grafana | Laptop, talos-cp-01 | 100m / 384 MiB | New 2 GiB retained volume |
| Loki | talos-worker-02 | 200m / 256 MiB | Retained worker-local data on 02 |
| Alloy | talos-worker-02 | 100m / 128 MiB | Retained worker-local data on 02 |

The laptop serves dashboards and evaluates rules through a worker shutdown.
Logs have a gap while the worker is asleep. Preserve the opt-in Alloy filter.
Grafana must tolerate an unavailable Loki datasource without waking the worker.
The current Alertmanager receiver is local. External notifications and an
independent check for loss of the laptop would be separate work.

The capacity, transfer and rollback instructions below describe the original
December 20 laptop migration, when worker-local services were still on worker
01. For current worker-local recovery use
[worker 02 data recovery](worker-02-data-migration.md).

## December 20 capacity gate

Use the main kubeconfig on the operator machine. From the repository root run
`python3 kubernetes/platform/main/monitoring_capacity.py`. This is a read-only
preflight that counts one replica per laptop service even when the worker is
off. Stop on nonzero exit. It leaves room for an extra Argo CD repo-server pod.

The December 20 preflight found 305 MiB available for scheduling against
832 MiB requested plus 256 MiB surge. The deficit rounds up to **783 MiB**.
The CPU balance after placement and surge was +505m. The revised templates
request 736 MiB. At CI load Grafana reached 355 MiB and Prometheus used
191 MiB. Keep their 512 and 1536 MiB limits. Reducing Argo CD reservations
by 480 MiB and adding 256 MiB to the VM should leave about 49 MiB beyond
the 256 MiB rollout reserve. Repeat with normal
CI and queue activity. Measure both host and VM memory, swap activity, API
latency and Prometheus WAL replay during representative load. Keep at least
512 MiB available on each machine throughout, following the
[control-plane load checks](argocd-migration.md). Resolve resource pressure
before the move. Reassess actual working sets and physical RAM before resizing
the VM or lowering requests. A positive scheduling balance alone is insufficient.

## Transfer plan

1. Verify backups and a test restore. Acquire a named primary hold through
   the [power coordinator](automatic-server-power.md). Wait for full admission
   readiness and verify no active maintenance or partially restored journal.
   Record the five source PVC and PV UIDs, paths, affinity, reclaim policies,
   current image digests and Grafana authentication settings privately.
2. Prepare three dedicated Talos laptop volumes on persistent storage. Verify
   the new 18 GiB disk identity by serial and size. Require an empty disk.
   Dry-run the additive patch in `platform/main-control-plane/monitoring-volumes.yaml`
   with `talosctl patch machineconfig --mode=no-reboot --dry-run --patch @FILE`.
   Apply only the reviewed additions. Verify three ready volumes on that disk
   and exact mounts under `/var/mnt` before creating any PV. The three XFS
   filesystems reserve 12, 3 and 2 GiB for 10, 2 and 1 GiB claims. Check the
   underlying host disk as well as the VM. Keep etcd isolated from write
   pressure. Use new, individually bound `laptop-local-retain` PVs and PVCs
   with exact hostname affinity. Leave the original worker claims intact.
3. Change the monitoring renderer and validators together. Select
   `kubernetes.io/hostname=talos-cp-01` and tolerate the control-plane
   NoSchedule taint only for the three laptop deployments. Preserve Recreate,
   numerical ownership, probes, private access and restricted pod security.
   Leave the worker selectors, claims and DNS names of Loki and Alloy unchanged.
4. Coordinate the cutover with the primary held awake. Update both automatic
   shutdown (homelab_capacity policy and platform ordering) and manual
   maintenance (platform-state.py) so only Alloy and Loki stop and restore.
   Start Loki before Alloy and stop Alloy first. Verify no previous sleep
   journal can replay a scale operation against a migrated deployment.
   Keep worker storage identity checks intact. Revalidate the remaining
   worker-only forwarding path and remove wake holds for the three laptop
   services from scripts/powerctl-cluster.sh once adopted.
5. Stop each source writer cleanly and copy its offline data with ownership
   and permissions intact. Include Prometheus WAL, Grafana SQLite sidecars,
   plugins and encryption configuration, and Alertmanager silences. Verify
   checksums before switching the claim reference. Keep a single writer per
   database. Start Alertmanager, Prometheus and then Grafana.
6. Use the existing kubelet power-intent label to suppress Loki and Alloy
   target alerts only during confirmed intentional primary sleep. Keep the
   laptop targets independent. Test missing intent, unexpected outages, wake
   grace, delivery and resolution. Confirm Cilium permits local and remote
   kubelet scrapes with verified TLS and cross-node access to Loki.
7. Verify historical data, a fresh metric, dashboard and Viewer access,
   silences and ready endpoints. Release only the migration hold. Across an
   idle shutdown and wake, prove that the three laptop services stay ready,
   samples continue, Grafana reads cause no wake, and Loki and Alloy resume
   with their original claims. Repeat persistence checks after a planned
   VM restart. Update the live placement record after acceptance.

## Rollback

If a check fails, keep the primary available through the coordinator and
stop the new writers. Preserve the new data and reconcile any writes since
cutover before reverting. Restore the original release, claim references,
controller ownership and alert rules as a set. Verify all five original
volume identities and application health before releasing the hold. Never
delete the source volumes as part of the transfer.

## December 20, 2026 cutover

The laptop boots to `multi-user.target` with NetworkManager and SSH enabled.
The original single-member VM now runs with 3 vCPUs and 5632 MiB RAM.
The VM restart preserved the etcd member, all four node UIDs and 60 PV/PVC
identities. The API answered ready after 97 seconds. Cilium rate-limited
endpoint creation on startup. Wait for both DNS replicas and the controllers
to recover before making placement decisions.

| Check | Before resize | After resize, before transfer |
| --- | ---: | ---: |
| Lowest host available memory in ten minutes | 1120 MiB | 776 MiB |
| Lowest Talos available memory | 1341 MiB | 1630 MiB |
| Successful API probes | 40/40 | 40/40 |
| Helm renders | 80 | 80 |
| Scheduling margin after 736 MiB and 256 MiB reserve | -207 MiB | 45 MiB |

After transfer the control plane retains 705m CPU and 301 MiB of unrequested
memory including the reserve. Serialize rollouts. Use
`argocd_capacity.py` for the live check after migration. The pre-transfer
check deliberately refuses already-moved workloads.

The new disk has three XFS filesystems with 12, 3 and 2 GiB for Prometheus,
Grafana and Alertmanager. Verify by serial and mount name, since partition
order is not a contract. The original worker volumes stay bound and offline.
The copy used non-root, tokenless pods with read-only sources and fresh
destinations. Keep archives private, including the Grafana database. A
stream interrupted on the workstation was excluded from the restore. Staging the archive
on the laptop first allowed the transfer to finish. Check each archive's
digest off-host, compare every file on the mounted destination with the
source, and run SQLite integrity checks before starting any new writers.

The three destination volumes matched 99 source files. The first replay
returned the original five timestamped monitoring samples. All eight
targets reported up with both workers running. The existing Grafana Viewer
connection could query Prometheus. The coordinator can patch only Loki and
Alloy in the monitoring namespace. Normal idle shutdown remains enabled.
