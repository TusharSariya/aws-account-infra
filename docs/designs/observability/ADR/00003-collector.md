# ADR 0003: Telemetry collector

- **Status:** Accepted
- **Date:** 2026-12-26
- **Requirements:** [PRD](../PRD/observability.md)
- **Depends on:** [ADR 0001](00001-location.md), where telemetry is stored, and
  [ADR 0002](00002-offsite-storage.md), the offsite service and its layout
- **Related:** [ADR 0004](00004-query.md), the query software. The two are chosen
  separately: the collector must only be able to send to what is chosen there.

## Context

ADR 0001 has every machine upload its logs, metrics and traces to S3, and also send
them to worker 02, buffering while it sleeps. Profiles are taken on demand and go to
worker 02 only. This record chooses the software that collects and sends all four.

## Requirements

- **Logs:** containers, hosts, Talos services, kernel, Kubernetes events, syslog, Macs.
- **Metrics:** hosts, Kubernetes and containers, Prometheus endpoints, OTLP, and SNMP for
  network and power devices.
- **Traces:** receive OTLP, with sampling.
- **Profiles:** on demand, without changing application code where possible.
- Send logs, metrics and traces to S3 and to worker 02, with separate buffers.
- Keep uploading to S3 while worker 02 sleeps, and never wake it.
- Resume after a reboot without losing data or resending large amounts.
- Run lightly on the 2-core control plane laptop.
- Pick up new nodes automatically.
- Use S3 credentials that can only add objects.

## Candidates

From official documentation on 2026-12-26. Nothing here has been run or measured. "Not
checked" means the page was not read. The maturity words are each project's own.

### Signals

| Candidate | Logs | Metrics | Traces | Profiles |
| --- | --- | --- | --- | --- |
| Grafana Alloy | Yes | Yes, with SNMP | Yes, with sampling | Yes, including eBPF |
| OpenTelemetry Collector (contrib) | Yes | Yes, SNMP alpha | Yes, tail sampling beta | Alpha |
| Vector | Yes | Partial, no SNMP | OTLP experimental | None found |
| Fluent Bit | Yes | Host and OTLP; rest not checked | OTLP stable | OTLP passthrough experimental |
| vlagent and vmagent | vlagent | vmagent | No agent found | None found |

### S3 and buffering

| Candidate | S3 output | Full buffer | One down destination stalls another |
| --- | --- | --- | --- |
| Grafana Alloy | Experimental | Rejects new data | Yes for Loki outputs; not stated for others |
| OpenTelemetry Collector | Alpha for logs, metrics and traces | Rejects new data | Not stated; queues are per exporter |
| Vector | Stable for logs, metrics and traces | Blocks or drops newest | Likely when blocking (inferred) |
| Fluent Bit | Yes; signal types not checked | Drops oldest | Not stated |
| vlagent and vmagent | None found | Drops oldest | No, queues are per destination |

### Grafana Alloy

Grafana's distribution of the OpenTelemetry Collector, with Prometheus and profiling
components built in.

