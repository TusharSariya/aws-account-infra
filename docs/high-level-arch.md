# High-level architecture

How the homelab fits together: one always-on control plane, two servers that sleep
when idle, and the outside services they depend on.

Checked against the live cluster and AWS account on 2026-12-24. For exact addresses see
the [network inventory](homelab-network-inventory.md).

## The whole system

```mermaid
flowchart TB
  you["You<br/>Mac or phone"]
  ts["Tailscale<br/>private network"]

  subgraph home["Home"]
    subgraph laptop["Ubuntu laptop, always on"]
      cp["Control plane VM, talos-cp-01<br/>Kubernetes API, Kueue, Argo CD,<br/>app gateways, monitoring,<br/>power coordinator"]
    end
    w2["Worker 02, sleeps when idle<br/>Main server<br/>AI Chat, Gemini Studio, Nexus"]
    w1["Worker 01, sleeps when idle<br/>Overflow server<br/>Batch jobs, temporary files"]
  end

  subgraph outside["Outside services"]
    supabase["Supabase<br/>chats and records"]
    aws["AWS<br/>files, backups,<br/>small scheduled apps"]
    mega["MEGA<br/>Studio pictures"]
    ai["AI providers<br/>Google Vertex AI, DeepSeek"]
    gh["GitHub<br/>code, CI, app images"]
  end

  you --> ts --> cp
  cp -- "wakes, sleeps, sends work" --> w2
  cp -- "wakes, sleeps, sends work" --> w1
  w2 --> supabase
  w2 --> aws
  w2 --> mega
  w2 --> ai
  cp -- "Studio backup" --> aws
  gh -- "deploys" --> cp
  gh -- "deploys" --> aws
```

The main idea: **the laptop makes decisions, the workers do the heavy work, and important
app data lives outside the house.** The workers can then be off most of the time.

## The machines

