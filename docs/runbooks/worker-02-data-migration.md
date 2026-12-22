# Restoring worker 02 data

Tracks #468 and #471. Keep the original array in service during the initial
copy. Neither a live snapshot nor a successful transport checksum proves an
application-consistent recovery point.

## Inventory and read-only planning

Run on a trusted operator machine with a private directory outside the
checkout, the main cluster kubeconfig and verified Talos client. The output
contains internal identifiers. Keep it out of job logs and Git.

```sh
set -eu
umask 077
: "${PRIVATE:?Use a new private directory}"
mkdir -m 700 "$PRIVATE"
kubectl get pv,pvc -A -o json >"$PRIVATE/bindings.json"
talosctl -e 10.0.0.221 -n 10.0.0.222 ls /var/mnt/local-path-provisioner >"$PRIVATE/list"
awk 'NR>2 {print $2}' "$PRIVATE/list" >"$PRIVATE/paths"
python3 scripts/worker_volume_plan.py "$PRIVATE/bindings.json" "$PRIVATE/paths" "$PRIVATE/plan.json"
```

Run between CI storage checks. Reconcile unexpected paths and compare the
source UID, claim UID and path set with the original private inventory. The
baseline was 26 bound claims plus one released path. The script fails closed
on partially captured bindings, unsafe policy, missing directories and ambiguous
affinity. It makes no API calls. Output is a review file, never a kubectl input.

## Recovery gates

1. Require fresh verified PostgreSQL and application recovery points. Capture
   the source partition table, XFS identifiers, quota projects and limits,
   owner references, Git revisions, Pod UIDs and current image digests.
   Retain private configuration and signing keys independently.
2. Check both coordinator journals for completed operations. Hold both hosts
   with acknowledged maintenance interlocks. Keep general admission paused
   on 01. Stop automatic reconciliation and schedules, drain the gateways and
   wait for background work. Stop the apps before their databases. Hibernate
   the CNPG cluster, verify shutdown and stop its operator. Stop the registry
   before its database, then collectors and local provisioning. Verify every
   source volume is unmounted by applications. Refuse unregistered writers.
3. Shut down VM 102 gracefully. Preserve the offline source. Reconcile all
   changed and discarded blocks since the initial copy, including GPT backup
   sectors. Verify the independent recovery image against source hashes.
   Restore only to the verified new scsi1 on stopped VM 103. Recheck every
   mapped extent, holes, partition identifiers and filesystem. Follow the
   [volume procedure](../../live/proxmox/homelab-secondary/README.md).
4. Compare the target paths, metadata and quotas with the private inventory.
   Confirm the original node remains fenced. Repeat the binding comparison
   before changing claims, using the final directory listing captured at
   shutdown. Require Retain on every source PV and use UID preconditions.
   A live PVC cannot change volumeName. Keep its old PV and data, wait for
   Released, then create the explicitly prebound replacement PV and PVC.
   Check the new claim UID, node affinity and mount path individually. Never
   remove a protection finalizer, force deletion or reuse a Released path.
5. Reconcile Helm and GitOps manifests with the replacement names before
   re-enabling controllers. Restore databases first, validate integrity and
   account identities, then start Nexus, monitoring and apps. Keep ingress
   drained until service-level validation and a new backup pass. Verify
   worker 02 alone can provide DNS, image pulls, queue admission and recovery.

Before target writes, return to the source only after isolating the target,
restoring the original bindings and confirming service ownership. After the
first target write, freeze again and reconcile changed data in reverse before
any failback. Preserve both recovery points until a separate retirement decision.
