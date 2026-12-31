# ADR 0001: Where to store telemetry

- **Status:** Accepted
- **Date:** 2026-12-26
- **Requirements:** [PRD](../PRD/observability.md)

## Context

Logs, metrics and traces must be kept for a year, cost at most 1 USD a month in cloud spend, survive
the loss of any one machine, and be available again after a site outage.
This record decides where they are stored, and where profiles go. It first covered
logs only, and was widened with PRD amendment A2. [ADR 0002](00002-offsite-storage.md) chooses the offsite service,
[ADR 0003](00003-collector.md) the collector and [ADR 0004](00004-query.md) the query
software.

## Options

| Location for the last month | For | Against |
| --- | --- | --- |
| Control plane node | Always on, so search needs no wake | Too little compute to query |
| Worker 02 | Enough compute, and already the preferred service host | Sleeps, so the first query waits for a wake |
| Offsite only | Survives local failures and site loss | Cost limits volume. Needs internet to query |

## Why not the control plane node

The node is a 2010 laptop with 2 cores and 8 GB of memory. Collecting logs is expected
to be light, but broad searches over 30 days may use both cores and much memory,
especially if agents run several. It also shares a disk with `etcd`. These are
estimates, not measurements.

## Decision

- **Last month:** all signals are stored and queried on worker 02, capped at 30 GB in total.
- **Full year:** every node's collector uploads its own logs, metrics and traces to
  offsite storage in batches. The remaining 11 months are held only there.
- **Profiles:** taken on demand and kept on worker 02. No offsite copy is planned, because
  no collector was found that documents writing profiles to object storage.
- **While worker 02 sleeps:** other nodes buffer on disk and deliver when it wakes.
- **Queries:** a gateway on the control plane node wakes worker 02 when the owner or an
  agent opens the page or calls the API, as for Gemini Studio and AI Chat.
- **Always on:** receivers for syslog and Talos logs, and polling of network and power
  devices, stay on the control plane node.

```text
control plane collector ──┬──> offsite (1 year)
                          └──> (buffer) ──> worker 02 <── gateway <── owner, agents
worker 01 collector ──────┬──> offsite
                          └──> (buffer) ──> worker 02
worker 02 collector ──────┬──> offsite
                          └──> stores on worker 02 (30 days)
```

## Consequences

- One machine holds the stores, and no querying load on the control plane node.
- Delivering telemetry must not wake worker 02 or keep it awake. Only queries do.
- The first query after a sleep waits several minutes, and agents must retry while the
  gateway reports that the server is waking.
- Query sessions keep worker 02 up until it is idle, which uses power.
- Offsite storage does not depend on worker 02, so logs reach it while worker 02 sleeps.
- Each node needs offsite credentials that can only add objects, and sends its data twice.
- If worker 02 fails, queries stop until it recovers, and recent data exists only offsite
  and in collector buffers. See PRD amendment A1.
- If 30 days of data exceed 30 GB, the oldest is dropped from worker 02 first. Offsite storage still
  has the logs, metrics and traces.

## Deferred to a later ADR

- How to query data that is only offsite.

## Open questions

- How large must each node's buffer be to cover the longest sleep?
- How much does each signal produce a day, and does a year offsite fit 1 USD a month?
- Is 30 GB still the right cap with four signals?