| Machine | Power | Job |
| --- | --- | --- |
| **Ubuntu laptop** | Always on | Hosts one virtual machine, `talos-cp-01`, which is the Kubernetes control plane |
| **Worker 02** (`talos-worker-02`) | Sleeps when idle | Main server and the first one woken. Runs AI Chat, Gemini Studio and Nexus, a package cache for CI |
| **Worker 01** (`talos-worker-01`) | Sleeps when idle | Overflow for batch jobs, with temporary storage only. Its old data is kept untouched for rollback. One disk in its RAID array has failed ([#419](https://github.com/TusharSariya/aws-account-infra/issues/419)) |
| **Desktop with a GPU** (`ubuntu-gpu-01`) | Manual | Joined to the cluster but normally offline. No current app needs it |

Each worker is a virtual machine on its own IBM server running Proxmox. The control plane
and both workers run Talos, a minimal operating system made only for Kubernetes.

> **Confusing names:** older code and settings call worker 01 `primary` and worker 02
> `secondary`. Those names came first. Worker 02 is the main server today.

### What runs on the control plane

| Part | What it does |
| --- | --- |
| Kubernetes API and etcd | Records what should be running, and where |
| App gateways | Receive your requests for Chat and Studio, and ask for a wake if the app is asleep |
| Power coordinator | Turns the workers on and off, and picks which one hosts each app |
| Kueue | Decides which work gets server capacity. Interactive apps go ahead of batch jobs, and running work is not interrupted |
| Argo CD | Deploys AI Chat and Gemini Studio from one reviewed Git version, when the release workflow tells it to |
| Runner controller (ARC) | Starts temporary GitHub Actions runners on the workers |
| Argo Workflows | Runs multi-step batch jobs |
| Prometheus, Grafana, Alertmanager | Metrics, dashboards and alerts. Alerts are not sent anywhere yet |
| Studio backup | Makes encrypted copies of the Studio database |

## Outside services

| Service | Used for | If it is unavailable |
| --- | --- | --- |
| **Tailscale** | Private access to every app. Nothing at home is open to the public internet | Apps keep running, but you can't reach them at their normal addresses |
| **Supabase** | PostgreSQL for AI Chat and Gemini Studio, in separate schemas. A second project is the sandbox | Chat and Studio can't work |
| **AWS S3** | Chat uploads, active Studio files, picture originals, encrypted backups, OpenTofu state | Uploads, new pictures and backups fail |
| **MEGA** | Compressed (JPEG XL) copies of Studio pictures, used to make gallery previews | Pictures without a saved preview may not load |
| **Google Vertex AI** | Studio's chat and image generation | Studio can't generate |
| **DeepSeek** | AI Chat's models. Others are listed in the config, but DeepSeek is the only provider with a key set | AI Chat can't answer |
| **GitHub** | Code, pull requests, CI, and the private app images (GHCR) | No deployments. Running apps continue |
| **Public image registries** | Third-party software such as Grafana and Open WebUI | New downloads fail. Running apps continue |

The workers sign in to AWS with short-lived credentials issued against certificates (IAM
Roles Anywhere). Studio signs in to Google with its Kubernetes identity, and GitHub signs
in to AWS with its own. None of these uses a stored cloud access key.

### Apps that run only in AWS

These are small scheduled Lambda functions in `us-east-1`. They don't depend on the homelab.

- **Calendars:** swimming, Paul Reynolds swimming, YMCA yoga, squash, iRacing and Zwift.
- **Court booker:** makes a weekly court booking and publishes a calendar of bookings.
- **Technology digest:** collects articles and emails a summary.

The account also has CloudTrail, GuardDuty, budgets and cost alerts.

## Where data lives

| Data | Main copy | Backup |
| --- | --- | --- |
| Studio chats, library and favorites | Supabase, `gemini` schema | Encrypted copy in S3, at most every 12 hours when something changed |
| Studio pictures | Originals in S3, compressed copies in MEGA | The two services hold separate copies |
| AI Chat conversations and settings | Supabase, `chat` schema | **No automatic backup yet** |
| AI Chat uploads | S3 | Older versions kept for 30 days |
| Cluster state (etcd) | Laptop | Encrypted copy in S3 every day |
| Local PostgreSQL (`apps-db`), ready for future apps but unused today | Worker 02 | Copy in S3 every day |
| Package cache (Nexus) and logs (Loki) | Worker 02 | None. Both can be lost without losing app data |
| Metrics and dashboards | Laptop | None |

## What happens when you open a sleeping app

```mermaid
sequenceDiagram
  actor You
  participant G as Gateway (laptop)
  participant C as Power coordinator (laptop)
  participant W as Worker 02
  participant D as Supabase and S3

  You->>G: Open Studio or Chat
  G-->>You: "Starting up", page retries
  G->>C: Demand for this app
  C->>W: Restore outlet power if cut, then switch on
  W->>C: Server and Kubernetes ready
  C->>W: Start the app
  W->>D: Load data
  You->>G: Page retries
  G->>W: Pass the request through
  W-->>You: App opens
```

After 30 minutes with no activity, the coordinator stops the apps, shuts down Talos and then
the server. After another hour confirmed off, it cuts power at the smart plug. Active work
of any kind prevents sleep.

If you save or upload something while the app is asleep, that request is rejected, not queued.
Try it again once the app is up.

## How changes get deployed

```mermaid
flowchart LR
  pr["Pull request"] --> checks["Checks and plan"]
  checks -- "'apply' label" --> release["Release workflow"]
  release --> tofu["OpenTofu"] --> infra["AWS, Supabase, Talos,<br/>worker 01's VM, cluster services"]
  release --> argo["Argo CD"] --> apps["AI Chat and Gemini Studio"]
  release -- "after it succeeds" --> merge["Merge to main"]
```

- **OpenTofu** manages infrastructure. [`deploy-units.json`](../deploy-units.json) lists the
  parts and which ones CI applies.
- **Helm charts** in [`charts/`](../charts) describe what runs in Kubernetes.
- **Applied separately:** control-plane services use their own protected workflow after the
  merge. Worker 02's VM and the Google Cloud setup are applied by hand.
- **Big Studio changes**, such as a new version, use a protected workflow that closes Studio briefly.
- **Most CI runs on the workers.** Jobs that could disrupt the cluster run outside it, and
  currently use GitHub's own runners.
- **Studio's code** is in its own private repository. This one pins the version to run.

## Known weak points

- **One control plane.** If the laptop fails, apps can't be reached, woken or managed until it
  is recovered. App data in Supabase, S3 and MEGA is not affected.
- **Worker 01 taking over from worker 02 is unproven.** Chat and Studio data is reachable from
  either worker, but a real failover has not been tested. Nexus, Loki and `apps-db` exist only
  on worker 02.
- **AI Chat has no automatic backup.**
- **The internet connection is required.** Chat and Studio both need Supabase and their AI
  provider.

## Read more

| Topic | Document |
| --- | --- |
| Sleep, wake and power | [automatic-server-power.md](runbooks/automatic-server-power.md) |
| Queueing and priorities | [homelab-kueue.md](homelab-kueue.md) |
| Gemini Studio | [gemini-studio.md](runbooks/gemini-studio.md), [storage decision](plans/gemini-durable-storage.md) |
| Control plane | [main-control-plane.md](runbooks/main-control-plane.md) |
| Backups in AWS | [homelab-recovery](../live/aws/staging/workloads/homelab-recovery/README.md) |
| Open work | [#441 Studio](https://github.com/TusharSariya/aws-account-infra/issues/441), [#376 AI Chat](https://github.com/TusharSariya/aws-account-infra/issues/376), [#468 worker roles](https://github.com/TusharSariya/aws-account-infra/issues/468), [#427 full recovery](https://github.com/TusharSariya/aws-account-infra/issues/427) |

[`architecture.md`](architecture.md) describes the retired Ubuntu setup and is kept only as history.
