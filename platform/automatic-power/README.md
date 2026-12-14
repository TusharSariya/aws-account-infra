# Retained-worker automatic power management

The live installation uses **automatic** mode with a **300-second idle threshold**.
Both retained hosts have passed a real timed graceful shutdown; the final cold-wake
and persistence results are recorded in `evidence-20260922.md`. New installations
start in read-only `observe` mode and require private commissioning receipts before
shutdown is permitted. Kueue holds work until its host and dependencies are ready.

## Ownership

Ubuntu runs the single power coordinator. It retains worker 01 (VM 102) and worker
02 (VM 103), and uses direct management addresses, a restricted Proxmox SSH key,
and the existing IMM status/wake adapter. No VM creation, deletion, forced power
off, cluster bootstrap, or storage replacement is part of the controller.

`powerctl --config PRIVATE.json status|wake|shutdown|pause|resume HOST` operates
through a private local journal. `hold HOST --token ID --reason TEXT` prevents
retirement until `release HOST --token ID`; holds intentionally survive crashes.
A normal shutdown leaves automation armed. Pause persists until explicit resume.

The controller journals an effect before executing it. Interrupted restore/quiesce operations reconcile from their durable snapshots.
Transient conflicts retry from fresh observations within the recovery deadline.
Uncertain shutdowns wait for observed completion without repeating the write;
unresolved outcomes and identity/storage violations block for explicit inspection. Idle time is monotonic, requires complete
observations, and resets after process restart, a timeout change, or an observation
gap. The configured idle period is currently **300 seconds (5 minutes)**. New demand cancels before Talos shutdown;
after that point shutdown completes before another wake. Platform snapshots retain
UIDs, storage bindings, original replicas, schedule settings, and node state.

Kueue's custom admission check waits for the assigned worker and its dependencies.
Secondary CI still depends on primary Nexus. Housekeeping schedules never wake a
server or reset application idle time; an unfinished housekeeping job must finish
before shutdown. Unregistered
workloads prevent shutdown. Monitoring and Argo CD remain primary-host services.

## Idle timeout

The versioned source is `config/environments/kubernetes/homelab/lifecycle-values.yaml`,
`config.idleTimeoutSeconds`. The management Helm root uses it for AI idling, and
`render-config.py` copies it to the laptop coordinator's `idle_seconds`. The laptop
accepts integer values from 60 to 86400 seconds. Update both deployments together.
The daemon reloads `idle_seconds` and rollout modes between reconciliation cycles;
a change starts a fresh idle window and leaves an in-progress recovery intact.
Credential, inventory, and budget changes require a service restart.

Five minutes is the idle threshold, not a forced power-off deadline. Active work,
backups, maintenance holds, missing telemetry, or unknown workloads block shutdown.
Graceful application, worker VM, and physical host shutdown follows the idle period.

## Implementation and acceptance checklist

- [x] Private crash-durable journal and pure lifecycle state machine.
- [x] Kueue dependency selection and guarded admission-status patches.
- [x] Bounded retained-host management endpoint and platform restoration code.
- [x] Tests for idle gaps, unknown power, maintenance pause, demand races, and job policies.
- [x] Laptop launcher installed: 2 vCPU / 5 GiB, dedicated 4 GiB DNS disk.
- [x] Private pre-change etcd snapshot and protected-storage inventory captured.
- [x] Control-plane restart, API recovery, dedicated 2 GiB Talos volume mounted.
- [x] Initial controller integration tests and read-only deployment.
- [x] AdmissionCheck Active status, gateway demand/activity protocol, health budgets.
- [x] Pi-hole consistent copy, retained claim cutover and DNS acceptance.
- [x] Always-on controller/proxy placement deployed and measured.
- [x] Explicit OpenTofu state migration and all three provider plans verified.
- [x] Application gateway wake/authentication, bounded streaming unit tests and live forward helper.
- [x] CI maintenance holds and potential-versus-ready capacity checks.
- [x] Wake-only acceptance from both servers off and Kueue overflow.
- [x] Secondary, then primary automatic shutdown acceptance (real configured 5-minute window).
- [x] Both-hosts-off DNS/API/Pi-hole checks and coordinator restart.
- [x] Cold-wake CI completion, post-cycle storage/monitoring/Argo recovery and restored schedules.

