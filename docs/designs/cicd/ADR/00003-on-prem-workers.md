# ADR 00003: Tooling for on-prem workers

Status: Accepted for the tools and GitHub-hosted runners. The network path is proposed.
Researched 2026-12-27.

## Context

This covers the two worker servers, layer by layer: Proxmox on the hardware, a virtual
machine on Proxmox, and Talos in the virtual machine. The control plane has a different
host and is managed differently, so it has [its own decision](00002-on-prem-control-plane.md).
What runs inside the cluster is separate again. [ADR 00001](00001-cloud.md) chose
OpenTofu with Terragrunt.

The Talos choices from ADR 00002 apply here too.

Today ([ownership runbook](../../../runbooks/main-cluster-iac.md)):

| Layer | How it is managed |
| --- | --- |
| Proxmox host operating systems | By hand |
| Worker 01 VM and CI runner VM | OpenTofu, applied by CI |
| Worker 02 VM | OpenTofu with **local state on one computer**, by hand |
| Talos machine configuration, Cilium, storage | OpenTofu, applied by CI |

Ansible was used and has been removed (#89).

## Decision

| Layer | Tool |
| --- | --- |
| Installing Proxmox hosts | By hand, from a short checklist |
| Configuring the Proxmox host operating system | Ansible |
| Virtual machines and Proxmox objects | OpenTofu and Terragrunt with `bpg/proxmox` |
| Talos configuration and bootstrap | OpenTofu and Terragrunt with `siderolabs/talos` |
| Talos upgrades on workers | OpenTofu with `siderolabs/talos` 0.12 or later, from hosted runners, one node at a time |
| Kubernetes upgrades | With the control plane, see ADR 00002 |
| Guards, checks and one-off actions | Python; bash only for short bootstrap steps |
| Diagnosis and emergency recovery | `talosctl`, by hand, then written back to code |

Every root keeps its state in S3, including worker 02's.

A script that creates or configures something that should stay belongs in OpenTofu
or Ansible instead.

### How changes are driven

Normal changes are pushed by the pipeline: a plan on the pull request, then an
approved apply. For recovery, the same code is run by hand from the operator Mac.
There is no management server.

| Model | Trade-off | Verdict |
| --- | --- | --- |
| Pipeline push | Reviewed and recorded; the runner must reach the machines | **Use** |
| Manual push | Works when everything else is down; no record unless kept | Recovery only |
| Management server (Omni, Cluster API, AWX, Semaphore) | UI and continuous correction; one more thing to run and rebuild | Exclude |
| Pull (`ansible-pull`) | No inbound access; hard to preview or order; impossible on Talos | Exclude |

### Where applies run

On GitHub-hosted runners, with the operator Mac as the fallback. The network path and
state are described in [ADR 00002](00002-on-prem-control-plane.md).

Workers sleep, so a job has to wake them first. Today that goes through the cluster's
API, which needs the control plane to be up. When it is not, the servers are powered
on by hand.

## Candidates

### Virtual machines

| Tool | Notes | Verdict |
| --- | --- | --- |
| `bpg/proxmox` provider | Targets Proxmox VE 9.x; actively released (0.127.0, 2026-12-19). We pin 0.112.0 | **Use** |
| Telmate provider | Older alternative; status not checked | Exclude: no reason to move |
| Ansible `community.proxmox` | Can create VMs, but shows no plan and keeps no state | Exclude for VMs |
| Proxmox CLI and API scripts | No preview, no record | Exclude, apart from recovery |
| Cluster API with the Proxmox provider | Needs a management cluster | Exclude |
| Crossplane | Needs a cluster | Exclude |

### Talos and host operating systems

Compared in [ADR 00002](00002-on-prem-control-plane.md). The choices are the same. One
addition: `bpg/proxmox` can manage some Proxmox host settings, and is used only for
objects in the Proxmox API.

The boundary: Ansible owns what is inside the host's operating system. OpenTofu owns
objects exposed by the Proxmox and Talos APIs. No setting belongs to both.

## Why

- One engine for cloud, Proxmox and Talos, with a preview before changes.
- Nothing needed for a rebuild has to be running in the homelab.
- The host layer is the largest gap for recovery from nothing: it is manual today.

## Consequences

- Move worker 02's state to S3 without recreating the VM. This is the most urgent
  item: losing one file loses the record of the preferred service host.
- Ansible returns, after being removed. It needs a narrow scope to avoid the same
  end, and secrets for it must stay out of the repository.
- The Talos provider moves from 0.11.0 to 0.12 or later, with a plan that shows no
  changes, before the first upgrade. Worker 01 goes first, then worker 02.
- Ansible's `--check` preview is weaker than a saved plan, so requirement 3 is only
  partly met for host changes.
- Physical steps remain by hand: hardware, firmware settings and booting installers.

## Rules

- Never recreate state, and never accept a plan that replaces a VM or its disks.
- Never generate new Talos secrets or bootstrap an existing cluster.
- The recovery order is written down and rehearsed where it can be.

## Not verified

- How the provider's upgrade resources behave on this cluster.
- Removal of Ansible (#89): the reason was not reviewed here.

## Sources

- [bpg/proxmox releases](https://github.com/bpg/terraform-provider-proxmox/releases)
- [community.proxmox](https://docs.ansible.com/projects/ansible/latest/collections/community/proxmox/index.html)
