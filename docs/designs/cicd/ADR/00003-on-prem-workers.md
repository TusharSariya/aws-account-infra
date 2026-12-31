# ADR 00003: Tooling for on-prem workers

Status: Accepted for the tools and GitHub-hosted runners. The network path is proposed.

## Context

- Each of the two worker servers has three layers: Proxmox on the hardware, a virtual
  machine on Proxmox, and Talos in the virtual machine.
- Changes need a preview, and a rebuild must not need anything running in the homelab.
- Workers sleep, so a job has to wake them first.
- The engine is OpenTofu with Terragrunt ([ADR 00001](00001-cloud.md)).

The [control plane](00002-on-prem-control-plane.md) has its own decision, and so does what
runs inside the cluster. The Talos choices in ADR 00002 apply here too.

## Decision

| Layer | Tool |
| --- | --- |
| Installing Proxmox hosts | By hand, from a short checklist |
| Proxmox host operating system | Ansible |
| Virtual machines and Proxmox objects | OpenTofu and Terragrunt with `bpg/proxmox` |
| Talos configuration and bootstrap | OpenTofu and Terragrunt with `siderolabs/talos` |
| Talos upgrades | OpenTofu with `siderolabs/talos` 0.12 or later, from hosted runners, one node at a time |
| Kubernetes upgrades | With the control plane ([ADR 00002](00002-on-prem-control-plane.md)) |
| Guards, checks and one-off actions | Python; bash only for short bootstrap steps |
| Diagnosis and emergency recovery | `talosctl`, by hand, then written back to code |

**Why these.** One engine covers cloud, Proxmox and Talos, with a preview before changes, and
a rebuild needs nothing running in the homelab. `bpg/proxmox` supports current Proxmox
releases and is actively maintained.

**Boundary.** Ansible owns what is inside the host's operating system. OpenTofu owns the
objects exposed by the Proxmox and Talos APIs. No setting belongs to both. `bpg/proxmox`
can manage some host settings, but is used only for objects in the Proxmox API.

**Code, not scripts.** A script that creates or configures something lasting belongs in
OpenTofu or Ansible instead.

**State.** Every root keeps its state in S3, including each worker's.

**Changes.** The pipeline pushes them: a plan on the pull request, then an approved apply.
For recovery, the same code is run by hand from the operator Mac. There is no management
server.

**Where applies run.** On GitHub-hosted runners, with the operator Mac as the fallback.
The network path (proposed), including what is changed only by hand, and the state design
are in [ADR 00002](00002-on-prem-control-plane.md).

**Waking.** A job wakes the workers through the cluster's API. When the control plane is
down, the servers are powered on by hand.

**Safety rules**

- Never recreate state.
- Never accept a plan that replaces a VM or its disks.
- Never generate new Talos secrets or bootstrap an existing cluster.
- The recovery order is written down, and rehearsed where it can be.

## Alternatives

| Option | For | Why not |
| --- | --- | --- |
| Telmate provider | | Older, and no reason to move to it |
| Ansible `community.proxmox` for VMs | Can create VMs | No plan and no state |
| Proxmox CLI and API scripts | | No preview and no record; recovery only |
| Cluster API with the Proxmox provider | | Needs a management cluster |
| Crossplane | | Needs a cluster |
| Manual push as the normal path | Works when everything else is down | No record unless kept; recovery only |
| Management server (Omni, Cluster API, AWX, Semaphore) | An interface and continuous correction | One more thing to run and rebuild |
| Pull (`ansible-pull`) | No inbound access needed | Hard to preview or order, and impossible on Talos |

Talos and host tools are compared in [ADR 00002](00002-on-prem-control-plane.md).

## Consequences

- One engine covers cloud, Proxmox and Talos.
- The runner must be able to reach the machines.
- Ansible has a narrow scope, and its secrets stay out of the repository.
- Before the first Talos upgrade, moving to the provider version that supports it gives a
  plan with no changes. Worker 01 is upgraded first, then worker 02.
- Ansible's `--check` preview is weaker than a saved plan, so
  [requirement 3](../PRD/cicd.md) is only partly met for host changes.
- Hardware, firmware settings and booting installers remain manual.