The physical laptop reboot/Wi-Fi cycle was proved during the earlier migration,
not repeated during this rollout. See the explicit scope note in the evidence.

The private `acceptance.json` requires `always_on`, `dns`, `capacity`, `storage`,
`wake`, and `independence` true, and an explicit `shutdown_hosts` list. Receipts are
written only after live evidence, never as a workaround for failed checks.

## Laptop preparation

`platform/main-control-plane/autopower-prepare-wizard.sh` installs the reviewed
launcher and adds the dedicated DNS disk. It needs interactive Ubuntu sudo and
does not restart a service. The previous launcher is retained root-only at
`/var/lib/main-control-plane/launch-before-autopower.sh`. DNS storage is selected by
the serial-derived stable disk symlink, never `/dev/sdb` enumeration or system disk.

Private recovery evidence from the initial preparation is on the laptop under
`~/.local/share/main-control-plane/autopower-recovery-20260922T174655Z/`.

## Validation

```sh
uv run --with pytest --project controllers/homelab-capacity python -m pytest controllers/homelab-capacity/tests
helm lint charts/homelab-queue
helm template test charts/homelab-queue --set power.enabled=true
```

Rollback disables the coordinator, retains all journals and disks, and uses the
manual recovery runbook. Pi-hole rollback must copy its latest consistent data.

## In-cluster `talos-cp-01` coordinator & local TinyTuya mains control

To eliminate expiring 24-hour SmartThings PATs and continuous IMM2 standby power draw,
the coordinator can run directly on `talos-cp-01` (`homelab-platform/retained-host-coordinator`
in `charts/homelab-always-on`) using **local-LAN TinyTuya** (`provider: tinytuya`, TCP `:6668`)
against static-DHCP Globe Suite / Smart Life plugs:

1. **Offline plug re-pairing & key extraction** (unplug server AC cords first so pairing
   toggles never cycle PSUs):
   - Reset both Globe Suite plugs, pair them to the **Smart Life** mobile app on 2.4 GHz Wi-Fi,
     and assign static DHCP reservations on `10.0.0.0/24`.
   - Extract permanent local AES keys via QR login (no Tuya IoT developer trial required):
     ```sh
     uv run --with tuya-device-sharing-sdk --with qrcode --with tinytuya==1.17.4 \
       python3 platform/automatic-power/extract-tuya-plugs.py \
       --user-code YOUR_SMART_LIFE_USER_CODE \
       --output ~/.config/homelab-capacity/plugs.json \
       --ip PRIMARY_DEV_ID=10.0.0.X --ip SECONDARY_DEV_ID=10.0.0.Y
     ```
   - Leave both plugs **`on`**, reconnect server AC cords, and confirm IMM2 standby
     (`10.0.0.98`, `10.0.0.67`).
2. **Proxmox forced-command SSH allowlist**:
   - While both servers are awake under maintenance hold, update the `main-proxmox` entry in
     `/root/.ssh/authorized_keys` on `10.0.0.224` and `10.0.0.223` from `from="10.0.0.181"`
     to `from="10.0.0.181,10.0.0.221"`.
3. **Talos volume & external Secret**:
   - Patch `talos-cp-01` (`10.0.0.221`) with `platform/automatic-power/coordinator-volume.yaml`
     (`u-power-coordinator` -> `/var/mnt/power-coordinator`).
   - Create external Secret `retained-host-coordinator-secrets` in `homelab-platform`
     containing `pve_key`, `known_hosts`, `talosconfig`, `imm-primary.json`,
     `imm-secondary.json`, and `plugs.json` (never committed or printed).
4. **Single-owner cutover**:
   - Stop and disable the host service first (`systemctl --user disable --now homelab-coordinator.service`
     on `10.0.0.181`) so two coordinators never run simultaneously.
   - Copy `~/.local/share/homelab-capacity/main/` (`journal/`) and `locks/` into
     `/var/mnt/power-coordinator/` on `talos-cp-01`.
   - Pin the published `ghcr.io/tusharsariyaorg/homelab-coordinator@sha256:...` digest and
     enable `coordinator.enabled: true` in `config/environments/kubernetes/homelab/coordinator-values.yaml`.
   - Use `./scripts/powerctl-cluster.sh <action> <primary|secondary>` for operator status,
     holds, commissioning (`commission-mains`), and port-forwarding (`forward`).
