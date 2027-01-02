# ADR 00002: Tooling for the on-prem control plane

Status: Accepted for the tools and GitHub-hosted runners. The network path is proposed.

## Context

- The only control plane is a Talos virtual machine on a laptop, run by QEMU on Ubuntu.
  [Workers](00003-on-prem-workers.md) run on Proxmox instead.
- It holds the cluster's etcd data and stays on while the workers sleep. Its cluster can
  provide a Tailscale route into the home network.
- Talos has no SSH or shell. It is managed only through its API.
- The engine is OpenTofu with Terragrunt ([ADR 00001](00001-cloud.md)).

The Talos choices and the host tooling comparison here apply to every node.

## Decision

| Layer | Tool |
| --- | --- |
| Installing Ubuntu | By hand, from a short checklist |
| Ubuntu packages, systemd, network, permissions | Ansible |
| Virtual machine: QEMU command and systemd service | Ansible, keeping this design |
| Talos configuration and bootstrap | OpenTofu and Terragrunt with `siderolabs/talos` |
| Talos upgrades on the control plane | `talosctl`, from the Mac on the local network |
| Kubernetes upgrades, whole cluster | `talosctl upgrade-k8s`, from the Mac on the local network |
| Emergency recovery of Talos | `talosctl`, by hand, then written back to code |
| Guards, graceful stop and checks | Python helpers, installed by Ansible |

**Why these.** Ansible is built for configuring machines that already exist, and runs from any
computer with SSH and no agent. The QEMU design is kept because it has been tested through a
reboot and loss of Wi-Fi. The Talos provider fits the engine and gives a plan.

**Ansible limits.** Ansible installs and configures. It never creates, replaces or
overwrites the VM's disks, and never restarts the VM on its own. A change that needs a
restart is a separate, explicit step. Per-machine settings, such as the Wi-Fi interface
name, are variables.

**Upgrades.** Workers are upgraded with OpenTofu from hosted runners, but not the control
plane:

| | Control plane | Workers |
| --- | --- | --- |
| Runner's route during the upgrade | Drops if the Tailscale router is a pod on this node | Stays up: the router is on another node |
| If the node does not come back | The whole cluster is down | The control plane and other worker keep running |

From the Mac, `talosctl` talks to the node directly, so the upgrade can be watched and
recovered. A hosted runner would lose the node partway, and OpenTofu might not record the
result. `talosctl upgrade-k8s` upgrades the control plane first and then every node's
kubelet, so Kubernetes upgrades happen here too.

Versions still live in code. The pull request that bumps a version is merged with the
upgrade, and a later plan must show no changes, so that no apply restores the old version.

This is revisited when Tailscale runs on the laptop's Ubuntu and the provider's upgrades
have worked on the workers, which removes the network reason.

**Where applies run.** All other on-prem applies run on GitHub-hosted runners, which do
not depend on the homelab. The operator Mac on the local network is the fallback, and the
way in during a rebuild. An apply that would reboot the control plane runs from the Mac.

**Approval.** The owner approves changes to this machine, because there is no second
control plane.

**Network path (proposed,** and required by [ADR 00004](00004-cluster.md) for Cilium
changes):

- Tailscale runs on the laptop's Ubuntu, and that host provides the route to the Talos
  nodes. Each Proxmox host also joins the tailnet directly.
- Changes to a host's own network or Tailscale setup, on the laptop or a Proxmox host, are
  made by hand from the Mac on the local network, with the same Ansible code. A hosted runner
  would be changing the connection it came in on.

**State.** OpenTofu keeps state in AWS S3, reached with GitHub OIDC. This is not circular,
because AWS does not need the homelab. The state bucket cannot hold the state that creates
it, so it belongs to the bootstrap in ADR 00001. Ansible keeps no state: it changes only
what differs, and a removal has to be written as a task.

## Alternatives

| Option | For | Why not |
| --- | --- | --- |
| Automated Ubuntu or Proxmox installers | | Cost more than they save for three machines; an unattended USB can wipe the wrong one |
| OpenTofu with the libvirt provider | A plan and state for the VM | Means moving the VM to libvirt, for one VM |
| Proxmox on the laptop | All nodes alike | Reinstalls the host under the only control plane, and redoes Wi-Fi routing and power control |
| Talos directly on the laptop | Removes two layers | No official Wi-Fi support that we could confirm; the laptop's other jobs need a new home |
| Scripts run by hand | No work | Leaves the recovery gap |
| `talosctl` for everything | Official | Imperative, with no plan; kept for upgrades and emergencies |
| talhelper | | Archived |
| Sidero Omni (not now) | Management service with its own interface | A controller to run outside the cluster before any rebuild, not repaid for one cluster of three nodes; Business Source License (free tier: 10 nodes) |
| Cluster API with the Talos providers | | Needs a management cluster; same cost as Omni |
| Chef, Puppet | Keep correcting each machine | Agents and a server, built for large fleets |
| Salt | Similar to Ansible, with optional agents | Like Ansible, less common, no gain |
| Python to configure hosts | Good for ordering and checks | We would write preview and safe rerun; checks and actions only |
| Shell scripts | | Hard to rerun safely |
| By hand with a runbook | | Slow and drifts |

## Consequences

- Setup scripts become Ansible, checked against the live laptop with `--check` before
  anything is applied.
- The laptop can be rebuilt from code, but its etcd data cannot. A restore needs an etcd
  backup and the Talos secrets, both kept outside the laptop.
- A control-plane upgrade needs the owner, the Mac at home and a fresh etcd backup.
- While the route runs in the cluster, restarting the control-plane VM, or breaking Talos,
  Cilium or the Tailscale operator, cuts a hosted runner off from what it needs to fix.
- Hosted jobs hold credentials for the home network. They run only for branches of this
  repository, with keys limited to what each job needs.
- A root that holds the control plane and other parts follows these rules as a whole until
  it is split, so that each part can follow its own.
- Ansible's preview is weaker than a saved plan, so
  [requirement 3](../PRD/cicd.md) is only partly met.
- One control plane remains a single point of failure.
