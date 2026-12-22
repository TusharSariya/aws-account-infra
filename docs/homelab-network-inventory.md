# Homelab network inventory

Status: current intended allocation, reconciled 2026-09-22. This is the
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
| `10.0.0.1` | Rogers router | Router LAN address | Live | Default gateway for all entries below. |
| `10.0.0.19` | Secondary PVE IBM IMM2 | DHCP (`IMM2-98be942a8cd6`) | Live | Out-of-band management for the physical secondary server (formerly `.4`). Reserve in router to pin across DHCP renewals. |
| `10.0.0.90` | `Server1` smart plug | DHCP reservation (`a0:92:08:91:13:74`) | Live | Globe Suite / Tuya v3.3 AC mains plug for the **secondary** physical server (`eb152e9f5e60a96ed6b2vc`). |
| `10.0.0.7` | Primary PVE IBM IMM2 | DHCP (`IMM2-6cae8b52ff5e`) | Live | Out-of-band management for the physical primary server (formerly `.202`). Reserve in router to pin across DHCP renewals. |
| `10.0.0.181` | Ubuntu laptop | Existing reservation | Active | Main control-plane host; routes .221/.231 across Wi-Fi with proxy ARP. |
| `10.0.0.221` | `talos-cp-01` | Guest-configured static | Existing target identity | QEMU/systemd on Ubuntu .181; source PVE VM 100 is stopped and stale. |
| `10.0.0.222` | `talos-worker-01` | Guest-configured static | Existing target identity | VM 102 on primary PVE; primary-local persistent storage. |
| `10.0.0.223` | Secondary PVE | Static host management | Physical host target | Proxmox endpoint for the secondary server. |
| `10.0.0.224` | Primary PVE | Static host management | Existing host target | Proxmox endpoint for the primary server. |
| `10.0.0.225` | `talos-worker-02` | Guest-configured static, no router reservation | Active / Ready | VM 103 on secondary PVE; live acceptance passed 2026-09-19. |
| `10.0.0.226` | `ubuntu-gpu-01` | Existing static Wi-Fi configuration | SSH verified 2026-09-23, not enrolled | Manual desktop power and OS selection; reserved from migration test helpers. |
| `10.0.0.230` | Existing LAN occupant | Undocumented | Occupied | Do not allocate. Identify and record the owner before changing the static block. |
| `10.0.0.231` | Talos API | Layer-2 virtual IP | Existing target identity | Not available to MetalLB Services. |
| `10.0.0.232-10.0.0.253` | Former MetalLB range (`10.0.0.235` = `Server2` smart plug) | Retired service range / DHCP reservation | Live (`.235`) | MetalLB is retired; `10.0.0.235` (`a0:92:08:91:13:09`) is reserved for the **primary** physical server AC mains plug (`eb218c2ded42441f17gez8`). |

The Rogers DHCP pool ends at `.220`. The lower boundary and every consumer
DHCP reservation are router-owned facts and must be exported from the Rogers
router before treating them as a complete inventory.

## Secondary-server and Kubernetes status

Worker-02 now has 96 GiB allocated on a 112 GiB host after DIMM 9 removal
(#416). Check live readiness and admission before assigning work.

### Original join verification, 2026-09-19

Both hosts
booted after the operator's DIMM move; each has 128 GiB installed and zero
reported corrected/uncorrected EDAC errors. Both PVE endpoints and IMM SSH
interfaces were reached. All three Talos nodes were Ready through API VIP .231.
Worker-02 passed cross-node Pod-IP, Service-IP and DNS tests in both directions,
including a gVisor stateless Pod. Temporary test resources were removed.
All 17 PVC and 16 PV identities/bindings match the pre-join baseline; protected
consumers remain on worker-01. See OpenSpec implementation log LOG-0093/0068.

Secondary CacheVault CVPM02 reports failed/replacement required. The RAID5
array is optimal, operating in protective write-through mode with disk cache
disabled. Replacement remains maintenance work; do not force write-back.

The secondary 200-GiB Nexus OCI cache disk and instance, Docker Hub/ECR proxying,
registry mirrors, Roles Anywhere refresher and `cache-registry.homelab.tfdraw.dev`
are deferred. No address or endpoint is activated for that cache. Worker-02
remains stateless with one OS disk; worker-01 retains its 1,200-GiB primary-local
data disk and existing protected PVC workloads.

## Historical addresses

`10.0.0.63` and `10.0.0.92` are former PVE management addresses. `10.0.0.181`
is the active Ubuntu control-plane host. Do not reuse the former PVE addresses.

## Change control

Before assigning an address, check the router reservation list, current ARP
neighbours, and the table above. Update this document, the Talos/PVE desired
configuration, and the OpenSpec record together. Never infer a live
Kubernetes-node state from a rendered OpenTofu plan.
