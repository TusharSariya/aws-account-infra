# ADR 00002: What may run on the workers

Status: Accepted.

## Context

There are two workers. Both are large, run the same Talos image and sleep when idle.
Worker 01's disks are degraded. It is kept, and the owner will repair them.
[ADR 00001](00001-control-plane-node.md) decides what belongs on the control plane node.
Everything else goes on a worker.

## Decision

**Both workers run general container workloads. Worker 01 is completely stateless.
Worker 02 also hosts on-device services.**

Why: the rule is simple, and only one machine's data has to be protected.

An **on-device service** keeps data on the machine's own disk, or is relied on by other
work in the cluster to be there.

| | Worker 01 | Worker 02 |
| --- | --- | --- |
| Role | Overflow | Primary. Work goes here first |
| General container workloads | Yes | Yes |
| On-device services | **Never** | Yes |
| Persistent disk | None used | Yes |
| If it is lost | Less capacity, nothing else | On-device services stop until it is repaired or restored |

Which services run on worker 02 is not decided here. Each one gets its own decision.

**Can I place this here?**

| Question | Answer |
| --- | --- |
| Must it work while the workers sleep? | Neither. See ADR 00001 |
| Does it keep nothing that matters after it stops? | Either worker |
| Does it keep data on the machine, or do others rely on it being there? | Worker 02 only |

**Rules.**

- **Worker 01 can be wiped at any time.** Work there uses temporary space only, and can
  be stopped and started again elsewhere.
- Work that can run on either worker is not tied to one by name.
- Work on worker 01 copes when an on-device service is not available, because worker 02
  may be asleep. If it cannot, it wakes worker 02 too.
- Worker 02 never holds the only copy of important data. Its disk cannot move to another
  machine.
- The persistent disk is for keeping data, not for speed. It is on the same drives as
  the temporary space.
- Old copies of data on worker 01 are deleted, as the owner agreed, only once worker 02's
  copies are confirmed healthy and the owner has seen the list.

## Alternatives

| Option | For | Why not |
| --- | --- | --- |
| Data on both workers | Uses both disks | Worker 01's disks are degraded, and there are two places to protect |
| Storage copied across both | Survives losing one worker | Both must be awake, it is slow, and one copy is on degraded disks |
| Both stateless | Both can be replaced freely | Nowhere for a local cache or large data |

## Consequences

- There is one place to protect.
- Worker 02 is a single point of failure for on-device services.
- Worker 01's disk problems matter much less, because nothing on it has to be kept.
- To add capacity, add another stateless worker like worker 01.
