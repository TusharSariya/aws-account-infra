# Secondary PVE worker

This root manages only `talos-worker-02` on secondary PVE `10.0.0.223`.
Runtime `started` changes are ignored by OpenTofu: the laptop manual sleep/wake
procedure owns power state. New guests start stopped, while host autostart stays enabled.
Its fixed contract is VM 103, 38 vCPUs, 96 GiB RAM without ballooning,
a 1,200-GiB OS disk (`scsi0` / `/dev/sda`), a 1,200-GiB data disk (`scsi1`), MAC `02:42:00:00:01:03`,
guest-configured static `10.0.0.225`, QEMU Guest Agent, gVisor and autostart.
With DIMM 9 removed the host had 112 GiB installed. After reseating, verify
128 GiB and check EDAC again. The 96 GiB VM leaves at least 16 GiB of installed capacity for Proxmox and firmware. Check actual usable
memory and pressure before admission. See incident #416.

## Scratch expansion (#466, #470)

VM 103 owns the live local claims. On this private-state root, keep the
existing VM, EFI disk, boot order, network and both disk identities. Before
resizing, verify recovery from an independent OS image, current data backups,
RAID, protected cache policy, EDAC, and pool data and metadata health. Budget
the full writable virtual sizes plus blocks pinned by read-only copies, host
reserve and rollback headroom. Keep the 01 source fenced.

1. Confirm Talos EPHEMERAL is on the system disk with grow enabled. Record the
   two LV identities, partition and filesystem UUIDs, PVC bindings and quotas.
   Pause new admissions, check for active users and jobs, quiesce writers and
   shut down VM 103 gracefully. Preserve a stopped OS checkpoint.
2. Review the saved OpenTofu plan with `scripts/worker_disk_plan.py` from the
   repository root. Pipe `tofu show -json` into `python3 scripts/worker_disk_plan.py`.
   Require exactly one in-place update of vm-103-disk-1 at scsi0 from 320 to
   1,200 GiB. Reject any drift, replacement, new disk, or change to scsi1
   (vm-103-disk-2). Apply only that saved plan and verify an empty follow-up.
3. Boot the same VM. Confirm EPHEMERAL grew by 880 GiB and verify identities,
   data mount, quotas, all bindings, service health and node conditions.
   Verify kubelet allocatable and measured Kueue scratch after cleanup. Require
   at least 1,000,000,000,000 idle bytes on 02. Never add PVC space to scratch.
4. If verification fails, keep admission blocked. Never shrink XFS or reverse
   the size change with a Git revert. Stop the guest before recovering its OS
   from the checkpoint to a separate disk. Preserve the expanded disk, EFI
   and the current scsi1 contents. Reconcile the VM and state before restart.
   Never attach two copies of the same filesystem to a running guest.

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

Worker 02 owns the live XFS data disk. Worker 01 provides disposable compute.
The following restore procedure describes the original migration. Do not
replay it against a populated target.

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
