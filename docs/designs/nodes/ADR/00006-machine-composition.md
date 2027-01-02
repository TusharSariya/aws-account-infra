# ADR 00006: What each Talos machine is made of

Status: Accepted.

## Context

Every node runs Talos, which has no shell and no packages to install. A machine is only an
image plus a configuration file, so both can be written down completely. A setting must be
written once, and another worker must not mean another copy of a file.

## Decision

**A machine is built from layers.** Only the last one is about that one machine, and it is
data, not configuration code.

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

Why layers: each setting is written once, and adding a machine is data.

**Placing a setting.** Take the first "yes". A setting is never copied into two machines:
if two need it, it moves up a layer.

| Question | Layer |
| --- | --- |
| 1. Is it a fact about one machine, such as its address or size? | Machine |
| 2. Do only some machines of a role need it? | Feature |
| 3. Do all machines of one role need it? | Role |
| 4. Do all machines need it? | Base |

**Images.** There is one image for each role, used by every machine of that role.

| Image | Extensions |
| --- | --- |
| Control plane | Guest agent, so the host can shut it down cleanly |
| Worker | Guest agent; gVisor, to sandbox code from outside; support for building images for other processor types |

An extension is added only if it has to be part of the operating system (anything that can
run as a container does), something needs it now, and it is an official Talos extension.
The list of extensions is kept in Git next to the image's ID, because the ID alone does
not show what is inside.

**Sandbox.** gVisor puts a second, smaller kernel between a container and the machine's
real one, so a harmful program has to break out of both. A cluster setting lets a pod ask
for it. **Code nobody has reviewed runs in gVisor, with no passwords and limited network
access.** A check refuses unreviewed code outside the sandbox where it can be recognised.
A sandboxed pod has no Kubernetes login, and cannot reach the cluster's other services
unless a network rule allows it.

| What it is | Sandbox |
| --- | --- |
| Scripts written by AI and run without review | Yes |
| Code from strangers | Yes |
| Tools that open files we do not trust | Yes |
| Our own reviewed applications, databases and the cache | No. Slower, for little gain |
| CI builds | Not for now. They use Docker with extra privileges, which is not expected to work in it |

gVisor does not protect what the container is given. Code can still use a password or
folder inside it, and only network rules limit the network. Memory and CPU limits are
still needed.

**Labels** say what a machine can do, not which machine it is.

- There are no `primary` or `secondary` labels.
- A machine with a persistent disk gets a label for that. On-device services ask for it.
- Labels about the machine come from these layers. None are added by hand.
- The placement controller may add its own labels while running, to track which worker an
  application is on. Those are not part of these layers.

**Host limits.** These are limits, not targets.

| Host | Kept free | Largest virtual machine |
| --- | --- | --- |
| Worker 01's server, 128 GB | 2 threads, 8 GB | 120 GB |
| Worker 02's server, 128 GB | 2 threads, 8 GB | 104 GB while its memory module is in doubt |
| Laptop, about 7 GB | About 2 GB | About 5 GB |

The OpenTofu check for 16 GB free on worker 02's server changes only if that machine has
to grow above 112 GB.

**Adding a worker.**

1. Add one entry with its name, addresses, size, role and features.
2. Create the virtual machine from the worker image.
3. Apply the configuration.
4. Check that it joins, and that the cluster sends it work.

The generated configuration passes Talos's own check. No other file changes. If one has
to, this design has failed and is corrected.

**Updating.** One machine at a time: worker 01, then worker 02, then the control plane.
Worker 01 goes first because it keeps nothing. The cluster state is backed up before the
control plane is updated. All machines run the same Talos version, except during an
update. [CI/CD ADR 00003](../../cicd/ADR/00003-on-prem-workers.md) decides how changes are
applied.

## Alternatives

| Option | For | Why not |
| --- | --- | --- |
| One full file per machine | Easy to read alone | Copies drift apart |
| One image for all | One thing to build | The control plane would carry extensions it must not use |
| One image per machine | Fits each machine exactly | More to build and update, for no gain |

## Consequences

- The final configuration has to be generated to be seen.
