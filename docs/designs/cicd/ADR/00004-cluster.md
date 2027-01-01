# ADR 00004: Tooling for the cluster and its resources

Status: Accepted, except how failures are reported, which is proposed. Researched
2026-12-28. Changed the same day: Argo CD no longer manages itself.

## Context

This covers what runs inside Kubernetes, and closes the gap between a booted cluster
and a working one. The cluster itself is mostly covered already:

| Part | Decided in |
| --- | --- |
| Talos configuration, bootstrap, etcd, Talos and Kubernetes versions | [ADR 00002](00002-on-prem-control-plane.md) |
| Worker machines joining the cluster | [ADR 00003](00003-on-prem-workers.md) |
| Cluster network, storage, Argo CD, platform components, applications | Here |
| How secrets reach the cluster | [ADR 00005](00005-secrets.md) |

Today four mechanisms change the cluster:

| Mechanism | What it manages |
| --- | --- |
| OpenTofu, 15 `helm_release` resources in 4 roots | Cilium, storage, Kueue, runners, Tailscale operator, Argo Workflows, jobs, cache, capacity, PostgreSQL, always-on services |
| Argo CD | AI Chat, Gemini Studio, Backstage |
| Installer scripts and `kubectl apply -k` | Argo CD itself, monitoring, placement |
| Python in the pipeline | Secrets, guards, Argo CD releases |

## Decision

Argo CD owns everything in the cluster except what it needs in order to run: Cilium,
Argo CD itself and the first secrets. That includes the platform, not only applications.

| Layer | Owner |
| --- | --- |
| Cilium | OpenTofu, from GitHub-hosted runners |
| Argo CD: install, settings and upgrades | OpenTofu with the Argo CD Helm chart, from GitHub-hosted runners |
| First secrets | The owner, by hand, see [ADR 00005](00005-secrets.md) |
| The AWS side of the secrets operator's sign-in | OpenTofu, applied by CI |
| Storage, operators, custom resource definitions, namespaces, access rules, quotas, network policies | Argo CD |
| Runners, Kueue, Tailscale operator, secrets operator, monitoring, observability, applications | Argo CD |
| Checks, drains, backups and other actions | Python, or jobs in the cluster |

Helm and Kustomize stay, as formats. Helm packages, Kustomize patches, and Argo CD
renders and applies both. Nobody runs `helm upgrade` by hand.

### Where applies run

On the cluster: Argo CD runs there and applies everything it owns. Pull request checks
for these changes, such as the rendered difference, run on the cluster's runners.
Cilium and Argo CD itself are the exceptions, on GitHub-hosted runners.

The rule across all the ADRs: **work runs on the cluster, unless it changes something
the cluster stands on.**

| What changes | Runs on |
| --- | --- |
| Cloud resources (ADR 00001) | Cluster runners; hosted with a label |
| Hosts, virtual machines, Talos on workers (ADR 00002, 00003) | Hosted runners |
| Control-plane Talos and Kubernetes upgrades (ADR 00002) | The Mac, on the local network |
| Cilium and Argo CD itself | Hosted runners |
| A host's own network or Tailscale (ADR 00002) | The Mac, on the local network |
| The apply role, its trust, GitHub's identity provider in AWS, the state bucket and lock table (ADR 00001) | The owner, by hand |
| Everything else in the cluster | Argo CD, in the cluster |

### Why Argo CD does not get Cilium

Argo CD's own pods need the network. A bad Cilium change made by Argo CD could stop
Argo CD from undoing it. Applying Cilium from outside keeps a way back.

That only holds if the hosted runner's route does not need Cilium. Today it does: the
Tailscale router is a pod. Tailscale on the laptop's Ubuntu (ADR 00002) is therefore
required before Cilium changes run from hosted runners. Until then a bad change would
cut the runner off, and the repair is made from the Mac on the local network.

### Why Argo CD does not manage itself

A bad upgrade could stop Argo CD from undoing it. OpenTofu works from outside, and
gives a plan and state. It uses the Helm chart, so this is Helm and OpenTofu together.

### Tailscale is two things

| Part | Owner | Why |
| --- | --- | --- |
| Tailscale on the laptop's Ubuntu | Ansible, from the Mac | It is the way in for repairs, so it sits below the cluster |
| Tailscale operator in the cluster | Argo CD | It publishes services. Argo CD does not need it, so can repair it |

