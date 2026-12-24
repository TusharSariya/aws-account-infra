# High-level architecture

An always-on control plane, two workers that sleep when idle, and a few outside services.

## The whole system

```mermaid
flowchart LR
  client["Client"] --> ts["Tailscale"] --> cp["Control plane"]
  cp --> w2["Worker 02<br/>database and persistent disk"]
  cp --> w1["Worker 01<br/>no database or persistent disk"]

  subgraph outside["Outside services"]
    gh["GitHub"]
    supabase["Supabase"]
    aws["AWS"]
    gcp["GCP"]
    mega["MEGA"]
  end

  w2 --> outside
  w1 --> outside
```

The control plane makes decisions and the workers do the heavy work.

## The machines

| Machine | Power | Database | Persistent disk | Role |
| --- | --- | --- | --- | --- |
| **Control plane** | Always on | No | Small, for its own state | Receives requests, schedules work, and wakes or sleeps the workers |
| **Worker 02** | Sleeps when idle | PostgreSQL | Yes | Main worker. Runs anything that needs a local database or disk |
| **Worker 01** | Sleeps when idle | No | No, temporary files only | Overflow. Runs work that keeps nothing on the server |

The control plane is a virtual machine on a laptop. Each worker is a virtual machine on its
own server. All three run Talos and form one Kubernetes cluster.

## Outside services

| Service | Used for |
| --- | --- |
| **Tailscale** | Private access. Nothing at home is open to the public internet |
| **GitHub** | Code, CI and container images |
| **Supabase** | Hosted PostgreSQL |
| **AWS** | File storage, backups, infrastructure state and scheduled functions |
| **GCP** | AI models |
| **MEGA** | Extra file storage |

## Where data lives

- **Needs to work from either worker:** keep it in Supabase, AWS or MEGA.
- **Needs a local database or disk:** keep it on worker 02. It's only available while worker 02 is on.
- **Temporary:** either worker. Expect to lose it.

## Waking a worker

```mermaid
sequenceDiagram
  participant Client
  participant CP as Control plane
  participant W as Worker

  Client->>CP: Request
  CP-->>Client: Starting up, try again
  CP->>W: Power on and start the workload
  W-->>CP: Ready
  Client->>CP: Retry
  CP->>W: Pass the request through
  W-->>Client: Response
```

An idle worker is shut down. Running work prevents sleep.

## How changes get deployed

```mermaid
flowchart LR
  pr["Pull request"] --> checks["Checks and plan"] --> release["Release"] --> merge["Merge to main"]
  release --> tofu["OpenTofu<br/>infrastructure"]
  release --> argo["Argo CD<br/>cluster workloads"]
```

## Known weak points

- **One control plane.** If it fails, nothing at home can be reached, woken or managed until
  it's recovered.
- **Worker 02 holds the only local database and persistent disk.** Work that needs them can't
  move to worker 01.
- **The internet connection is required** to reach the outside services.

## Read more

- [Network inventory](homelab-network-inventory.md)
- [Control plane](runbooks/main-control-plane.md)
- [Sleep, wake and power](runbooks/automatic-server-power.md)
- [Queueing and priorities](homelab-kueue.md)
- [Who owns which part of the code](runbooks/main-cluster-iac.md)
- [Recovery plan](plans/homelab-recovery.md)
