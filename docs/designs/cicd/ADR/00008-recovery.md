# ADR 00008: Recovery

Status: Draft, proposed. Written 2026-12-28. Related: epic #427.

## Context

The PRD asks for a rebuild from complete failure. Epic #427 already plans this work in
detail, and the [recovery guide](../../../plans/homelab-recovery.md) says plainly that
a full recovery has never been rehearsed. This ADR does not repeat them. It decides
the approach that the other ADRs have to respect.

## Decision (proposed)

**A rebuild is the normal pipeline, run in order from a clean computer.** There is no
second set of recovery scripts to keep up to date.

### What is assumed to survive

GitHub, AWS, Tailscale, Supabase, and the recovery set from
[ADR 00005](00005-secrets.md). Each is a single point of failure, so its account
recovery is written down and tested. A clone of the repository is kept elsewhere.

### What is kept off site

| Item | Where | Today |
| --- | --- | --- |
| Code | GitHub | Yes |
| OpenTofu state | S3, versioned | All but worker 02 and the bootstrap |
| etcd | S3, encrypted, daily | Yes; the last four daily runs succeeded |
| Talos secrets | Bitwarden, as part of the recovery set | In an encrypted archive from September; not yet in Bitwarden as far as we know |
| Container images | GitHub Container Registry | To check for every image |
| Application data | Each application's own backup | Varies; not covered here |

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

Restore etcd when only the control plane was lost. Start fresh when everything was
lost. The fresh path is also the test that Git really is complete.

### Smaller failures

| Failure | Response |
| --- | --- |
| A worker | Rebuild it from code; the other carries on |
| The control plane | Steps 4 and 5. Running pods may continue, but nothing can change |
| The cluster's runners | `hosted-runners` label |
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

A test copy must never reach production addresses, storage or Tailscale. Nothing
counts as recoverable until its test has passed.

## Consequences

- Any manual step missing from code or a checklist is a defect in the design.
- Every other ADR has to say how its layer starts from nothing.
- Worker 02's state moves to S3 first, since it is the clearest gap.
- A failed or late backup has to alert someone. Today no alert leaves the cluster.

## Conflicts to settle

| Topic | PRD | Epic #427 |
| --- | --- | --- |
| Time | As long as it needs | Platform in 8 hours, applications in 48 |
| Application data | Each application's job | Included, at most 24 hours lost |

Proposed: the PRD sets what is required, and the epic's numbers become goals to
measure against, not a reason to block other work.
