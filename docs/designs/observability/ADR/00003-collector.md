# ADR 00003: Telemetry collector

Status: Accepted.

## Context

[ADR 00001](00001-location.md) has every machine upload its logs, metrics and traces to
S3, and also send them to worker 02, buffering while it sleeps. Profiles are taken on
demand and go to worker 02 only. One collector choice must cover all four
([PRD](../PRD/observability.md)). It only has to send to the stores chosen in
[ADR 00004](00004-query.md).

- **Logs:** containers, hosts, Talos services, kernel, Kubernetes events, syslog, Macs.
- **Metrics:** hosts, Kubernetes and containers, Prometheus endpoints, OTLP, and SNMP for
  network and power devices.
- **Traces:** received over OTLP, with sampling.
- **Profiles:** on demand, without changing application code where possible.
- S3 and worker 02 have separate buffers. Uploads to S3 continue while worker 02 sleeps,
  and never wake it.
- A reboot loses no data and does not resend large amounts.
- The collector runs lightly on the 2-core control plane laptop.
- New nodes are picked up automatically.
- S3 credentials can only add objects ([ADR 00002](00002-offsite-storage.md)).

## Decision

**Grafana Alloy runs on every machine.** One agent collects all four signals, including
SNMP and eBPF profiles. No other candidate does that without a second agent or alpha parts.

**S3 path.** Alloy's log and metric pipelines reach the S3 exporter through
`otelcol.receiver.loki` and `otelcol.receiver.prometheus`. The exporter retries forever,
with a disk queue.

**Experimental features.** The S3 exporter is experimental and the disk queue is in public
preview, so Alloy runs with `--stability.level=experimental`. The Alloy version is pinned,
and retested before each upgrade.

**No loss during a sleep.** By default, the Prometheus output drops samples older than 8
hours and the Loki output drops a batch after 10 retries. Both defaults are changed, or
the data goes through the OpenTelemetry outputs with a disk queue.

**Processors.** A batch processor is set, because the default sends every 200 ms. A memory
limiter is set, and drops data above its limit.

**Proof.** The S3 path must pass this test before rollout:

1. Logs, metrics and traces reach S3 and a second destination through the bridges.
2. S3 still receives when the second destination is blocked and its queue is full.
3. Lost and duplicated records are counted after that destination returns, and again
   after a collector reboot during the outage.
4. The buffer settings hold through a long sleep.
5. Memory and CPU are measured on the control plane laptop.
6. An eBPF profile can be taken on a Talos worker.

**Fallback.** If the test fails, the OpenTelemetry Collector is tried first, or Vector is
added as a second agent for the S3 copies.

## Alternatives

| Option | For | Why not |
| --- | --- | --- |
| OpenTelemetry Collector (contrib) | Vendor-neutral, with a queue per exporter | SNMP and profiles are only alpha, with a separate profiler. It stays the first fallback |
| Vector | The only S3 output here marked stable | No profiles or SNMP, and trace support is experimental. It stays a fallback for S3 copies |
| Fluent Bit | Small, with stable OTLP logs, metrics and traces | Profiles are only an experimental passthrough |
| vlagent and vmagent | Light, with separate disk queues | Two agents for two signals, none for traces or profiles, and no S3 output found |

## Consequences

- The S3 path that ADR 00001 relies on rests on experimental features. This is the accepted
  risk. They can be removed without notice, and the experimental level may turn on
  experimental behaviour elsewhere.
- Alloy documents only gzip or no compression for S3.
- A full buffer rejects new data.
- With Loki outputs, one destination that is down can stall another.
- eBPF profiling needs root or privileged access.
- Alloy has its own configuration language.
