# ADR 00008: Recovery

Status: Draft, proposed.

## Context

The whole setup must be rebuildable after complete failure, from the repository, backups
and stored secrets, starting with nothing running in the homelab
([PRD](../PRD/cicd.md) requirement 9). This ADR decides the approach that the other ADRs
have to respect. Detail is in the [recovery guide](../../../plans/homelab-recovery.md).

## Decision (proposed)

**A rebuild is the normal pipeline, run in order from a clean computer.** There is no
second set of recovery scripts.

**What is assumed to survive:** GitHub, AWS, Tailscale, Supabase, and the recovery set from
[ADR 00005](00005-secrets.md). Each is a single point of failure, so its account recovery
is written down and tested. A clone of the repository is kept elsewhere.

### What is kept off site

| Item | Where |
| --- | --- |
| Code | GitHub |
| OpenTofu state | S3, versioned |
| etcd | S3, encrypted, daily |
| Talos secrets | Bitwarden, as part of the recovery set |
| Container images | GitHub Container Registry |
| Application data | Each application's own backup; not covered here |

### Order

| Step | What | Run from | Decided in |
| --- | --- | --- | --- |
| 1 | Accounts and the recovery set | Clean computer | 00005 |
| 2 | AWS bootstrap, only if it was lost | Clean computer | 00001 |
| 3 | Router, Wi-Fi, addresses | By hand, from a checklist | Here |
| 4 | Laptop: Ubuntu, Tailscale, the virtual machine | Clean computer on the local network | 00002 |
| 5 | Talos, then **restore etcd** | Clean computer on the local network | 00002 |
| 6 | Workers: Proxmox, virtual machines, Talos | Hosted runners | 00003 |
| 7 | Cilium, the first secrets (by hand), then Argo CD, if not restored with etcd | Hosted runners | 00004, 00005 |
| 8 | Everything else | Argo CD | 00004 |
| 9 | Application data | Each application | Its owner |

### Restore etcd, or start fresh

| | Restore etcd | Fresh cluster from Git |
| --- | --- | --- |
| Brings back | Every object, secrets included | Only what is in Git and Parameter Store |
| Works when | The backup is good and the Talos secrets match | Always |
| Risk | Old objects refer to nodes and volumes that are gone | Anything not in Git is lost |

Restore etcd when only the control plane was lost. Start fresh when everything was lost.
The fresh path is also the test that Git really is complete.

### Smaller failures

| Failure | Response |
| --- | --- |
| A worker | Rebuild it from code; the other carries on |
| The control plane | Steps 4 and 5. Running pods may continue, but nothing can change |
| The cluster's runners | Use the `hosted-runners` label |
| Tailscale, or a host's network | By hand from the Mac, on the local network |
| GitHub Actions | The same commands, from the Mac |
| Argo CD | OpenTofu, from hosted runners, as in the first install |
| The pipeline's AWS role | The owner's AWS login, by hand |
| AWS | The homelab keeps running; no OpenTofu changes until it returns |

### Proving it

| Level | Test | How often |
| --- | --- | --- |
| 1 | Download and decrypt the newest etcd backup, and check it | Weekly, automatic |
| 2 | Restore etcd into a throwaway virtual machine | Every three months |
| 3 | Build a fresh cluster from Git, isolated from the real one | Twice a year |
| 4 | Rebuild one worker for real, worker 01 first | Once, then after large changes |

**A test copy must never reach production addresses, storage or Tailscale.** Nothing counts
as recoverable until its test has passed. A failed or late backup has to alert someone.

### Recovery targets (proposed)

The PRD sets what is required: a rebuild may take as long as it needs, and application data
is each application's job. The recovery epic's numbers (platform in 8 hours, applications
in 48, at most 24 hours of application data lost) are goals to measure against, not a
reason to block other work.

## Alternatives

| Option | Why not |
| --- | --- |
| A separate set of recovery scripts | A second thing to keep up to date |

## Consequences

- Any manual step missing from code or a checklist is a defect in the design.
- Every other ADR has to say how its layer starts from nothing.
