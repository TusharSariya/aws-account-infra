# Secondary PVE worker

This root manages only `talos-worker-02` on secondary PVE `10.0.0.223`.
Runtime `started` changes are ignored by OpenTofu: the laptop manual sleep/wake
procedure owns power state. New guests start stopped, while host autostart stays enabled.
Its fixed contract is VM 103, 38 vCPUs, 96 GiB RAM without ballooning,
a 320-GiB OS disk (`scsi0` / `/dev/sda`), a 1,200-GiB data disk (`scsi1`), MAC `02:42:00:00:01:03`,
guest-configured static `10.0.0.225`, QEMU Guest Agent, gVisor and autostart.
With DIMM 9 removed the host had 112 GiB installed. After reseating, verify
128 GiB and check EDAC again. The 96 GiB VM leaves at least 16 GiB of installed capacity for Proxmox and firmware. Check actual usable
memory and pressure before admission. See incident #416.

For an existing VM, preserve the private state and current VM configuration.
Pause admissions, cordon and gracefully stop only the guest. Review a saved
plan for #470. Require a single in-place addition of an empty raw disk on
`local-lvm` at `scsi1`. Reject replacement, existing disk changes, unknown
media, a power transition or any other change. Check pool and metadata
headroom for the full allocation. Verify the follow-up plan is empty,
then check host memory, guest identity, networking and recalculated quotas
before restoring workloads. Match the new LV and guest disk by controller
slot, size and absence of partitions. Keep it unformatted and unlabelled
until the restore in #471. To roll back staging, leave the unused disk
attached and keep serving from worker 01. Reverting the disk list could
delete data. Do not use this root's state for primary PVE.

Status on 2026-09-19: VM 103 is provisioned and Kubernetes capacity is active.
Ready, Talos health, resources/extensions, gVisor stateless placement,
bidirectional Cilium Pod/Service/DNS and protected-PVC checks passed.
Temporary test resources were removed. Mocked plans and strict validation pass.
Secondary CacheVault CVPM02 requires replacement: retain protective write-through
and disabled disk cache; do not force write-back. See LOG-0091 through LOG-0094.

The observed PVE node name is `pve`. The live apply used an SSH tunnel and pinned
Linux OpenTofu 1.11.5 with the SSH-verified PVE CA, because macOS provider TLS
did not honor the file-supplied CA. Certificate validation was not disabled.
Local state is ignored by Git and backed up in the private join directory;
restore it before planning against this existing VM. Do not initialize empty
state and attempt to recreate VM 103. Off-site state recovery remains separate
acceptance work.

```sh
tofu -chdir=live/proxmox/homelab-secondary validate
tofu -chdir=live/proxmox/homelab-secondary test \
  -var-file=../../../config/environments/proxmox/homelab/secondary/vms.tfvars
```

Mock tests do not contact PVE. For deployment, supply the observed `node_name`,
trusted `PROXMOX_VE_ENDPOINT` and credentials privately. Keep
`host_readiness_confirmed=false` until the
[join runbook](../../../docs/plans/talos-two-worker-operations.md) checks pass.
Review a secondary-only create plan, preserve recoverable state, check .225
vacancy immediately before creation, and verify maintenance-mode disk identity
before applying worker-02's existing-cluster configuration. Never run etcd
bootstrap again or apply primary bootstrap configurations during this join.

Worker-02 has `homelab.tfdraw.dev/worker-role=secondary` and
`homelab.tfdraw.dev/stateless-compute=true`. It has no local-storage label,
local PV or secondary StorageClass. The 200-GiB secondary Nexus OCI cache
disk and instance, Docker Hub/ECR proxying, registry mirrors, Roles Anywhere
refresher and `cache-registry.homelab.tfdraw.dev` are explicitly deferred.
Preserve worker-01's 1,200-GiB primary-local data disk and the existing Pi-hole,
CNPG/PostgreSQL, Nexus and Nexus PostgreSQL PVC workloads.

Record active capacity only after Ready, unique identity/IP, expected resources
and extensions, Talos health, Cilium pod/Service connectivity, stateless
placement, API VIP continuity and protected-PVC checks pass.

## Restore the data volume (#471)

The worker 02 Talos patch now includes the same partition and XFS project
quota contract as the source. CI verifies the patch. The existing Talos root
still manages only the control plane and worker 01. Applying this document to
an empty disk could provision a new filesystem. Keep it out of the running
guest until the offline image has been restored and checked.

1. Verify the VM identity, old and new disks, source mapping and private
   recovery copy. Freeze all writers, complete the delta copy and verify it.
   Confirm the target has exactly the expected partition and XFS UUID.
2. After boot, compare the running machine configuration against a patch
   containing only the UserVolumeConfig. Confirm the disk symlink, size,
   non-system status and existing partition label before applying to VM 103.
   Never re-bootstrap or install Talos during this operation.
3. Verify the restored partition UUID, XFS UUID, mounted directory, project
   quotas and all retained paths before enabling placement. Stop on any drift.
   The fallback before the first target write is the fenced original volume.
   After a write, reconcile the new data before any failback.
