# Keep metrics available while the workers sleep

Transfer the three worker-local databases offline before activating this release.
Keep the service names, private ClusterIPs and Grafana datasource UIDs stable.

| Component | Target | Request | Data |
| --- | --- | --- | --- |
| Prometheus | Laptop, talos-cp-01 | 250m / 288 MiB | New 10 GiB retained volume |
| Alertmanager | Laptop, talos-cp-01 | 50m / 64 MiB | New 1 GiB retained volume |
| Grafana | Laptop, talos-cp-01 | 100m / 384 MiB | New 2 GiB retained volume |
| Loki | talos-worker-01 | 200m / 256 MiB | Existing local-primary claim |
| Alloy | talos-worker-01 | 100m / 128 MiB | Existing local-primary claim |

The laptop serves dashboards and evaluates rules through a worker shutdown.
Logs have a gap while the worker is asleep. Preserve the opt-in Alloy filter.
Grafana must tolerate an unavailable Loki datasource without waking the worker.
The current Alertmanager receiver is local. External notifications and an
independent check for loss of the laptop would be separate work.

## Capacity gate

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
