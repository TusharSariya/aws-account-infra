# ADR 00002: Tooling for the on-prem control plane

Status: Accepted for the tools and GitHub-hosted runners. The network path is proposed.
Researched 2026-12-27.

## Context

The control plane is one Talos virtual machine on a laptop. The stack has the same
shape as a [worker](00003-on-prem-workers.md), but the two lower layers differ:

| Layer | Workers | Control plane |
| --- | --- | --- |
| Talos | Talos API | Talos API |
| Virtual machine | Created through the Proxmox API | QEMU started by a systemd service |
| Host | Proxmox | Ubuntu |

Today everything below Talos is in `platform/main-control-plane/` and applied by hand:
`prepare-host.sh` configures Ubuntu, `launch.sh` holds the QEMU command, and
`network.py` routes the VM's traffic over the laptop's Wi-Fi.

Two things make this host special:

- It is the only control plane, and holds the cluster's etcd data.
- It stays on while the workers sleep, and the cluster on it provides a Tailscale
  route into the home network.

The Talos choices and the host tooling comparison here apply to every node. The
engine is OpenTofu with Terragrunt, from [ADR 00001](00001-cloud.md).

## Decision

| Layer | Tool |
| --- | --- |
| Installing Ubuntu | By hand, from a short checklist |
| Configuring Ubuntu: packages, systemd, network, permissions | Ansible |
| The virtual machine: QEMU command and systemd service | Ansible, keeping the current design |
| Talos configuration and bootstrap | OpenTofu and Terragrunt with `siderolabs/talos` |
| Talos upgrades on the control plane | `talosctl`, from the Mac on the local network |
| Kubernetes upgrades, for the whole cluster | `talosctl upgrade-k8s`, from the Mac on the local network |
| Emergency recovery of Talos | `talosctl`, by hand, then written back to code |
| Guards, graceful stop and checks | The existing Python helpers, installed by Ansible |

Automated installers exist for both Ubuntu and Proxmox. For three machines installed
every few years, they cost more to maintain than they save, and an unattended USB can
wipe the wrong machine.

Settings that differ per machine, such as the Wi-Fi interface name, are Ansible
variables. `prepare-host.sh` hard-codes that name today, so it would fail on another
laptop.

Ansible replaces `prepare-host.sh`. It installs and configures; it does not create,
replace or overwrite the VM's disks, and does not restart the VM on its own. A change
that needs a restart is a separate, explicit step.

### Why upgrades use `talosctl` here and OpenTofu on workers

| | Control plane | Workers |
| --- | --- | --- |
| Runner's route during the upgrade | Drops: the Tailscale router is a pod on this node | Stays up: the router is on another node |
| If the node does not come back | The whole cluster is down | The control plane and other worker keep running |
| Tool | `talosctl` from the local network | OpenTofu from hosted runners |

From the Mac, `talosctl` talks to the node directly, so whoever runs the upgrade can
watch it and recover it. A hosted runner would lose the node partway through, and
OpenTofu might not record the result.

Kubernetes upgrades sit here because `talosctl upgrade-k8s` upgrades the control plane
first and then the kubelet on every node.

The versions still live in code. The pull request that bumps a version is merged with
the upgrade, and a plan afterwards must show no changes. Otherwise a later apply could
try to put the old version back.

Revisit this when Tailscale runs on the laptop's Ubuntu and the provider's upgrades
have worked on the workers. The network reason is then gone.

### Where applies run

Apart from the upgrades above, on-prem applies run on GitHub-hosted runners. They
do not depend on the homelab, so they can change any part of it. The operator Mac on
the local network is the fallback, and the way in during a rebuild.

