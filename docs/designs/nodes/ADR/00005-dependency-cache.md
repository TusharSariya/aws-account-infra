# ADR 00005: The dependency cache on worker 02

Status: Draft. Nexus, the disk size and the five rules accepted by the owner on
2026-12-30. Nothing here is applied yet.

## Context

Worker 02 hosts on-device services ([ADR 00002](00002-workers.md)). One of them keeps
copies of what builds download, so they do not fetch it from the internet each time.

Nexus already does this for Python, npm, Go and Ubuntu/Debian packages, container images,
GitHub downloads and image build layers. It speeds up **builds**. It does not make
containers start faster, because the Talos machines do not download images through it.

## Decision

**Keep Nexus as the one dependency cache, on worker 02. Everything in it can be deleted.**

### Rules

1. **Everything in it can be deleted.** It never holds the only copy of anything, so it is
   not backed up.
2. **Builds work without it.** They download from the internet instead, only slower.
3. **It never wakes worker 02 by itself.**
4. **Release images never live here.** They go to the real registry.
5. **Pull requests cannot change what `main` builds from.** They may read the cache that
   `main` wrote, but not write to it.

### Can I put this in the cache?

| What it is | Answer |
| --- | --- |
| A copy of something public that can be downloaded again | Yes |
| Build layers or packed dependencies that a build can make again | Yes |
| A release, or anything something else needs in order to run | No. Use the real registry |
| Data from an application, or a secret | No |

### Size

| | Today | Decided | Change it when |
| --- | --- | --- | --- |
| Disk for cached files | 48 GiB, 80% used | **150 GiB** | 120 GiB is used after cleanup |
| Memory | 8 GiB, plus 2 GiB for its database | **Keep for now** | Measured during a busy CI day. Likely 6 GiB plus 1 GiB |
| Cores | 2 | **2** | Builds wait for the cache |

- Build layers not used for 14 days are deleted. They are the largest part, at 14 GB.
- Its own small PostgreSQL stays, separate from the [shared one](00004-database.md), so
  that the cache can be deleted and rebuilt without touching application data.
- An alert is sent at 80,000 requests in a day, because the free version of Nexus stops
  adding new items above 100,000 a day or 40,000 items in total. The busiest recent day
  had about 87,000.

## Candidates

| Option | For | Against | Verdict |
| --- | --- | --- | --- |
| **Nexus** | Everything in one place; already working | Heavy; limits on the free version | **Use** |
| One small tool per type: Verdaccio, devpi, Athens, zot | Each is light and simple | Four or more things to run; none of them covers Ubuntu packages | Exclude |
| zot or Harbor | Good for container images | Images only | zot, if only images are ever needed |
| Pulp | Open source; no usage limits found | No Go support found; more setup | Exclude |
| Artifact Keeper | Aims to replace Nexus; many formats | Newer; also needs a search server | Look again if Nexus's limits become a problem |
| Spegel | Machines share images they already have | Images only; little gain with two workers | Exclude |
| GitHub's cache | Nothing to run | Downloaded over the internet every time | For builds that do not run at home |
| No cache | Simplest | Slower builds; Docker Hub allows 100 downloads per 6 hours without an account | Exclude |

**Talos downloading images through the cache: not now.** It could help worker 01 and
avoid Docker Hub's limit, but the machines already keep the images they have used, and
the cache sleeps with worker 02. Talos falls back to the original registry, so it can be
added later.

## What does not match yet

**Rule 5 is broken today.** Pull request jobs get the same write password as `main`. Each
branch writes to its own name, but nothing on the server enforces that, so a changed
workflow or script in a pull request could overwrite what `main` builds from. Only
branches in this repository are affected, because GitHub does not give secrets to pull
requests from forks.

The fix is to give the write password only to builds of `main`, and let pull requests
read. Pull requests then lose their own cache between runs. If that is too slow, they get
a second, separate cache with its own password.

## Consequences

- When worker 02 sleeps or breaks, builds are slower but still work.
- If it breaks badly, it is deleted and rebuilt empty.
- Its disk cannot be grown in place. The larger one is created new and fills itself
  again, because nothing in it has to be moved.
- Nexus and its database reserve about half of the memory reserved on worker 02 today.

## How we know it works

1. With Nexus stopped, a build of each type still finishes.
2. A pull request build cannot write to the cache that `main` uses.
3. Old build layers are deleted, and disk use goes down.
4. The alert arrives before the daily limit is reached.

## Not verified

- Rule 2: there is code to fall back to the internet for Python, npm and Go. It was not
  tested, and other types were not checked.
- The benefit is based on one test, where a job took 56 seconds instead of 69.
- CI has been stuck since 2026-12-28, so memory use under load could not be measured.
- The free version's limits were read from a summary of Sonatype's page.

## Sources

- Live cluster, 2026-12-30: disk, memory and request logs
- `docs/benchmarks/2026-09-25-ci/live-results.md` for the build test
- [Nexus Community Edition](https://help.sonatype.com/en/ce-onboarding.html)
- [zot](https://zotregistry.dev/v2.1.24/articles/mirroring/), [Harbor](https://goharbor.io/docs/latest/administration/configure-proxy-cache/), [Pulp](https://pulpproject.org/), [Artifact Keeper](https://github.com/artifact-keeper/artifact-keeper), [Spegel](https://spegel.dev/docs/getting-started/)
- [Docker Hub limits](https://docs.docker.com/docker-hub/usage/pulls/)
- [Talos image caches](https://docs.siderolabs.com/talos/latest/configure-your-talos-cluster/images-container-runtime/pull-through-cache)