The operator moves to Argo CD only after the laptop provides the route.

### Why pull suits the cluster

Argo CD runs in the cluster and pulls from Git, so no runner has to reach the cluster,
and no job has to hold cluster credentials. That also settles the runners' own
circular dependency: Argo CD can replace them, because it does not run on them.

### How a change is delivered

1. A pull request shows the difference in the **rendered manifests**, not only in the
   chart values.
2. Merging is the approval. Who may merge what follows `AGENTS.md`.
3. Argo CD syncs `main`.
4. A failed or unhealthy sync is reported, and is undone by reverting the commit.

| Kind of application | Sync | Pruning |
| --- | --- | --- |
| Stateless | Automatic, with self-heal | On |
| Holds data: PostgreSQL, storage, anything with volumes | Manual | Off |

This is deploy-after-merge, while OpenTofu applies before merge. Between a merge and
a healthy sync, `main` is briefly ahead of the cluster. Requirement 4 is met by
convergence and alerts, not by the order of steps.

### When a sync fails (proposed)

| Failure | What happens in the cluster |
| --- | --- |
| Manifests do not render, or the API rejects them | Little or nothing changes; the old version keeps running |
| Some objects apply and others fail | A mix of old and new until it is fixed |
| Everything applies but new pods do not start | A rolling update keeps the old pods serving; the application shows Degraded |

Argo CD retries, then stops and shows the failure. It does not roll back by itself.

| Report | Covers | How |
| --- | --- | --- |
| Comment on the merged pull request | One failed or degraded sync | Argo CD notifications, sent from the cluster to GitHub |
| Phone or email alert | Out of sync, degraded or failing for 15 minutes | Argo CD metrics, Prometheus, Alertmanager |
| Missed heartbeat | Argo CD, monitoring or the whole cluster is down | A small service outside the homelab |

Two things are missing today: Argo CD's notifications controller is scaled to zero,
and Alertmanager's only receiver has no destination, so **no alert reaches anyone**.

## Candidates

| Tool | For | Against | Verdict |
| --- | --- | --- | --- |
| Argo CD | Already running; shows live state against Git; UI | Uses memory on the laptop; needs opening up, see below | **Use** |
| Flux 2.10 | Lighter; maintained; handles Helm releases natively | Replaces a working tool for little gain; no built-in UI | Exclude |
| OpenTofu `helm` and `kubernetes` providers | Real plan; same tool as other layers | Runner must reach the cluster; a Helm release does not show hand edits to its objects | Only Cilium and Argo CD |
| Helm or Helmfile from a job | Simple | No drift detection; push access | Exclude |
| `kubectl apply` | Always available | Keeps no record of what to remove | Bootstrap and emergencies |
| Python and shell scripts | Flexible | Preview, ordering and rerun safety are ours to write | Actions and checks only |
| Rancher Fleet, Sveltos | Many clusters | We have one | Exclude |

## What has to change first

1. **Argo CD is deliberately locked down.** It is the namespace-scoped install. Its
   projects allow one namespace and no cluster-wide objects, and its role may only
   patch named objects. Owning the platform means much wider rights, close to cluster
   admin. Use one project per area, so an application cannot touch the platform.
