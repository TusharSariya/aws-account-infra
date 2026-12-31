# ADR 00004: The database on worker 02

Status: Draft. PostgreSQL, CloudNativePG and the size accepted by the owner on 2026-12-30;
the rest is proposed.

## Context

Worker 02 hosts on-device services ([ADR 00002](00002-workers.md)). A relational database
is one of them. Applications differ: some need a database, some do not, and some need one
that works while the workers sleep.

## Decision

**The cluster offers PostgreSQL, run by CloudNativePG, on worker 02. Applications may use
it or not. That is each application's choice.**

PostgreSQL is the database. CloudNativePG is the tool that runs it on Kubernetes.

### Should my application use it?

| Question | Answer |
| --- | --- |
| Does it need a relational database, and can it stop while worker 02 sleeps? | Yes, use this one |
| Must its data be reachable while the workers sleep? | No. Use a hosted database, such as Supabase |
| Is it small, with one copy running and little data? | SQLite in its own volume is fine |
| Does it only work with another database? | It runs its own, and says why |

An application already using something else does not have to move.

### What the platform provides

- One shared PostgreSQL, with one copy running.
- A separate database and login for each application. One cannot read another's data.
- Encrypted connections only, from applications that have been allowed in. It is not
  reachable from outside the cluster.
- A daily backup copied off the machine, and an alert when one fails or is missed.
- Updates to PostgreSQL and CloudNativePG.

### What the application is responsible for

- Its tables, and changes to them.
- Coping when the database is asleep or restarting.
- Saying how much data it expects, and whether losing up to a day of it is acceptable.
- Checking that its data works after a restore.

Databases and logins are declared in Git. Passwords follow the
[secrets decision](../../cicd/ADR/00005-secrets.md).

### Size

| | Today | Used on 2026-12-30 | Decided | Give it more when |
| --- | --- | --- | --- | --- |
| Memory | 4 GiB | About 0.2 GiB | **4 GiB** | Data used often no longer fits and queries slow down. Next step is 8 GiB |
| Cores | 1, never more | Almost none | **1 reserved, up to 4** | It regularly reaches 4 |
| Disk | 32 GiB | 0.6 GiB | **100 GiB** | 70 GiB is used. Plan the move then |

- These are starting sizes, because no application uses the database yet.
- PostgreSQL uses one core for an ordinary query, so one core in total would make busy
  applications and the backup wait for each other.
- The disk size is what the database asks for, not an enforced limit
  ([ADR 00003](00003-persistent-files.md)). It is generous because the request cannot be
  changed in place.
- PostgreSQL keeps 1 GiB of the memory for its own cache.
- An application that takes most of the memory or cores gets its own database server.

Two other limits change with it:

- **The namespace limits** allow 1.6 cores and 100 GiB of storage in total, and 96 GiB is
  already claimed. Both are raised first.
- **The backup job** stops at 30 GiB of data. It is raised before the database gets that
  big.

## Candidates

### Which database

| Option | For | Against | Verdict |
| --- | --- | --- | --- |
| **PostgreSQL** | Covers almost every need, including AI search with an add-on; already used here | Big version upgrades take care | **Use** |
| MariaDB or MySQL | Solid and common | A second system for no gain | Only if an application requires it |
| SQLite | Only a file; nothing to run | Best for one application on one machine | Allowed inside a small application |
| CockroachDB, YugabyteDB, TiDB | Spread across many machines | Built for several machines that are always on | Exclude |

### How to run it

| Option | For | Against | Verdict |
| --- | --- | --- | --- |
| **CloudNativePG** | Free; active; already installed; databases and logins can live in Git | One more component to update | **Use** |
| Plain PostgreSQL container | Simplest | Upgrades and recovery are done by hand | Only for a service's own small database |
| Zalando, Percona or Crunchy operators | Mature | No clear gain; Crunchy's ready-made images have usage terms | Exclude |
| Supabase, hosted | Works while worker 02 sleeps | Free plan has 500 MB, two projects and no backups, and pauses after a week unused | For applications that must stay up |
| Neon, hosted | The same benefit; 1 GB per project | Another provider | Fallback for Supabase |
| Aurora DSQL | Small free allowance | Misses some PostgreSQL features | Exclude |

### One shared or one per application

| Option | For | Against | Verdict |
| --- | --- | --- | --- |
| **One shared** | Less memory; one thing to update and back up | Applications share restarts and load | **Use** |
| One per application | Fully separate | More memory and work for each one | Only when an application needs its own version or settings |
| A second copy on worker 01 | Survives losing worker 02 | Worker 01 keeps nothing | Exclude |

## Before an application relies on it

1. **Backups work again.** The last good one was on 2026-12-24, and the last three runs
   failed. The cause is not known yet.
2. A restore into a separate database has been tested since that fix.
3. The alert for a failed or missed backup reaches the owner. Its alarm was not found in
   `us-east-1`; other regions were not checked.
4. PostgreSQL is updated from 18.4 to the latest 18 release.
5. The new size is in place, in the same step as giving each application its own database.

## Consequences

- When worker 02 sleeps or breaks, every application using this database stops.
- A daily backup means up to a day of changes can be lost. Going back to any moment needs
  CloudNativePG's backup plugin, which can be added later if an application needs it.
- Today's setup gives each application its own area inside one database, not its own
  database. The setup script and the backup have to change to match this record. It holds
  almost no data, so this is the time to do it.
- CloudNativePG 1.30, installed now, is supported until 2027-03-10. Updates are regular
  work.

## Sources

- Live cluster and backup storage, 2026-12-30
- `docs/apps-postgres.md` for today's setup
- [PostgreSQL versions](https://www.postgresql.org/support/versioning/)
- CloudNativePG: [supported releases](https://github.com/cloudnative-pg/cloudnative-pg/blob/main/docs/src/supported_releases.md), [backup](https://github.com/cloudnative-pg/cloudnative-pg/blob/main/docs/src/backup.md)
- [Supabase pricing](https://supabase.com/pricing), [Neon pricing](https://neon.com/pricing)
- [Aurora DSQL limits](https://docs.aws.amazon.com/aurora-dsql/latest/userguide/working-with-postgresql-compatibility-unsupported-features.html)
- [Crunchy terms](https://www.crunchydata.com/developers/terms-of-use)
