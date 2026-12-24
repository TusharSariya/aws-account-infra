# Homelab network inventory

Status: current intended allocation, checked against the live network 2026-12-24. This is the
operator-facing source of truth for the homelab `10.0.0.0/24` LAN. It records
only named infrastructure addresses, not every DHCP client on the home LAN.

After the December 2026 outage, DHCP reassigned both server controllers
(#420). Verify router DNS and the pinned SSH host keys before changing
`coordinator.immAddresses`. Those values also restrict the coordinator's network
access to the two controllers. Reserve both addresses in the router to prevent
another reassignment.

## Address allocation

| Address or range | Owner | Assignment | State | Notes |
| --- | --- | --- | --- | --- |
| `10.0.0.19` | Secondary PVE IBM IMM2 | DHCP (`IMM2-98be942a8cd6`) | Live | Out-of-band management for the physical secondary server (formerly `.4`). Reserve in router to pin across DHCP renewals. |
| `10.0.0.90` | `Server1` smart plug | DHCP reservation (`a0:92:08:91:13:74`) | Live | Globe Suite / Tuya v3.3 AC mains plug for the **secondary** physical server (`eb152e9f5e60a96ed6b2vc`). |
| `10.0.0.7` | Primary PVE IBM IMM2 | DHCP (`IMM2-6cae8b52ff5e`) | Live | Out-of-band management for the physical primary server (formerly `.202`). Reserve in router to pin across DHCP renewals. |
| `10.0.0.181` | Ubuntu laptop | Existing reservation | Active | Main control-plane host; routes .221/.231 across Wi-Fi with proxy ARP. |
| `10.0.0.221` | `talos-cp-01` | Guest-configured static | Existing target identity | QEMU/systemd on Ubuntu .181; source PVE VM 100 is stopped and stale. |
| `10.0.0.222` | `talos-worker-01` | Guest-configured static | Existing target identity | VM 102 on primary PVE; only old, unused volumes remain here. |
| `10.0.0.223` | Secondary PVE | Static host management | Physical host target | Proxmox endpoint for the secondary server. |
| `10.0.0.224` | Primary PVE | Static host management | Existing host target | Proxmox endpoint for the primary server. |
| `10.0.0.225` | `talos-worker-02` | Guest-configured static, no router reservation | Active / Ready | VM 103 on secondary PVE; live acceptance passed 2026-09-19. |
| `10.0.0.230` | Unknown | Undocumented | No reply 2026-12-24 | Do not allocate until the owner is identified. It may only be switched off. |
| `10.0.0.231` | Talos API | Layer-2 virtual IP | Existing target identity | Not available to MetalLB Services. |
| `10.0.0.232-10.0.0.253` | Former MetalLB range (`10.0.0.235` = `Server2` smart plug) | Retired service range / DHCP reservation | Live (`.235`) | MetalLB is retired; `10.0.0.235` (`a0:92:08:91:13:09`) is reserved for the **primary** physical server AC mains plug (`eb218c2ded42441f17gez8`). |

The Rogers DHCP pool ends at `.220`. The lower boundary and every consumer
DHCP reservation are router-owned facts and must be exported from the Rogers
router before treating them as a complete inventory.

## Historical addresses

`10.0.0.63` and `10.0.0.92` are former PVE management addresses. Do not reuse them. An
unidentified device was answering on `10.0.0.92` on 2026-12-24.

## Change control

Before assigning an address, check the router reservation list, current ARP
neighbours, and the table above. Update this document, the Talos/PVE desired
configuration, and the OpenSpec record together. Never infer a live
Kubernetes-node state from a rendered OpenTofu plan.
