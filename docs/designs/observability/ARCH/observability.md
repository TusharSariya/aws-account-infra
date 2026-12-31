# Observability architecture

The planned design. **Nothing here is deployed yet.** The requirements are in the
[PRD](../PRD/observability.md), and the reasons for each choice are in the ADRs listed at
the end.

## Overview

```mermaid
flowchart LR
    subgraph sources["Every machine"]
        apps["App pods<br/>OpenTelemetry injected"]
        host["Container logs, host logs,<br/>metrics, eBPF"]
        alloy["Alloy"]
        apps --> alloy
        host --> alloy
    end

    devices["Network and power devices,<br/>Talos host services"]
    cp["Alloy receivers on the<br/>control plane node"]
    devices --> cp

    s3[("Amazon S3<br/>1 year")]

    subgraph w2["Worker 02 (sleeps)"]
        stores[("Loki, Prometheus,<br/>Tempo, Pyroscope<br/>30 days, 30 GB")]
        grafana["Grafana"]
        grafana --> stores
    end

    alloy -->|"logs, metrics, traces"| s3
    cp --> s3
    alloy -->|"buffered while asleep"| stores
    cp -->|"buffered while asleep"| stores

    user["Owner and agents<br/>over Tailscale or LAN"]
    gateway["Gateway on the<br/>control plane node"]
    user --> gateway
    gateway -->|"wakes, then forwards"| grafana
```

## What runs where

| Where | Parts | Stays on |
| --- | --- | --- |
| Control plane node | Alloy and its receivers, gateway | Yes |
| Worker 02 | Alloy, Loki, Prometheus, Tempo, Pyroscope, Grafana | No, sleeps when idle |
| Worker 01 and other machines | Alloy | As each machine does |
| Cluster-wide | OpenTelemetry Operator, `cert-manager`, `kube-state-metrics`, `node-exporter` | Placement not decided |
| Offsite | Amazon S3 | Yes |

Beyla is added through Alloy only for programs that cannot be injected.

## How data flows

### While worker 02 is awake

```mermaid
sequenceDiagram
    participant A as Alloy
    participant S as S3
    participant W as Stores on worker 02
    A->>S: batch, about every 5 minutes
    A->>W: send as data arrives
```

### While worker 02 sleeps

```mermaid
sequenceDiagram
    participant A as Alloy
    participant S as S3
    participant W as Stores on worker 02
    A->>S: keeps uploading
    A->>A: buffer on disk
    Note over W: asleep, sending does not wake it
    W-->>A: wakes for a query or other work
    A->>W: send the buffer
```

### A query

```mermaid
sequenceDiagram
    participant U as Owner or agent
    participant G as Gateway
    participant W as Grafana on worker 02
    U->>G: open page or call API
    alt worker 02 asleep
        G-->>U: waking, retry later
        G->>W: wake
        U->>G: retry
    end
    G->>W: forward
    W-->>U: results
```

Agents have read-only access and treat telemetry as untrusted data.

## Failure behaviour

| What fails | Effect |
| --- | --- |
| Worker 02 | No queries until it is back. Recent data is in S3 and in buffers. Profiles on it are lost |
| Control plane node | No gateway, and syslog, Talos and device data is not received |
| Any other machine | What it had not yet sent is lost if its disk is lost |
| Internet | S3 uploads wait. Local collection and queries continue |
| Whole site | Nothing is collected. Data already in S3 and on disks remains |

## Not designed yet

- **Alerting.** It is outside the PRD. It could not run on a sleeping server.
- **Querying S3,** for data older than 30 days.
- **Placement of the Operator.** Its webhook must answer when pods are created, so it
  should not depend on a sleeping server.
- **Agent access.** Where the Grafana MCP server runs.
- **Sizing.** Daily volume, buffer size and control plane load are unmeasured.

## Must be proven first

- Alloy's S3 output is experimental, and its disk queue is public preview.
- Alloy's default outputs drop data during a long sleep.
- The 30 GB cap has no size limit in Loki or Tempo.
- The Operator, Beyla and eBPF profiling are untested on Talos.

## Decisions

- [ADR 0001: where telemetry is stored](../ADR/00001-location.md)
- [ADR 0002: offsite storage](../ADR/00002-offsite-storage.md)
- [ADR 0003: collector](../ADR/00003-collector.md)
- [ADR 0004: storage and query software](../ADR/00004-query.md)
- [ADR 0005: instrumentation](../ADR/00005-instrumentation.md)
