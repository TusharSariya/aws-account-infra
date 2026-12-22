# Homelab hardware context

Use these incident records when diagnosing a failed boot, RAID alert, ECC warning
or unexplained worker reset. Check current hardware before acting. On 2026-12-22
the operator reseated the drive in worker 01 bay 1 and reinstalled the memory
module in worker 02 DIMM 9. Both components had previously shown faults.

## Worker pool policy (operator decision, 2026-12-22)

Worker 02 is the preferred service and queue host. Worker 01 is eligible for
disposable overflow. The coordinator keys remain `secondary` for 02 and
`primary` for 01. Keep the original worker 01 data volume fenced for rollback.

**Do not pause, cordon, drain, remove, or zero worker 01's quota solely because
of the known degraded RAID 5 in #419.** Keep monitoring and reporting it.
Normal idle sleep is allowed. Investigate new failures separately, including
another member dropping, new I/O errors, filesystem or node pressure, and
controller resets. Keep normal safety gates and explicit maintenance pauses.
Pool eligibility does not certify RAID recovery or authorize disk work.

## Worker 01 (overflow, Proxmox VM 102)

- IBM x3550 M4, ServeRAID M5110, eight-disk RAID 5. Enclosure 252 slot 1 is
  the bottom-left tray under bay 0 when facing this eight-bay server. Confirm
  the enclosure, slot, serial and locator before physical service. Device IDs,
  port numbers and the missing RAID row are different identifiers.
- [Incident #419](https://github.com/TusharSariya/aws-account-infra/issues/419)
  and [controller evidence](https://github.com/TusharSariya/aws-account-infra/issues/419#issuecomment-7960337127)
  show recurring SAS link faults at this bay across three drive identities.
  Check the backplane, connector, cable, PHY 6 and drive interface even if SMART
  reports OK. The December dropout preceded the recorded host crash.
- [After the reseat](https://github.com/TusharSariya/aws-account-infra/issues/419#issuecomment-7962180164)
  the controller still marked slot 1 UBad. SAS errors continued climbing
  within one boot. Seven members were online with no rebuild in progress.
- Check physical membership, virtual drive state, rebuild progress, new resets
  and SAS error counter changes. A reappearing disk, a booted host or a cleared
  alert alone cannot verify recovery. To close #419 require all eight members online, a
  completed rebuild if needed and an optimal volume. Preserve backups and
  controller evidence. Never force a stale member online, initialize the array
  or clear foreign configuration to silence an alert.

## Worker 02 (service host, Proxmox VM 103)

- IBM x3650 M4. DIMM 9 on CPU 1, channel 3 previously crossed corrected ECC
  thresholds before CPU bus faults and power cycles. See
  [incident #416](https://github.com/TusharSariya/aws-account-infra/issues/416)
  and [guest resize #418](https://github.com/TusharSariya/aws-account-infra/pull/418).
  Removal on 2026-12-21 left 112 GiB installed. After [reinstallation](https://github.com/TusharSariya/aws-account-infra/issues/416#issuecomment-7962355083), SMBIOS
  showed DIMM 9 at 16 GiB and eight populated slots totaling 128 GiB. All
  four EDAC controllers initially reported zero corrected and uncorrected
  errors. VM 103 remains at 96 GiB to preserve host headroom. Keep guest
  sizing separate from module detection.
- Verify slot 9 in host SMBIOS, configured capacity, kernel EDAC counters and
  new IMM events since boot. Keep any failing worker isolated. A single clean
  boot does not rule out an intermittent module, socket or channel fault.

For either host, compare controller clocks against UTC, preserve event sequence
numbers and keep raw logs, credentials and hardware identifiers out of Git.
Verify node identity, admission and power holds separately from host power.