2. **Placement uses a Helm post-renderer script** on nearly every release. Argo CD
   does not support Helm post-renderers (the request, argo-cd#3698, is still open).
   Move placement into chart values where the chart allows it, and Kustomize patches
   only where it does not. This is the largest piece of work.
3. **Capacity.** Argo CD runs on the control-plane laptop. Its load has to be measured
   again as applications are added.
4. **Upgrade Argo CD before widening its rights.** The repository pins 3.5.3. Use at
   least 3.5.13, or 3.6.7, for the security fixes.
5. **Move Argo CD from Kustomize to its Helm chart.** Today it is a vendored manifest
   with about 15 patches for placement, memory, access and network rules. Each has to
   become a chart value or be dropped on purpose. Compare the rendered manifests, then
   bring the live objects into the release without recreating the custom resource
   definitions, because deleting those deletes every Argo CD application.

## Moving an existing release

One at a time, least risky first, with storage and PostgreSQL last:

1. Render it both ways and confirm the manifests match.
2. Remove it from OpenTofu state without destroying it (a `removed` block with
   `destroy = false`).
3. Create the Argo CD application with sync off, and check that it shows no
   unexpected difference.
4. Turn sync on.

At no point do two tools own the same release.

## Install and rebuild order

| Step | What | Owner |
| --- | --- | --- |
| 1 | Hosts and virtual machines | Ansible, OpenTofu |
| 2 | Talos configuration on the control plane | OpenTofu |
| 3 | etcd: bootstrap a new cluster **once**, or restore the backup | OpenTofu, or `talosctl` for a restore |
| 4 | Workers join | OpenTofu |
| 5 | Cilium; nodes are not ready before it | OpenTofu |
| 6 | First secrets | The owner, by hand |
| 7 | Argo CD | OpenTofu |

Argo CD then syncs in waves:

| Wave | What |
| --- | --- |
| 1 | Custom resource definitions, namespaces, access rules |
| 2 | Storage, and the secrets operator, since later waves need secrets |
| 3 | Operators: Tailscale, PostgreSQL, Kueue, runner controller, Argo Workflows |
| 4 | Monitoring |
| 5 | Databases, queues, runners |
| 6 | Applications, which then restore their own data |

After an etcd restore, the objects from steps 5 to 7 already exist, so those steps
only check them. etcd does not hold the data in databases and volumes.

## No loops

**Nothing needed to start or repair a system may depend on that system.** The test for
anything new: if this breaks, does the thing that fixes it still work? If not, it is
managed from outside.

| Loop | Way out | Status |
| --- | --- | --- |
| Argo CD upgrades itself | OpenTofu, from hosted runners | Decided, to build |
| Argo CD needs the network that Cilium provides | OpenTofu, from hosted runners | Decided; applied from the cluster's runners today |
| Hosted runners reach the homelab through a pod in the cluster | Tailscale on the laptop's Ubuntu | Decided, to build. **First, since the two above need it** |
| Changing Tailscale or the network on a host | By hand from the Mac, on the local network | Accepted |
| Runners deploy the runners | Argo CD deploys them, and does not run on them | Decided, to build |
| The runner image is built by runners that use it | Hosted runners | Proposed, ADR 00006 |
| The pipeline changes the AWS role it signs in with | By hand, with the owner's AWS login | Accepted |
| The secrets operator needs a login to fetch logins | AWS trusts the cluster's own identity; CI applies the AWS side | Decided, to test, ADR 00005 |
| The state bucket cannot hold the state that creates it | By hand | Accepted |
| Waking workers needs the control plane | Power them on by hand | Accepted |
| Admission webhooks: if the webhook's pod is down, the pods it guards cannot start | Exclude system namespaces; run it on the control plane | Kueue does both. The planned OpenTelemetry Operator must too |

Some manual steps always remain, because something has to come first. Each one ends at
the owner, with the Mac, a login and a written step.

Nexus is not a loop. It is a cache on worker 02 for builds and applications, and
nothing in the install order may need it. Pi-hole no longer runs.

## Consequences

- `live/kubernetes/*` roots shrink and then go. Cilium stays with the Talos control
  plane root, and storage leaves it.
- `scripts/homelab-apps.py` and `scripts/argocd_release.py` lose most of their job.
  Their safety checks need a new home or a reason to be dropped.
- Whoever can merge to `main` can change the cluster. Branch rules matter more.
- The observability stack (`docs/designs/observability`) is delivered through Argo CD.
- Values that other controllers change, such as replica counts set by the power
  coordinator, must be ignored in Argo CD, or self-heal will fight them.

## Not verified

- Flux's memory use compared with Argo CD's.
- Which Argo CD version is live. Only the version in the repository was read.
- How each Argo CD patch maps to its Helm chart.
- How much memory Argo CD needs when it owns everything.

## Sources

- [Argo CD releases](https://github.com/argoproj/argo-cd/releases)
- [Argo CD security advisories](https://github.com/argoproj/argo-cd/security/advisories)
- [Helm in Argo CD](https://argo-cd.readthedocs.io/en/stable/user-guide/helm/)
- [Post-renderer request](https://github.com/argoproj/argo-cd/issues/3698)
- [Argo CD secret management](https://argo-cd.readthedocs.io/en/stable/operator-manual/secret-management/)
- [Flux 2.10](https://fluxcd.io/blog/2026/10/flux-v2.10.0/)
