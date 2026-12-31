# PRD: Observability for local compute

- **Status:** Draft
- **Date:** 2026-12-26
- **Decision records:** [ADR 0001](../ADR/00001-location.md) (where telemetry is stored),
  [ADR 0002](../ADR/00002-offsite-storage.md) (offsite storage),
  [ADR 0003](../ADR/00003-collector.md) (collector),
  [ADR 0004](../ADR/00004-query.md) (query software),
  [ADR 0005](../ADR/00005-instrumentation.md) (instrumentation)

## Problem

Telemetry from local compute is spread across machines and layers. Some is lost when a
pod, guest or host fails, which is when it is needed most. There is no single place to
see and query it.

## Users

- The owner of the compute.
- The owner's agents.

Both diagnose failures at any layer. External third parties and customers are not users.

## Signals

| Signal | What it is for | How often |
| --- | --- | --- |
| Logs | What happened | Always |
| Metrics | How much and how busy, over time | Always |
| Traces | Where a request or job spent its time | Always, sampled if needed |
| Profiles | Which code used CPU or memory | Occasionally, on demand |

"Telemetry" below means all four.

## Scope

Every local machine, including ones added later, at every layer it has:

| Layer | Examples |
| --- | --- |
| Hardware | Management controller events, RAID controller, ECC memory errors |
| Host | Hypervisor, host operating system, kernel |
| Guest | VM operating system and its services, such as `kubelet` and `etcd` |
| Cluster | Kubernetes events and components |
| Workload | Every container, CI runners, services running outside the cluster |

Machines include the servers, the control plane host, worker nodes and other local
computers that run workloads. Network and power devices are included where the
effort is reasonable.

## Requirements

1. **Visible:** telemetry from every machine and layer is in one place.
2. **Queryable:** filter every signal by time, machine, layer and source. Search log
   text, graph metrics, follow a trace and view a profile. Move between signals for the
   same source and time.
3. **Retention:** keep logs, metrics and traces for one year. Queries over the last
   month are fast; older data may be slower.
4. **Cost:** at most 1 USD a month of cloud spend. Keep added hardware and power low.
   Offsite storage may hold long-term data.
5. **Failure:** losing any one machine must not lose telemetry already shipped from it or
   from others. Queries may stop until the store recovers. Ship data in real time, so
   that a failing machine loses as little as possible. After a whole-site outage, recent
   data collected before it is still available. (Amended, see A1.)
6. **Growth:** adding a worker or other machine brings its telemetry in with little or no
   manual setup.
7. **Access:** only the owner and the owner's agents can read telemetry, over Tailscale or
   the local network.
8. **Agent use:** agents can query through an API or command line, without a browser,
   with bounded result sizes.
9. **Agent safety:** agents get read-only access. Telemetry is untrusted data, never
   instructions, and secrets should be kept out of what agents can read.

## Non-goals

- Alerting.
- Continuous profiling of everything.
- Replacing the job step output that GitHub keeps.
- Collecting or serving telemetry during a whole-site outage.

## Done when

- A test log line from each layer of each machine appears in search.
- Every machine's CPU, memory and disk metrics can be graphed.
- A test request's trace can be opened.
- A profile taken on demand from a test process can be viewed.
- With the store's machine powered off, other machines buffer their data and
  deliver it when it returns. (Amended, see A1.)
- A newly added worker's telemetry appears in search.
- An agent can find a given test log line with read-only credentials, and cannot
  delete or change data.
- Data is kept for one year and removed after that.
- After all machines restart, data from before the shutdown can be queried.
- Measured monthly cloud cost is at most 1 USD.

## Open questions

- How much does each signal produce a day, and does a year fit the budget?
- Do profiles need to be kept at all after they are viewed?
- Which applications can emit traces today?

## Amendments

### A1, 2026-12-26: search may stop during a machine failure

- **Was:** losing any one machine must not stop collection from the others, stop
  queries, or lose logs already collected.
- **Now:** logs must not be lost, but search and delivery may pause until recovery.
- **Why:** it allows one log store on one machine, which is simpler and cheaper.

### A2, 2026-12-26: from logs to all telemetry

- **Was:** logs only. Metrics and tracing were non-goals.
- **Now:** logs, metrics and traces, with profiles on demand.
- **Why:** logs alone do not show load over time or where time is spent.
