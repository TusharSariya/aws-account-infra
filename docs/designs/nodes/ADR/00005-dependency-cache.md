# ADR 00005: The dependency cache on worker 02

Status: Draft. Only Nexus, the disk size and the five rules are accepted by the owner.
The rest is proposed.

## Context

Builds download the same packages, images and files again and again. Worker 02 hosts
on-device services ([ADR 00002](00002-workers.md)), and one of them can keep copies, so
builds do not fetch them from the internet each time.

## Decision

**Nexus is the one dependency cache, on worker 02.** It caches Python, npm, Go and
Ubuntu/Debian packages, container images, GitHub downloads and image build layers.

Why: one service covers every type.

**Rules.**

1. **Everything in it can be deleted.** It never holds the only copy of anything, so it is
   not backed up.
2. **Builds work without it.** They download from the internet instead, only slower.
3. **It never wakes worker 02 by itself.**
4. **Release images never live here.** They go to the real registry.
5. **Pull requests cannot change what `main` builds from.** They may read the cache that
   `main` wrote, but not write to it.

**Enforcing rule 5 (proposed).** Only builds of `main` get the write password. Pull
requests only read, so they lose their own cache between runs. If that is too slow, they
get a second, separate cache with its own password.

**What may go in it (proposed, except where it repeats a rule).**

| What it is | Allowed |
| --- | --- |
| A copy of something public that can be downloaded again | Yes |
| Build layers or packed dependencies that a build can make again | Yes |
| A release, or anything something else needs in order to run | No. Use the real registry |
| Data from an application, or a secret | No |

**Size.** Only the disk size is accepted.

| Resource | Size | Change it when (proposed) |
| --- | --- | --- |
| Disk for cached files | **150 GiB** | 120 GiB is used after cleanup |
| Memory (proposed) | 8 GiB, plus 2 GiB for its database, for now | Measured during a busy CI day. Likely 6 GiB plus 1 GiB |
| Cores (proposed) | 2 | Builds wait for the cache |

**Upkeep (proposed).**

- Build layers not used for 14 days are deleted.
- Nexus has its own small PostgreSQL, separate from the
  [shared one](00004-database.md), so the cache can be deleted and rebuilt without
  touching application data.
- An alert is sent at 80,000 requests in a day. The free version of Nexus stops adding new
  items above 100,000 requests a day or 40,000 items in total.

**Talos does not download images through the cache, for now (proposed).** The machines
already keep the images they have used, and the cache sleeps with worker 02. Talos falls
back to the original registry, so this can be added later. It could help worker 01 and
avoid Docker Hub's limit.

## Alternatives

| Option | For | Why not |
| --- | --- | --- |
| One small tool per type: Verdaccio, devpi, Athens, zot | Each is light and simple | Four or more things to run, and none covers Ubuntu packages |
| zot or Harbor | Good for container images | Images only. zot is the choice if only images are ever needed |
| Pulp | Open source, with no usage limits found | No Go support found, and more setup |
| Artifact Keeper | Aims to replace Nexus, with many formats | Newer, and needs a search server. Look again if Nexus's limits become a problem |
| Spegel | Machines share images they already have | Images only, and little gain with two workers |
| GitHub's cache | Nothing to run | Downloaded over the internet every time. Used for builds that do not run at home |
| No cache | Simplest | Slower builds, and Docker Hub allows 100 downloads per 6 hours without an account |

## Consequences

- The cache speeds up builds. It does not make containers start faster.
- When worker 02 sleeps or breaks, or Nexus is stopped, a build of each type still
  finishes, only slower.
- If Nexus breaks badly, it is deleted and rebuilt empty.
- Its disk cannot be grown in place. A larger one is created new and fills itself again,
  because nothing has to be moved.
- Nexus is heavy and its free version has limits. With its database it reserves about half
  of the memory reserved on worker 02.
