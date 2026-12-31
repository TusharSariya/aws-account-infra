# PRD: Node design

Status: Draft. Written 2026-12-30.

## Problem

The cluster's machines were added one at a time, and what each one is made of was never
designed as a whole:

- The two workers have nearly the same Talos settings, written out twice.
- Git pins each Talos image by its ID. The list of extensions inside it is only in
  documents, and one of those is out of date.
- Worker 02's Talos configuration is in Git, but OpenTofu does not apply it. Its
  virtual machine's state is a local file on one computer.
- Node addresses are written into the OpenTofu code, so adding a node means changing
  code.
- A desktop with a GPU joined as a fourth node running Ubuntu. It has been offline since
  October 2026 and is managed by nothing.

## Users

The owner and the owner's agents. There are no external users.

## Goals

- It is clear what each machine is, and why.
- Machines that do the same job are built the same way.
- A lost machine can be rebuilt without guessing.
- Adding a machine is routine.

## The nodes today

| Node | Role | Runs on | Size | Notes |
| --- | --- | --- | --- | --- |
| `talos-cp-01` | Control plane | QEMU on an Ubuntu laptop | 3 CPUs, 5.5 GiB | Always on. The only control plane |
| `talos-worker-01` | Worker | Proxmox | 38 CPUs, 112 GiB | Overflow work. Sleeps when idle |
| `talos-worker-02` | Worker | Proxmox | 38 CPUs, 96 GiB | Preferred for services. Sleeps when idle |
| `ubuntu-gpu-01` | None | Ubuntu desktop | | **To be removed.** No current app needs it |

## Scope

- **Hardware:** which machine does which job, and its known limits.
- **Hosts and virtual machines:** what runs under Talos, and how large each virtual
  machine is.
- **Talos:** versions, images, extensions and machine configuration.
- **Disks:** which disk holds the system and which holds data.
- **Network identity:** names and addresses.
- **Roles:** labels, taints and what kind of work each node accepts.

## Requirements

1. **Rebuild.** Any node can be rebuilt from this repository and the stored secrets,
   following written steps. Data on its disks is not part of this.
2. **Same role, same build.** Nodes with the same role share one configuration. Every
   difference between them is listed, with a reason.
3. **Expandability.** Adding a node to an existing role means adding data, not code.
4. **One operating system.** Every cluster node runs Talos.
5. **Known contents.** Git shows what is in each image and why it is there, not only the
   image's ID.
6. **Known versions.** The cluster has one Talos version and one Kubernetes version,
   except while an upgrade is under way.
7. **Truth.** Live nodes match Git, and a difference is noticed.
8. **Protected data.** Changing or rebuilding a node never wipes a data disk unless the
   owner approves exactly that.
9. **Known limits.** Hardware limits that affect decisions are written down, such as
   worker 01's degraded disks and the laptop's small memory.
10. **Security.** A node has only the extensions and access its role needs.

## How we know it works

| Requirement | Check |
| --- | --- |
| 1 | One worker is rebuilt from the written steps |
| 2, 3 | A test node is described by one entry and one small file, and its configuration generates without code changes |
| 5, 6, 7 | A check compares each live node's image, extensions and versions with Git and finds no difference |
| 8 | The plan for a node change shows no data disk being replaced |

The first change under this design only tidies up. The configuration generated for each
node must be the same before and after it.

## Non-goals

- How a change is reviewed, applied and undone. That is the [CI/CD design](../../cicd/PRD/cicd.md).
- What runs in the cluster.
- Restoring application data.
- More control planes. One is accepted for now, and recovery is covered in the CI/CD
  design.
- GPU work in the cluster. It returns only with an app that needs it.

## Open questions

None at the moment.

Answered by the owner on 2026-12-30:

- The control plane stays on the laptop.
- Worker 01 is kept, and its disks will be repaired.
- Each Proxmox server keeps 2 threads and 8 GB free for itself.

## Related

- [ADR 00001: what may run on the control plane node](../ADR/00001-control-plane-node.md)
- [ADR 00002: what may run on the workers](../ADR/00002-workers.md)
- [ADR 00003: the persistent filesystem on worker 02](../ADR/00003-persistent-files.md)
- [ADR 00004: the database on worker 02](../ADR/00004-database.md)
- [ADR 00005: the dependency cache on worker 02](../ADR/00005-dependency-cache.md)
- [ADR 00006: what each Talos machine is made of](../ADR/00006-machine-composition.md)
- [CI/CD ADR 00002: on-prem control plane](../../cicd/ADR/00002-on-prem-control-plane.md)
- [CI/CD ADR 00003: on-prem workers](../../cicd/ADR/00003-on-prem-workers.md)
- Hardware history: "Homelab hardware context" in `AGENTS.md`
