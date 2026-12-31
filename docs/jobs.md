# How jobs run

How work gets started on the homelab, and what decides where and when it runs. Checked against
the running cluster on 2026-12-24.

```mermaid
flowchart LR
  gateways["App gateways"] --> kueue["Kueue"]
  ci["GitHub CI"] --> kueue
  background["Background jobs"] --> kueue
  argo["Argo Workflows"] --> kueue
  kueue --> w2["Worker 02<br/>first choice"]
  kueue --> w1["Worker 01<br/>overflow"]
  services["Persistent services"] --> w2
```

## Ways work starts

| Way in | What starts it | Queue priority |
| --- | --- | --- |
| **App gateways** | Someone opens Chat or Gemini | High |
| **GitHub CI** | A push, a pull request or a manual run | Normal |
| **Background jobs** | A check every minute for Gemini images to compress or sync | Normal |
| **Argo Workflows** | A manual run | Normal |
| **Persistent services** | Always meant to be running | Not queued |

- **App gateways** run on the control plane, so they answer while the workers sleep. They hold
  the request until the app is ready.
- **GitHub CI** gets a temporary runner for each job, deleted afterwards. Some jobs that change
  the cluster itself run on GitHub's machines instead.
- **Argo Workflows** has only test jobs, with their schedule turned off, and the controls for the
  local AI model, which skip the queue. It is separate from Argo CD, which deploys apps and does
  not run jobs.
- **Persistent services** are PostgreSQL, Nexus and the logs. They are pinned to worker 02 and
  run whenever it is awake.

## What the queue does

1. Work arrives with the CPU, memory and disk it needs.
2. Kueue orders it by priority, then by age.
3. Kueue picks a worker with room, trying worker 02 first.
4. If that worker is asleep, the work waits while the power coordinator wakes it.
5. The work runs. The worker sleeps again once it is idle.

Running work is never stopped to make room. Part of each worker is kept free for Chat and Gemini,
so they rarely have to wait.

## Read more

- [Queue setup](homelab-kueue.md)
- [Sleep, wake and power](runbooks/automatic-server-power.md)
- [Background job checker](runbooks/gemini-backlog-dispatcher.md)
