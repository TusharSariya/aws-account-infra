# Home network

How the homelab is reached over Tailscale, and which addresses it uses on the home router.
Checked against the live network on 2026-12-24.

```mermaid
flowchart LR
  client["Client"] --> tailnet["Tailscale"]
  tailnet --> apps["App addresses<br/>*.tail2f646b.ts.net"]
  tailnet --> router["Subnet router<br/>homelab-cp-router"]
  router --> lan["Four addresses on the<br/>home network"]
```

## Tailscale

The tailnet is `tail2f646b.ts.net`, with MagicDNS on. App pages are private to the tailnet.
None are published to the internet through Funnel.

### Apps

Each app has its own Tailscale device and HTTPS address. They all run on the control plane.

| Address | Tag |
| --- | --- |
| `chat.tail2f646b.ts.net` | `tag:k8s` |
| `gemini.tail2f646b.ts.net` | `tag:gemini` |
| `argo.tail2f646b.ts.net` | `tag:k8s` |
| `argocd.tail2f646b.ts.net` | `tag:argocd` |

### Other devices

| Device | Tag | Purpose |
| --- | --- | --- |
| `homelab-cp-router` | `tag:k8s` | Subnet router into the home network |
| `homelab-operator` | `tag:k8s-operator` | Creates and manages the devices above |
| `pve` | None | Worker 01's Proxmox host |
| GitHub Actions | `tag:github-ci` | Joins only while a job runs |

Personal devices also join the tailnet and are not listed.

### Subnet routes

`homelab-cp-router` shares only these addresses, not the whole home network:

| Route | Reaches |
| --- | --- |
| `10.0.0.221/32` | Control plane |
| `10.0.0.222/32` | Worker 01 |
| `10.0.0.224/32` | Worker 01's Proxmox host |
| `10.0.0.231/32` | Kubernetes API |

Worker 02 (`.225`) and its Proxmox host (`.223`) are not shared, so those two addresses only
work from the home network.

### Where it is configured

- **Routes:** `config/environments/kubernetes/homelab/coordinator-values.yaml`. New routes also
  need approval in the Tailscale admin console.
- **Operator:** `config/environments/kubernetes/homelab/operator-values.yaml`.
- **Access policy:** the live policy is in the Tailscale admin console.
  [`policy.json`](../config/environments/proxmox/homelab/tailscale/README.md) is a proposal, not
  a copy of it.

## Home router

| Setting | Value |
| --- | --- |
| Router | Rogers, `10.0.0.1` |
| Network | `10.0.0.0/24` |
| DHCP range | Ends at `.220`. The start is not recorded |
| Fixed addresses | Above `.220`, set on each machine |

### Fixed addresses

| Address | Used by |
| --- | --- |
| `10.0.0.221` | Control plane |
| `10.0.0.222` | Worker 01 |
| `10.0.0.223` | Worker 02's Proxmox host |
| `10.0.0.224` | Worker 01's Proxmox host |
| `10.0.0.225` | Worker 02 |
| `10.0.0.231` | Kubernetes API, a virtual address on the control plane |

Do not use `10.0.0.230`. It was recorded as taken by an unknown device.

### Addresses given out by the router

| Address | Used by | Reserved in the router |
| --- | --- | --- |
| `10.0.0.7` | Worker 01's server controller | Needed |
| `10.0.0.19` | Worker 02's server controller | Needed |
| `10.0.0.90` | Worker 02's smart plug (`a0:92:08:91:13:74`) | Yes |
| `10.0.0.181` | Control plane laptop, on Wi-Fi | Yes |
| `10.0.0.235` | Worker 01's smart plug (`a0:92:08:91:13:09`) | Yes |

The reservations come from earlier records and were not checked in the router. Both controller
addresses changed after the December 2026 outage (#420), so they need reserving.

The control plane has no network connection of its own. The laptop answers for `.221` and
`.231` over Wi-Fi and passes the traffic on.

## Changing an address

1. Check that it is free in the router and in the tables above.
2. Update the machine's own configuration. Server controller and smart plug addresses are in
   `coordinator-values.yaml`.
3. If it is shared over Tailscale, update the route and approve it in the admin console.
4. Update this page.
