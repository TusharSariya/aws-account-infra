# ADR 0005: Instrumentation stack

- **Status:** Accepted
- **Date:** 2026-12-26
- **Requirements:** [PRD](../PRD/observability.md)
- **Depends on:** [ADR 0003](00003-collector.md) (Alloy) and [ADR 0004](00004-query.md)
  (Loki, Prometheus, Tempo, Pyroscope, Grafana)

## Context

This record chooses how programs and the cluster produce logs, metrics, traces and
profiles, on an on-premises Kubernetes cluster running Talos and Cilium. Python comes
first and other languages will follow. AWS Lambda is outside this record.

## Requirements

- Sends to our own collector, with no vendor account.
- Covers as many signals and languages as possible without lock-in.
- Works on self-hosted Kubernetes and on Talos.
- Actively developed and widely used.

## Kinds of tool

| Kind | What it does | Examples |
| --- | --- | --- |
| SDK | Runs inside the program | OpenTelemetry, Logfire, vendor agents |
| Injector | Adds an SDK to pods without code changes | OpenTelemetry Operator |
| eBPF agent | Watches programs from the kernel | Beyla, OBI, Coroot, Pixie |

They can be combined. Collection (Alloy) and storage are decided in ADRs 0003 and 0004.

## Coverage

From official documentation on 2026-12-26. Nothing has been run. "Yes" means the tool
itself collects that signal from applications. A "No" for profiles, and for several
other cells, means the documentation shows no such feature.