A hosted runner is outside the cluster, but **its way in is not**. The Tailscale route
into the home network is a router pod on the control plane (#310). It is always on, so
it works while the workers sleep. It covers the two Talos nodes, the API address and
worker 01's Proxmox host. Checked on 2026-12-27, two gaps remain:

- The route runs in the cluster. Restarting the control-plane VM, or breaking Talos,
  Cilium or the Tailscale operator, cuts the runner off from what it needs to fix.
- The laptop's Ubuntu and worker 02's Proxmox host are not on the tailnet, and the
  route does not cover them, so a runner cannot reach them directly.

Proposed, and required by [ADR 00004](00004-cluster.md) for Cilium changes:

- Tailscale runs on the laptop's Ubuntu itself, and that host provides the route to
  the Talos nodes. Each Proxmox host also joins the tailnet directly.
- Changes to a host's own network or Tailscale setup are made by hand from the Mac on
  the local network, by running the same Ansible code. A hosted runner would be
  changing the connection it came in on. This applies to the Proxmox hosts too.

The owner approves changes to this machine, because there is no second control plane.

### State

| Tool | State |
| --- | --- |
| OpenTofu | S3 in AWS, reached with GitHub OIDC |
| Ansible | None. It reads each machine and changes only what differs |

On-prem state in AWS is not a circular dependency, because AWS does not need the
homelab. The one loop is the state bucket itself, which cannot hold the state that
creates it. That belongs to the bootstrap in ADR 00001.

Since Ansible keeps no state, deleting a task does not undo what it did. Removal has
to be written as a task.

## Candidates

### Virtual machine

| Option | Notes | Verdict |
| --- | --- | --- |
| Ansible with the current QEMU and systemd setup | Keeps a design already tested through reboot and Wi-Fi loss. No plan like OpenTofu's | **Use** |
| OpenTofu with the libvirt provider | Gives a plan and state; provider is maintained (0.9.9, 2026-08-30). Means moving the VM to libvirt, for one VM | Exclude |
| Proxmox on the laptop | All nodes alike, managed as in ADR 00003. Means reinstalling the host under the only control plane, and redoing Wi-Fi routing and power control | Exclude |
| Talos directly on the laptop | Removes two layers. Talos has no official Wi-Fi support that we could confirm, and the other jobs the laptop does would need a new home | Exclude |
| Keep the scripts, run by hand | No work, but this is the recovery gap | Exclude |

### Talos

| Tool | Notes | Verdict |
| --- | --- | --- |
| `siderolabs/talos` provider | Fits the engine. 0.12 (2026-09) added declarative Talos and Kubernetes upgrades. We pin 0.11.0 | **Use** |
| `talosctl` alone | Official, but imperative and without a plan | Control-plane and Kubernetes upgrades, and emergencies |
| talhelper | Archived 2026-08 | Exclude |
| Sidero Omni | A management service with its own UI. Source is under the Business Source License; a free hobby tier covers 10 nodes | Not now |
| Cluster API with the Talos providers | Needs a management cluster | Exclude |

Omni and Cluster API both add a controller that must be running, and kept outside
the cluster it manages, before anything can be rebuilt. With one cluster and three
nodes that cost is not repaid. The Cluster API lab (#203) is for learning and is not
part of this.

### Host operating systems

| Tool | Notes | Verdict |
| --- | --- | --- |
| Ansible | Built for configuring existing machines; runs from any computer with SSH, no agent | **Use** |
| Chef, Puppet | Agents that keep correcting each machine; need a server, built for large fleets | Exclude |
| Salt | Similar to Ansible, with optional agents; less common, no gain for us | Exclude |
| Python | Good for ordering and checks; preview and safe rerun would be ours to write | Checks and actions only |
| Shell scripts | Hard to rerun safely | Exclude |
| By hand with a runbook | Slow and drifts | Exclude |

Talos has no SSH or shell, so none of these can configure it. It is managed only
through its API.

## Consequences

- Existing setup scripts have to be turned into Ansible, checked against the live
  laptop with `--check` before anything is applied.
- The laptop can be rebuilt from code, but its etcd data cannot. A restore needs an
  etcd backup and the Talos secrets, both kept outside the laptop.
- Ansible's preview is weaker than a saved plan, so requirement 3 is only partly met.
- One control plane remains a single point of failure. This decision does not change
  that.

- `live/talos/homelab` holds the control plane, a worker, Cilium and storage in one
  root. It has to be split so each part can follow its own rules. Until then, the
  rules here apply to the whole root.
- Routine on-prem jobs move from the Mac to hosted runners. `CLAUDE.md`, the runner
  runbook and `scripts/tests/test_ci_executor_routing.py` say the opposite today.
- Hosted jobs hold credentials for the home network. They run only for branches of
  this repository, with keys limited to what each job needs.

- Control-plane upgrades need the owner, the Mac at home and a fresh etcd backup.
- An apply that would reboot the control plane has the same route problem, so it also
  runs from the Mac.

## Not verified



- Whether a restore from the etcd backup onto a new laptop works.
- Whether `prepare-host.sh` still matches the live laptop.

## Sources

- [Talos Wi-Fi request](https://github.com/siderolabs/talos/issues/11185)
- [Talos Wi-Fi discussion](https://github.com/siderolabs/talos/discussions/8259)
- [libvirt provider releases](https://github.com/dmacvicar/terraform-provider-libvirt/releases)
- [Talos provider releases](https://github.com/siderolabs/terraform-provider-talos/releases)
- [talhelper releases](https://github.com/budimanjojo/talhelper/releases)
- [Sidero pricing](https://www.siderolabs.com/pricing)
