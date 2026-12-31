# ADR 00006: What each Talos machine is made of

Status: Accepted 2026-12-30. Nothing here is applied yet.

## Context

Every node runs Talos, which has no shell and no packages to install. A machine is only an
image plus a configuration file, so both can be written down completely.

Today each machine has its own configuration file. The two worker files are nearly the
same, so a change has to be made twice, and a third worker would mean a third copy.

## Decision

**A machine is built from layers. Only the last one is about that one machine, and it is
data, not configuration code.**

| Layer | Applies to | Holds |
| --- | --- | --- |
| 1. Base | Every machine | Version, network plugin choice, certificate settings |
| 2. Role | Control plane, or worker | Image, kernel settings, memory reserves |
| 3. Feature | Only machines that have it | Something extra, such as a persistent disk |
| 4. Machine | One machine | Name, address, hardware address, size, role, features |

| Machine | Role | Features |
| --- | --- | --- |
| Control plane | Control plane | Small disks for its own services |
| Worker 01 | Worker | None |
| Worker 02 | Worker | Persistent disk |

### Where does my change go?

Answer in order. Stop at the first "yes".

| # | Question | Layer |
| --- | --- | --- |
| 1 | Is it a fact about one machine, such as its address or size? | Machine |
| 2 | Do only some machines of a role need it? | Feature |
| 3 | Do all machines of one role need it? | Role |
| 4 | Do all machines need it? | Base |

A setting is never copied into two machines. If two need it, it moves up a layer.

### Images

There are two images, one for each role. Every machine of a role uses the same one.

| Image | Extensions |
| --- | --- |
| Control plane | Guest agent, so the host can shut it down cleanly |
| Worker | Guest agent; gVisor, to sandbox code from outside; support for building images for other processor types |

**Can I add an extension?** Only if every answer is yes:

1. Does it have to be part of the operating system? If it can run as a container, it does.
2. Does something need it now, not only maybe later?
3. Is it an official Talos extension?

The list of extensions is kept in Git next to the image's ID, because the ID alone does not
show what is inside.

### The sandbox

gVisor puts a second, smaller kernel between a container and the machine's real one, so a
harmful program has to break out of both. A pod has to ask for it.

**Code nobody has reviewed runs in gVisor, with no passwords and limited network access.**

| What it is | Sandbox |
| --- | --- |
| Scripts written by AI and run without review | Yes |
| Code from strangers | Yes |
| Tools that open files we do not trust | Yes |
| Our own reviewed applications, databases and the cache | No. Slower, for little gain |
| CI builds | Not for now. They use Docker with extra privileges, which is not expected to work in it |

gVisor does not protect what the container is given. A password or folder inside it can
still be used by the code, and the network is limited only by network rules. Memory and
CPU limits are still needed.

### Labels

Labels say what a machine can do, not which machine it is.

- A machine with a persistent disk gets a label for that. On-device services ask for it.
- `primary` and `secondary` are replaced. They say the opposite of
  [ADR 00002](00002-workers.md) today.
- Labels about the machine come from these layers. None are added by hand.
- The placement controller may add its own labels while running, to track which worker an
  application is on. Those do not belong here.

### What each host keeps for itself

| Host | Kept free | Largest virtual machine |
| --- | --- | --- |
| Worker 01's server, 128 GB | 2 threads, 8 GB | 120 GB. Today 112 GB |
| Worker 02's server, 128 GB | 2 threads, 8 GB | 104 GB while its memory module is in doubt. Today 96 GB |
| Laptop, about 7 GB | About 2 GB | Unchanged, about 5 GB |

These are limits, not targets. Nothing needs to grow now.

### Adding a worker

1. Add one entry with its name, addresses, size, role and features.
2. Create the virtual machine from the worker image.
3. Apply the configuration.
4. Check that it joins, and that the cluster sends it work.

No other file changes. If one has to, this design has failed and is corrected.

### Updating

- One machine at a time: worker 01, then worker 02, then the control plane.
- Worker 01 goes first because it keeps nothing.
- The cluster state is backed up before the control plane is updated.
- All machines run the same Talos version, except during an update.

How changes are applied is decided in
[CI/CD ADR 00003](../../cicd/ADR/00003-on-prem-workers.md).

## Candidates

| Option | For | Against | Verdict |
| --- | --- | --- | --- |
| **Layers** | Each setting is written once; adding a machine is data | The final configuration has to be generated to be seen | **Use** |
| One full file per machine | Easy to read alone | Copies drift apart | Exclude. This is today |
| One image for all | One thing to build | The control plane would carry extensions it must not use | Exclude |
| One image per machine | Fits each exactly | More to build and update, for no gain | Exclude |

## What does not match yet

- **The sandbox is installed but cannot be used.** gVisor is in the worker image, but the
  cluster has no setting that lets a pod ask for it, so nothing runs in it. That setting is
  added, along with a check that refuses unreviewed code outside the sandbox where it can
  be recognised.
- Worker 02's configuration is not applied by OpenTofu yet. The other two are.
- Worker 01 still has a persistent disk configured. It goes away after the old copies are
  deleted ([ADR 00002](00002-workers.md)).
- The document that lists the extensions is out of date. It leaves out worker 02 and the
  support for other processor types.
- About 20 files outside the documentation use the `worker-role` label, including the
  power coordinator. They change together with the label.
- OpenTofu insists on 16 GB free on worker 02's server. That check changes only if the
  machine has to grow above 112 GB.
- Talos is 1.13.9. The latest 1.13 release is 1.13.14, and 1.15.0 is out.

## How we know it works

1. The generated configuration for today's machines matches what runs, apart from the
   changes above.
2. A third worker can be described with one new entry, and its generated configuration
   passes Talos's own check.
3. A pod that asks for the sandbox runs in it, on both workers.
4. A sandboxed pod has no Kubernetes login, and cannot reach the cluster's other services
   unless a network rule allows it.

## Sources

- `config/environments/proxmox/homelab/talos/` for today's files
- Live machines, 2026-12-30: extensions, labels and versions
- [Talos releases](https://github.com/siderolabs/talos/releases)
