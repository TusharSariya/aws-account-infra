# ADR 00001: What may run on the control plane node

Status: Accepted 2026-12-30.

## Context

The control plane node is always on, small, and the only one of its kind. The workers
are large and sleep when idle. If the control plane node runs out of memory or breaks,
the whole cluster stops.

So the question for anything new is: **can I place this on the control plane node?**
This record answers it by category, not by naming each program.

## Decision

**The control plane node holds what the cluster needs to run, and what has to work while
every worker is asleep. Everything else goes on a worker.**

### Can I place this here?

Answer in order. Stop at the first "no".

| # | Question | If no |
| --- | --- | --- |
| 1 | Must it work while every worker is asleep? | Worker |
| 2 | Does it belong to an allowed category below? | Worker, or ask the owner to add a category |
| 3 | Is this the smallest part that has to be here? | Split it: the small part here, the rest on a worker |
| 4 | Is it our own or a trusted program, and never runs code from outside? | Worker |
| 5 | Does it state its memory request and limit, and does the node keep at least 256 MiB unreserved with it? | Worker, or make room first |

Five times yes means yes. **When in doubt, use a worker.**

### Allowed categories

| Category | What it does | Kind of thing |
| --- | --- | --- |
| **Runs the cluster** | Kubernetes cannot work without it | API, cluster state, scheduling, DNS, cluster network |
| **Wakes the workers** | Notices that work has arrived and starts a worker | Gateways in front of apps, job and queue listeners, schedulers, power control |
| **Lets us in** | Reaches the cluster from outside | Remote access, network routes |
| **Repairs the cluster** | Puts things back as they should be | Deployment controller, checks that pods need in order to start |
| **Notices trouble** | Tells the owner that something is wrong | Health checks, alerts |
| **Cannot wait for a worker** | Would lose data if it waited, and is not worth waking a worker for | Small receivers and buffers, light scheduled copies |

### Never here

- Applications and their databases
- Dashboards and other pages that people look at
- Builds, CI jobs, tests and model inference
- Heavy searches, or storing large amounts of data
- Code from outside, such as pull requests
- Anything placed here only because a worker is asleep or full

### The usual pattern: split it

Most things that seem to need this node only need a small part of it here:

```mermaid
flowchart LR
    U[Request, job or schedule] --> S[Small always-on part]
    S -- wakes --> W[Worker]
    W --> R[The real work]
```

The small part listens, wakes a worker and passes the work on. It does no work itself.
Only real use wakes a worker. Health checks, collectors and dashboards must not.

### Adding something

- The node stays closed to ordinary pods. Each exception is explicit in its manifest,
  with a comment that names its category.
- A new category changes this record, and needs the owner's approval.
- If something here no longer passes the questions, it moves to a worker.

## Candidates

| Option | For | Against | Verdict |
| --- | --- | --- | --- |
| **Categories and a test** | Answers new cases; keeps the node small | Needs some judgement | **Use** |
| A list of allowed programs | Exact | Out of date with every change; says nothing about new cases | Exclude |
| Only Kubernetes itself | Safest | Nothing could wake a worker, repair the cluster or raise an alert | Exclude |
| Anything that fits | No decisions to make | Fills the node until the cluster is at risk | Exclude |

## Consequences

- Apps and dashboards can take several minutes to open, because a worker has to wake.
- If the workers are broken, dashboards are not available. Alerts still are.
- What runs here now has to be checked against this record once.
