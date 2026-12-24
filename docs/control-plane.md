# Control plane design

How the always-on part of the homelab is built. Checked against the running system on
2026-12-24. For the whole system, see [High-level architecture](high-level-arch.md).

## What it is for

The control plane is the only part that never sleeps. It has to:

- Run the Kubernetes API and remember everything that should be running.
- Accept app requests while the workers sleep, then wake the right one.
- Give private access over Tailscale.
- Keep monitoring and deployments working when both workers are off.

Heavy work belongs on the workers.

## The layers

```mermaid
flowchart TB
  subgraph laptop["Laptop, running Ubuntu"]
    wifi["Wi-Fi and routing"]
    subgraph vm["VM talos-cp-01, running Talos"]
      core["Kubernetes API and etcd"]
      pods["Platform pods"]
    end
  end
  wifi --- vm
```

| Layer | Job | Managed by |
| --- | --- | --- |
| **Laptop** | Power, Wi-Fi, disk, starting the VM | Hand-run scripts in `platform/main-control-plane/` |
| **Talos VM** | Runs Kubernetes and nothing else | GitHub Actions, from `config/environments/proxmox/homelab/talos/` |
| **Pods** | The platform services | Argo CD, OpenTofu and Helm |

## The laptop

| Part | Value |
| --- | --- |
| Model | Dell Studio 1458, from about 2010 |
| CPU | Intel Core i3 M 350, 2 cores and 4 threads |
| Memory | 8 GB |
| Disk | One 112 GB SSD |
| Network | Wi-Fi only, `10.0.0.181` |
| System | Ubuntu 26.04, no desktop running |

Closing the lid does nothing and sleep is turned off. The battery carries it through a short
power cut.

## The VM

QEMU runs the VM directly as a systemd service. There is no Proxmox on the laptop.

| Part | Value |
| --- | --- |
| CPU and memory | 3 vCPUs, 5.5 GiB |
| System disk | 100 GiB: Talos, etcd and container images |
| Services disk | 4 GiB: the power coordinator's state and small service data |
| Monitoring disk | 18 GiB: metrics, dashboards and alerts |

**Startup:** Ubuntu boots, `main-control-plane-network.service` sets up the network, then
`main-control-plane.service` starts the VM. Talos then starts etcd, Kubernetes and the pods.
Nobody needs to log in.

## Network

The VM has two addresses: `10.0.0.221` for the machine and `10.0.0.231` for the Kubernetes API.

The laptop is on Wi-Fi, so the VM is not plugged straight into the home network. Ubuntu
answers for both addresses and routes the traffic to the VM. See
[Home network](homelab-network-inventory.md) for the other addresses and Tailscale.

## What runs on it

| Group | What it does | Memory reserved |
| --- | --- | --- |
| **Kubernetes** | API, scheduler, controllers, cluster DNS | 1,484 MiB |
| **Monitoring** | Prometheus, Grafana, Alertmanager | 672 MiB |
| **Deployments and workflows** | Argo CD, Argo Workflows | 608 MiB |
| **Cilium** | Pod networking | 448 MiB |
| **Queueing** | Kueue decides which jobs run and where | 256 MiB |
| **CI** | Starts GitHub Actions runners on the workers | 224 MiB |
| **Tailscale** | The operator, app addresses and subnet router | 224 MiB |
| **Database backup** | Copies an app database to S3 | 192 MiB |
| **Power coordinator** | Wakes and sleeps the workers | 64 MiB |
| **App gateways** | Receive requests while a worker sleeps | 64 MiB |

That is 4,236 MiB, or **94% of the memory pods can use**. etcd runs directly under Talos and is
not in the table. Ordinary workloads are blocked from this node, so anything placed here has to
be allowed on purpose.

## If it fails

| Failure | Effect |
| --- | --- |
| A pod crashes | Kubernetes restarts it |
| The VM process crashes | It stays down until someone restarts it. The service does not restart itself |
| The laptop reboots | Everything comes back by itself, with a short outage |
| The laptop or its SSD dies | The control plane must be rebuilt from backup |

While it is down, apps cannot be opened over Tailscale, workers are not woken or put to sleep,
nothing can be deployed, and cluster DNS stops. Work already running on a worker is not stopped
straight away, but anything that needs DNS will fail.

**Backup:** etcd is copied to S3 every day. The services and monitoring disks are not in that
copy. A full recovery has [never been rehearsed](plans/homelab-recovery.md).

## Why it is built this way

| Choice | Reason | Cost |
| --- | --- | --- |
| A laptop | Uses little power, so both servers can sleep | Old, slow and only 8 GB of memory |
| Ubuntu underneath | Handles Wi-Fi and runs the VM | One more system to update |
| Talos in a VM | The control plane moved here from a server with its identity and data intact | Memory is split between two systems |
| One control plane node | There is only one always-on machine | No failover |

## Limits

- **Memory is nearly full.** In September 2026 it ran out and took the API down. Do not add a
  service here without removing or shrinking something.
- **The virtual disks add up to 122 GiB on a 112 GB SSD.** They only take the space they use, about
  16 GB today, but they could outgrow the SSD. It is 65% full.
- **The SSD is shared.** etcd is slowed down by anything else writing heavily.
- **Wi-Fi is the only network link.**
- **Nobody is told when it goes down.** Alerts only show on a private page, and monitoring runs
  on this same laptop.

## Read more

- [Control plane runbook](runbooks/main-control-plane.md): resizing, recovery and rollback
- [Sleep, wake and power](runbooks/automatic-server-power.md)
- [Monitoring placement](runbooks/monitoring-placement.md)
- [Recovery plan](plans/homelab-recovery.md)