- **Logs:** [journald](https://grafana.com/docs/alloy/latest/reference/components/loki/loki.source.journal/),
  [Kubernetes events](https://grafana.com/docs/alloy/latest/reference/components/loki/loki.source.kubernetes_events/),
  syslog and files.
- **Metrics:** [scraping and exporters](https://grafana.com/docs/alloy/latest/reference/components/prometheus/),
  including a [built-in SNMP exporter](https://grafana.com/docs/alloy/latest/reference/components/prometheus/prometheus.exporter.snmp/)
  and cAdvisor.
- **Traces:** [OTLP, Jaeger and Zipkin receivers](https://grafana.com/docs/alloy/latest/reference/components/otelcol/),
  tail and probability sampling.
- **Profiles:** [eBPF](https://grafana.com/docs/alloy/latest/reference/components/pyroscope/pyroscope.ebpf/),
  Java and scraping. eBPF needs root or privileged access. Talos support is not checked.
- **S3:** [experimental exporter](https://grafana.com/docs/alloy/latest/reference/components/otelcol/otelcol.exporter.awss3/),
  which by default discards a batch after 5 minutes of failures. Set it to retry
  forever and use a disk queue.
- **Not checked:** how logs from its Loki-style inputs reach the S3 exporter.

### OpenTelemetry Collector (contrib)

The vendor-neutral collector that Alloy is built on.

- **Logs and metrics:** [host metrics](https://github.com/open-telemetry/opentelemetry-collector-contrib/tree/main/receiver/hostmetricsreceiver)
  and [kubelet statistics](https://github.com/open-telemetry/opentelemetry-collector-contrib/tree/main/receiver/kubeletstatsreceiver)
  (beta), [Prometheus scraping](https://github.com/open-telemetry/opentelemetry-collector-contrib/tree/main/receiver/prometheusreceiver)
  (beta), [SNMP](https://github.com/open-telemetry/opentelemetry-collector-contrib/tree/main/receiver/snmpreceiver)
  (alpha for metrics).
- **Traces:** [tail sampling](https://github.com/open-telemetry/opentelemetry-collector-contrib/tree/main/processor/tailsamplingprocessor),
  which needs all spans of a trace to reach one instance.
- **Profiles:** a separate [eBPF profiler](https://github.com/open-telemetry/opentelemetry-ebpf-profiler),
  alpha, needs Linux 5.10 or later.
- **S3:** [awss3 exporter](https://github.com/open-telemetry/opentelemetry-collector-contrib/tree/main/exporter/awss3exporter),
  alpha.
- **[Buffers](https://github.com/open-telemetry/opentelemetry-collector/tree/main/exporter/exporterhelper):**
  a queue per exporter, which can be kept on disk. New data is rejected when full.

### Vector

- **Good:** the only [S3 output](https://vector.dev/docs/reference/configuration/sinks/aws_s3/)
  here marked stable. Stable
  [host metrics](https://vector.dev/docs/reference/configuration/sources/host_metrics/) and
  [Prometheus scraping](https://vector.dev/docs/reference/configuration/sources/prometheus_scrape/).
- **Gaps:** no profiles or SNMP, and [trace support](https://vector.dev/docs/reference/configuration/sources/opentelemetry/)
  is experimental. Its remote write output is beta.

### Fluent Bit

- **Good:** small, written in C.
  [OTLP](https://docs.fluentbit.io/manual/data-pipeline/inputs/opentelemetry) logs,
  metrics and traces are stable.
  [Host metrics](https://docs.fluentbit.io/manual/data-pipeline/inputs/node-exporter-metrics)
  are Linux-based.
- **Gaps:** profiles are experimental passthrough only. SNMP, Prometheus scraping and
  kubelet metrics are not checked.

### vlagent and vmagent

- **Good:** light [agents](https://docs.victoriametrics.com/victoriametrics/vmagent/)
  with separate disk queues.
- **Gaps:** two agents for two signals, none for traces or profiles, and no S3 output.

## Deep dive: Alloy and the OpenTelemetry Collector

Alloy is Grafana's distribution of the OpenTelemetry Collector, with its own
configuration language and added components.

| Topic | Grafana Alloy | OpenTelemetry Collector (contrib) |
| --- | --- | --- |
| Configuration | [Its own syntax](https://grafana.com/docs/alloy/latest/reference/cli/run/) | YAML |
| Moving config | [Converts Collector config](https://grafana.com/docs/alloy/latest/reference/cli/convert/) to Alloy (public preview) | No converter from Alloy found |
| Debugging | [Built-in web UI](https://grafana.com/docs/alloy/latest/reference/cli/run/) for running components | Not checked |
| Maturity labels | Experimental, public preview, generally available ([levels](https://grafana.com/docs/release-life-cycle/)) | [Development, alpha, beta, stable](https://github.com/open-telemetry/opentelemetry-collector/blob/main/docs/component-stability.md), per signal |
| Releases | [About every three weeks](https://github.com/grafana/alloy) | Cadence not stated; [versioning policy](https://github.com/open-telemetry/opentelemetry-collector/blob/main/VERSIONING.md) |
| Platforms | [Linux and macOS on amd64 and arm64, Windows](https://grafana.com/docs/alloy/latest/set-up/install/) | Not checked |
| Sharing work | [Built-in clustering](https://grafana.com/docs/alloy/latest/reference/cli/run/) | Not checked |
| Other backends | OTLP, Prometheus, Kafka and others | OTLP, Prometheus, Kafka and others |
| Resource figures | None found | None found |

### Points that matter here

- **Three Alloy features we need are not generally available.** The
  [S3 exporter](https://grafana.com/docs/alloy/latest/reference/components/otelcol/otelcol.exporter.awss3/)
  is experimental. The
  [disk queue](https://grafana.com/docs/alloy/latest/reference/components/otelcol/otelcol.storage.file/)
  is public preview. So Alloy must run with `--stability.level=experimental`, which may
  also turn on experimental behaviour elsewhere. Experimental features can be removed
  without notice. Pin the version and retest before each upgrade.
- **The S3 exporter lags upstream.** Alloy documents gzip or no compression. The
  [upstream exporter](https://github.com/open-telemetry/opentelemetry-collector-contrib/tree/main/exporter/awss3exporter)
  also offers zstd and others.
- **Bridges are needed for S3.** Alloy's log and metric pipelines must be converted
  with [otelcol.receiver.loki](https://grafana.com/docs/alloy/latest/reference/components/otelcol/otelcol.receiver.loki/)
  and [otelcol.receiver.prometheus](https://grafana.com/docs/alloy/latest/reference/components/otelcol/otelcol.receiver.prometheus/).
  Both are Alloy's own. Their use with the S3 exporter is expected from the design but
  no documented example was found.
- **Set two processors.** Batching, since the default sends every 200 ms, and a memory
  limiter, which drops data above its limit.
- **Not checked:** Kubernetes installation, and running on Talos.

## Decision

Use **Grafana Alloy** on every machine. It collects all four signals, with SNMP and eBPF
profiling, in one agent.

The accepted risk is that the S3 path ADR 0001 relies on is experimental. If the test
below fails, first try the OpenTelemetry Collector, whose S3 exporter is alpha, or send
S3 copies through Vector as a second agent.

## Test before rollout

1. Send logs, metrics and traces through the bridges to S3 and a second destination.
2. Block the second destination until its queue fills, and confirm S3 still receives.
3. Restore it, then count lost and duplicated records.
4. Reboot the collector during the outage and count again.
5. Measure memory and CPU on the control plane laptop.
6. Take an eBPF profile on a Talos worker.

## Buffer settings

The defaults lose data during a long sleep. The Prometheus output
[drops samples older than 8 hours](https://grafana.com/docs/alloy/latest/reference/components/prometheus/prometheus.remote_write/),
and the Loki output
[drops a batch after 10 retries](https://grafana.com/docs/alloy/latest/reference/components/loki/loki.write/).
Change both, or send through the OpenTelemetry outputs with a disk queue, and include
this in the test.

## Open questions

- How much does each signal produce a day?
- How long is the longest sleep that the queue must cover?
- Does Talos allow the access eBPF profiling needs?
