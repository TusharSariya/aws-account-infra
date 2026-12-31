# ADR 00004: The database on worker 02

Status: Draft. The owner has accepted PostgreSQL, CloudNativePG and the size. The rest,
marked "(proposed)", is only proposed.

## Context

Worker 02 hosts on-device services ([ADR 00002](00002-workers.md)), and a relational
database is one of them. Applications differ: some need a database, some do not, and some
need one that works while the workers sleep.

## Decision

**The database is PostgreSQL, run on Kubernetes by CloudNativePG.** It runs on worker 02.
Each application chooses whether to use it (proposed).

- **Why PostgreSQL:** it covers almost every need, including AI search with an add-on.
- **Why CloudNativePG:** it is free and active, and databases and logins can live in Git.
- **Why one shared server (proposed):** it needs less memory, and is one thing to update and
  back up.

**Size.**

| | Size | Give it more when |
| --- | --- | --- |
| Memory | **4 GiB** | Data used often no longer fits and queries slow down. Next step is 8 GiB |
| Cores | **1 reserved, up to 4** | It regularly reaches 4 |
| Disk | **100 GiB** | 70 GiB is used. Plan the move then |

- These are starting sizes.
- PostgreSQL keeps 1 GiB of the memory for its own cache.
- An ordinary query uses one core, so one core in total would make busy applications and
  the backup wait for each other.
- The disk size is what the database asks for, not an enforced limit
  ([ADR 00003](00003-persistent-files.md)). It is generous because the request cannot be
  changed in place.

**Limits that must fit (proposed).** The namespace's core and storage limits are raised to
fit this size before it is applied. The backup job's 30 GiB data limit is raised before
the database gets that big.

**Which database an application uses (proposed).**

| Question | Answer |
| --- | --- |
| Does it need a relational database, and can it stop while worker 02 sleeps? | Use this one |
| Must its data be reachable while the workers sleep? | Use a hosted database, such as Supabase |
| Is it small, with one copy running and little data? | SQLite in its own volume is fine |
| Does it only work with another database? | It runs its own, and says why |

An application already using something else does not have to move.

**The platform provides (proposed):**

- One shared PostgreSQL, with one copy running.
- A separate database and login for each application. One cannot read another's data.
- Encrypted connections only, from applications that have been allowed in. It is not
  reachable from outside the cluster.
- A daily backup copied off the machine, and an alert when one fails or is missed.
- Updates to PostgreSQL and CloudNativePG.
- Databases and logins declared in Git. Passwords follow the
  [secrets decision](../../cicd/ADR/00005-secrets.md).

**The application is responsible for (proposed):**

- Its tables, and changes to them.
- Coping when the database is asleep or restarting.
- Saying how much data it expects, and whether losing up to a day of it is acceptable.
- Checking that its data works after a restore.

An application that takes most of the memory or cores gets its own database server
(proposed).

**Before an application relies on it (proposed):**

1. Daily backups succeed.
2. A restore into a separate database has been tested, after any fix to the backups.
3. The alert for a failed or missed backup reaches the owner.
4. PostgreSQL is on the latest minor release of its major version.
5. The size above is in place, and each application has its own database, both changed
   in the same step.

## Alternatives

| Option | For | Why not |
| --- | --- | --- |
| MariaDB or MySQL | Solid and common | A second system for no gain. Only if an application requires it (proposed) |
| SQLite as the shared database | Only a file, nothing to run | Best for one application on one machine. Allowed inside a small application (proposed) |
| CockroachDB, YugabyteDB, TiDB | Spread across many machines | Built for several machines that are always on |
| Plain PostgreSQL container | Simplest | Upgrades and recovery are done by hand. Only for a service's own small database (proposed) |
| Zalando, Percona or Crunchy operators | Mature | No clear gain, and Crunchy's ready-made images have usage terms |
| Supabase, hosted | Works while worker 02 sleeps | The free plan is small, has no backups and pauses when unused. For applications that must stay up (proposed) |
| Neon, hosted | Works while worker 02 sleeps | Another provider. Fallback for Supabase (proposed) |
| Aurora DSQL | Small free allowance | Misses some PostgreSQL features |
| One database server per application | Fully separate | More memory and work for each one. Only when an application needs its own version or settings (proposed) |
| A second copy on worker 01 | Survives losing worker 02 | Worker 01 keeps nothing |

## Consequences

- When worker 02 sleeps or breaks, every application using this database stops.
- One shared server needs less memory and is one thing to update and back up, but
  applications share its restarts and load.
- A daily backup means up to a day of changes can be lost. Going back to any moment needs
  CloudNativePG's backup plugin, which can be added later if an application needs it.
- The setup script and the backup must handle a database per application.
- CloudNativePG is one more component to update. Updates are regular work, and major
  PostgreSQL upgrades take care.
