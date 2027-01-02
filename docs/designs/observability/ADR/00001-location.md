# ADR 00001: Where to store telemetry

Status: Accepted

## Context

Logs, metrics and traces must be kept for a year for at most 1 USD a month of cloud spend,
survive the loss of any one machine, and be available again after a site outage
([PRD](../PRD/observability.md)). The control plane node is always on but small. Worker 02
has enough compute and is the preferred service host, but it sleeps.

## Decision

**Last month.** All signals are stored and queried on worker 02, capped at 30 GB in total.
It has enough compute for broad searches, and keeping a month locally avoids cloud cost.

**Full year.** Every node's collector uploads its own logs, metrics and traces to offsite
storage in batches. The other 11 months are held only there.
[ADR 00002](00002-offsite-storage.md) chooses the service,
[ADR 00003](00003-collector.md) the collector and [ADR 00004](00004-query.md) the query
software.

**Profiles** are taken on demand and kept on worker 02. No offsite copy is planned,
because no collector was found that documents writing profiles to object storage.

**Sleep.** While worker 02 sleeps, other nodes buffer on disk and deliver when it wakes.
Delivering telemetry never wakes worker 02 or keeps it awake. Only queries do.

**Queries.** A gateway on the control plane node wakes worker 02 when the owner or an
agent opens the page or calls the API.

**Always on.** Receivers for syslog and Talos logs, and polling of network and power
devices, stay on the control plane node.

## Alternatives

| Option | For | Why not |
| --- | --- | --- |
| Last month on the control plane node | Always on, so a search needs no wake | Estimated too small for broad 30-day searches (2 cores, 8 GB), especially several at once from agents, and its disk is shared with `etcd` |
| Offsite only | Survives local failures and losing the site | Cost limits volume, and querying needs the internet |

## Consequences

- One machine holds the stores, and the control plane node carries no query load.
- The first query after a sleep waits several minutes. Agents must retry while the gateway
  reports that the server is waking.
- Query sessions keep worker 02 up until it is idle, which uses power.
- Offsite storage does not depend on worker 02, so logs reach it while worker 02 sleeps.
- Each node sends its data twice, and needs offsite credentials that can only add objects.
- If worker 02 fails, queries stop until it recovers, and recent data exists only offsite
  and in collector buffers. The PRD allows this pause (requirement 5).
- If 30 days of data exceed 30 GB, the oldest is dropped from worker 02 first. Offsite
  storage still has the logs, metrics and traces.
- How to query data that is only offsite is left to a later ADR.

## Open questions

- How large must each node's buffer be to cover the longest sleep?
- Is 30 GB the right cap for four signals?
