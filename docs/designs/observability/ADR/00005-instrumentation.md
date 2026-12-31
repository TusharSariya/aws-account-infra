# ADR 00005: Instrumentation stack

Status: Accepted.

## Context

Programs and the cluster must produce logs, metrics, traces and profiles on an on-premises
Kubernetes cluster running Talos and Cilium ([PRD](../PRD/observability.md)). Python comes
first and other languages follow. AWS Lambda is outside this record.

- Telemetry goes to our own collector, with no vendor account.
- As many signals and languages as possible are covered without lock-in. An open standard,
  OTLP, lets stores and collectors change without touching programs.
- Tools work on self-hosted Kubernetes and on Talos, and are actively developed and widely
  used.
- No second storage stack duplicates [ADR 00004](00004-query.md).

## Decision

**OpenTelemetry, injected by the OpenTelemetry Operator.** Images hold what is specific to
the application. The platform supplies what is the same for every application.

Why the Operator: a pod annotation turns it on, one resource upgrades every pod, and it works
for third-party images in supported languages.

| Need | Use |
| --- | --- |
| Our own programs in the cluster | OpenTelemetry, injected by the Operator |
| Custom spans and metrics | `opentelemetry-api` in the application code |
| Programs outside the cluster | The OpenTelemetry SDK, set up by hand |
| Programs that cannot be injected | Beyla, through Alloy |
| Profiles | eBPF profiling in Alloy; the Pyroscope SDK where that is not enough |
| Cluster state and nodes | `kube-state-metrics`, `node-exporter` and kubelet, collected by Alloy |
| Logs | Python `logging` with `python-json-logger`, as JSON on stdout |

**Roles.** [Alloy](00003-collector.md) stays the collector. The Operator injects
libraries and does not run collectors. eBPF covers programs we did not write, and SDKs
explain what our own code did.

**Code.** Application code never configures the SDK, so it works whether the SDK is
injected or set up by hand.

**Logs.** Logs go to stdout, so they survive a crash or a collector outage. OTLP log
export is turned off in the injected SDK, so that no line arrives twice.

**Log contract.**

| Field | Meaning |
| --- | --- |
| `timestamp` | UTC, ISO 8601 |
| `level` | `debug`, `info`, `warning`, `error` or `critical` |
| `event` | Stable name, such as `booking_failed` |
| `service` | Program name, the same as OpenTelemetry's service name |
| `trace_id`, `span_id` | Lower-case hex, only during a trace |
| `exception` | Traceback, if any |

**Never log secrets or personal data**, since agents read telemetry.

**Logfire** is an optional convenience for Python, not the standard. It sends to Pydantic
by default, so it is used with `send_to_logfire=False`.

## Alternatives

| Option | For | Why not |
| --- | --- | --- |
| OpenTelemetry SDK built into each cluster image | Nothing extra to run, and works outside Kubernetes | Turning it on or upgrading means rebuilding each image, including third-party ones |
| eBPF only | No change to the programs | It covers programs we did not write, but does not explain what our own code did |
| OBI | Metrics and traces for many languages | The upstream project behind Beyla. Beyla is already built into Alloy |
| Logfire as the standard | Logs, metrics and traces | Sends to Pydantic by default, its platform is closed, and it covers few languages |
| Coroot | All four signals by eBPF, though traces can be incomplete | Brings its own storage and interface |
| Pixie | Keeps data in the cluster | Brings its own data store, and development has slowed sharply |
| Sentry, Datadog and New Relic SDKs | Many languages, and some profiling | Send to the vendor's service or agent |
| Elastic EDOT | Logs, metrics and traces over OTLP | OpenTelemetry packaged by Elastic. It adds little unless Elastic stores the data |
| OpenLLMetry | Made for language model calls | Covers only language model, vector database and agent framework calls |

## Consequences

- The Operator and `cert-manager` must be run and upgraded. With few programs, injection
  saves little work.
- One `Instrumentation` resource holds the endpoint and versions for all pods.
- Images that write custom spans keep `opentelemetry-api` compatible with the injected
  version.
- Traces and metrics are missing when a program runs outside the cluster without the SDK.
- Injection does not work for C, C++ or Rust. Go needs a privileged eBPF sidecar.
- Injected library versions can clash with an application's own packages.
- Beyla and eBPF profiling need elevated privileges.