| Candidate | Logs | Metrics | Traces | Profiles | Languages |
| --- | --- | --- | --- | --- | --- |
| [OpenTelemetry SDKs](https://opentelemetry.io/docs/languages/python/) | Yes | Yes | Yes | No | Many, one standard |
| [OpenTelemetry Operator](https://opentelemetry.io/docs/platforms/kubernetes/operator/) | Partial (1) | Partial (1) | Partial (1) | No | Several |
| [Beyla](https://grafana.com/docs/beyla/latest/) | No (2) | Yes | Yes | No | Many |
| [OBI](https://opentelemetry.io/docs/zero-code/obi/) | No (2) | Yes | Yes | No | Many |
| [Logfire](https://pydantic.dev/docs/logfire/) | Yes | Yes | Yes | No | Python, TypeScript, Rust |
| [Coroot](https://docs.coroot.com/) | Yes | Yes | Partial (3) | Yes | Any, by eBPF |
| [Pixie](https://docs.px.dev/about-pixie/data-sources/) | Partial (4) | Partial (5) | Partial (6) | Partial (7) | Varies by signal |
| [Sentry SDK](https://docs.sentry.io/platforms/python/) | Yes | Yes | Yes | Yes | Many, a package each |
| [Datadog ddtrace](https://docs.datadoghq.com/tracing/trace_collection/dd_libraries/python/) | No (8) | Partial (9) | Yes | Yes | Many, a package each |
| [Elastic EDOT](https://www.elastic.co/docs/reference/opentelemetry/edot-sdks/python) | Yes | Yes | Yes | No | Many, a package each |
| [New Relic](https://docs.newrelic.com/docs/apm/agents/python-agent/getting-started/introduction-new-relic-python/) | [Yes](https://docs.newrelic.com/docs/logs/logs-context/configure-logs-context-python/) | Yes | Yes | Partial (10) | Many, a package each |
| [OpenLLMetry](https://www.traceloop.com/docs/openllmetry) | No | No | Partial (11) | No | Python and others |

What is partial, or needs explaining:

1. **Operator:** collects nothing itself. It injects OpenTelemetry libraries, so you get
   whatever the injected library for that language covers.
2. **Beyla and OBI logs:** they add trace IDs to your log lines but do not collect them.
3. **Coroot traces:** eBPF sees outgoing calls for some protocols, so traces can be
   incomplete. Full traces need OpenTelemetry SDKs.
4. **Pixie logs:** no application log collection, only logging you set up for Go code.
5. **Pixie metrics:** pod CPU, memory, disk and network, and Java memory. No custom
   application metrics.
6. **Pixie traces:** requests in a fixed list of protocols, such as HTTP, DNS and SQL.
7. **Pixie profiles:** CPU only, for compiled languages and possibly Java. Not Python.
8. **Datadog logs:** the library adds trace IDs; the separate Datadog Agent ships logs.
9. **Datadog metrics:** Python runtime metrics are in preview and must be switched on.
10. **New Relic profiles:** an on-demand thread profiler, not continuous.
11. **OpenLLMetry traces:** language model, vector database and agent framework calls.
    Your other code needs annotations.

The vendor rows were checked for Python. Support in other languages is from general
knowledge. Elastic's older APM agent was not assessed; EDOT is its OpenTelemetry-based
library.

## Compatibility

| Candidate | Sends to our Alloy | Kubernetes | Notes |
| --- | --- | --- | --- |
| OpenTelemetry SDKs | Yes, OTLP | Any | Python 3.10 or later |
| OpenTelemetry Operator | Yes | Helm, needs cert-manager | Injection per language |
| Beyla | Yes, built into Alloy as `beyla.ebpf` | DaemonSet or sidecar | Linux 5.8 with BTF, elevated privileges. Talos and Cilium not stated |
| OBI | Yes, OTLP | Container | Elevated privileges |
| Logfire | Yes, with `send_to_logfire=False` | Any | Sends to Pydantic by default |
| Coroot | No | Yes | Brings its own storage and interface |
| Pixie | Partial | Yes | Keeps data in the cluster; can export over OTLP with scripts (general knowledge) |
| OpenLLMetry | Yes, OTLP | Any | For language model calls only |
| [Elastic EDOT](https://www.elastic.co/docs/reference/opentelemetry/edot-sdks/python/setup) | Yes, OTLP | Any | Standard OpenTelemetry settings |
| Sentry, Datadog, New Relic | No | Varies | Send to their vendor's service or agent |

## Popularity and development

From the GitHub and PyPI statistics APIs on 2026-12-26. Commits are over the previous 90
days. Downloads are PyPI's last month, and include automated installs and dependencies.

| Project | Stars | Commits | Latest release | Downloads | Licence |
| --- | --- | --- | --- | --- | --- |
| OpenTelemetry Python | 2.8k | 216 | 2026-12-17 | 355 million | Apache-2.0 |
| OpenTelemetry Operator | 1.8k | 282 | 2026-12-03 | n/a | Apache-2.0 |
| OBI | 0.7k | 673 | 2026-12-11 (1.0.1) | n/a | Apache-2.0 |
| Beyla | 2.2k | 325 | 2026-12-02 | n/a | Apache-2.0 |
| Logfire | 4.6k | 377 | 2026-12-19 | 19 million | MIT (SDK; platform closed) |
| Coroot | 8.1k | 136 | 2026-12-21 | n/a | Apache-2.0 |
| Pixie | 6.6k | 7 | 2025-01-24 | n/a | Apache-2.0 |
| Sentry Python | 2.2k | 492 | 2026-12-10 | 149 million | MIT |
| ddtrace | 0.7k | 1,285 | 2026-12-18 | 43 million | Apache-2.0 and BSD |
| Elastic APM Python (older agent) | 0.4k | 39 | 2026-11-16 | 1.5 million | BSD-3-Clause |
| New Relic Python | 0.2k | 121 | 2026-12-18 | Not fetched | Apache-2.0 |
| OpenLLMetry | 7.6k | 87 | 2026-12-22 | Not fetched | Apache-2.0 |

- Stars show interest, not production use. Coroot and Pixie have many; OpenTelemetry is
  spread over many repositories.
- Pixie has slowed sharply.
- Odigos was also meant to be compared, but its repository was not found.

## What suits an on-premises cluster

- **Keep data at home.** Prefer tools that send to our own collector with no account.
- **Use an open standard.** OTLP lets stores and collectors change without touching
  programs.
- **Mix code and eBPF.** eBPF covers programs we did not write; SDKs explain what our own
  code did.
- **Avoid a second stack.** Coroot and Pixie bring their own storage, which would
  duplicate ADR 0004.
- **Cover the cluster too.** `kube-state-metrics`, `node-exporter` and kubelet metrics are
  needed whatever instruments the programs. Cilium's Hubble may give network flows.

## OpenTelemetry by hand or through the Operator

These are not two standards. Both run the same OpenTelemetry SDK inside the program. They
differ in who puts it there.

| Topic | SDK in the image | OpenTelemetry Operator |
| --- | --- | --- |
| Where the libraries come from | Built into each image | Added to the pod when it starts |
| Turning it on | Change and rebuild the image | A pod annotation |
| Upgrading | Rebuild each image | Change one resource, restart pods |
| Third-party images | Needs a rebuild | Works for supported languages |
| Outside Kubernetes | Works | Does not work |
| Extra things to run | None | The Operator and `cert-manager` |
| Application code | Same | Same |

```text
pod created ──> Operator webhook adds an init container with the libraries
            ──> libraries are copied to a shared volume
            ──> environment variables make the runtime load them at startup
```

Injection does not work for C, C++ or Rust programs, and Go needs a privileged eBPF
sidecar. Library versions can clash with an application's own packages. These details are
from general knowledge and are untested here.

## Decision

Use **OpenTelemetry, injected by the OpenTelemetry Operator**.

The principle is that images hold what is specific to the application, and the platform
supplies what is the same for every application. The Operator is chosen for that, although
with few programs it saves little work today.

| Need | Use |
| --- | --- |
| Our own programs in the cluster | OpenTelemetry, injected by the Operator |
| Custom spans and metrics | `opentelemetry-api` in the application code |
| Programs outside the cluster | The OpenTelemetry SDK, set up by hand |
| Programs that cannot be injected | Beyla, through Alloy |
| Profiles | eBPF profiling in Alloy; the Pyroscope SDK where that is not enough |
| Cluster state and nodes | `kube-state-metrics`, `node-exporter`, kubelet, collected by Alloy |
| Logs | Python `logging` with `python-json-logger`, as JSON on stdout |

- Alloy stays the collector. The Operator is used for injection, not to run collectors.
- Application code never configures the SDK, so it works with either way of supplying it.
- Logs go to stdout so they survive a crash or a collector outage. Turn off OTLP log
  export in the injected SDK, or each line arrives twice.
- Logfire is an optional convenience for Python, not the standard.

## Consequences

- Two more things to run and upgrade: the Operator and `cert-manager`.
- One `Instrumentation` resource holds the endpoint and versions for all pods.
- Images that write custom spans must keep `opentelemetry-api` compatible with the
  injected version.
- Traces and metrics are missing when a program runs outside the cluster without the SDK.

## Output contract for logs

| Field | Meaning |
| --- | --- |
| `timestamp` | UTC, ISO 8601 |
| `level` | `debug`, `info`, `warning`, `error` or `critical` |
| `event` | Stable name, such as `booking_failed` |
| `service` | Program name, the same as OpenTelemetry's service name |
| `trace_id`, `span_id` | Lower-case hex, only during a trace |
| `exception` | Traceback, if any |

Never log secrets or personal data, since agents read telemetry.

## To check before rollout

1. The Operator and `cert-manager` run on the Talos cluster.
2. An annotated Python 3.14 pod sends metrics and traces to Alloy.
3. Its stdout logs carry the trace ID under the contract's field names, and no log
   arrives twice.
4. Beyla runs on a Talos node with Cilium.
5. eBPF profiling works on a Talos worker.
