# ADR 00004: Tooling for the cluster and its resources

Status: Accepted, except how failures are reported, which is proposed.

## Context

A booted cluster is not yet a working one. This covers what runs inside Kubernetes: the
network, storage, Argo CD, platform components and applications. Talos and Kubernetes
are covered by [ADR 00002](00002-on-prem-control-plane.md), workers joining by
[ADR 00003](00003-on-prem-workers.md) and secrets by [ADR 00005](00005-secrets.md).

## Decision

**Argo CD owns everything in the cluster except what it needs in order to run.** That
includes the platform, not only applications: storage, operators, custom resource
definitions, namespaces, access rules, quotas, network policies, runners and monitoring.

Why Argo CD: it shows the live state against Git, has a built-in interface, and is a tool we
already run.

- **Cilium, and Argo CD's install, settings and upgrades:** OpenTofu, from GitHub-hosted
  runners. Argo CD is installed with its Helm chart.
- **First secrets:** the owner, by hand ([ADR 00005](00005-secrets.md)).
- **The AWS side of the secrets operator's sign-in:** OpenTofu, applied by CI.
- **Checks, drains, backups and other actions:** Python, or jobs in the cluster.

Helm packages, Kustomize patches, and Argo CD renders and applies both. Nobody runs
`helm upgrade` by hand.

**Outside control.** A bad Cilium or Argo CD change could stop Argo CD from undoing it,
so OpenTofu applies both from outside, with a plan and state. The hosted runner's route
must not need Cilium: Tailscale on the laptop's Ubuntu is required before Cilium changes
run from hosted runners.

**Tailscale is two things.** On the laptop's Ubuntu it is the way in for repairs, below
the cluster, managed by Ansible from the Mac. The in-cluster operator publishes services
and belongs to Argo CD, which does not need it and so can repair it. The operator moves to
Argo CD only after the laptop provides the route.

**Pull.** Argo CD pulls from Git, so for what it owns no runner has to reach the cluster
and no job holds cluster credentials.

### Where applies run

**Work runs on the cluster, unless it changes something the cluster stands on.** This
holds across all the ADRs. Pull request checks for Argo CD's changes run on the cluster's
runners.

| What changes | Runs on |
| --- | --- |
| Cloud resources ([ADR 00001](00001-cloud.md)) | Cluster runners; hosted with a label |
| Hosts, virtual machines, Talos on workers (ADR 00002, 00003) | Hosted runners |
| Control-plane Talos and Kubernetes upgrades (ADR 00002) | The Mac, on the local network |
| Cilium and Argo CD itself | Hosted runners |
| A host's own network or Tailscale (ADR 00002) | The Mac, on the local network |
| The apply role, its trust, GitHub's identity provider in AWS, the state bucket and lock table (ADR 00001) | The owner, by hand |
| Everything else in the cluster | Argo CD, in the cluster |

### How a change is delivered

A pull request shows the difference in the **rendered manifests**, not only in chart
values. Merging is the approval, and who may merge what follows `AGENTS.md`. Argo CD then
syncs `main`. A failed or unhealthy sync is reported, and undone by reverting the commit.

| Kind of application | Sync | Pruning |
| --- | --- | --- |
| Stateless | Automatic, with self-heal | On |
| Holds data: PostgreSQL, storage, anything with volumes | Manual | Off |

`main` can briefly be ahead of the cluster. [PRD](../PRD/cicd.md) requirement 4 is met by
convergence and alerts, not by the order of steps.

### When a sync fails (proposed)

Argo CD retries, then stops and shows the failure. It does not roll back by itself. The
cluster may be left unchanged, partly changed, or with the old pods still serving.

| Report | Covers | How |
| --- | --- | --- |
| Comment on the merged pull request | One failed or degraded sync | Argo CD notifications, from the cluster to GitHub |
| Phone or email alert | Out of sync, degraded or failing for 15 minutes | Argo CD metrics, Prometheus, Alertmanager |
| Missed heartbeat | Argo CD, monitoring or the whole cluster is down | A small service outside the homelab |

### Install and rebuild order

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

1. Custom resource definitions, namespaces, access rules.
2. Storage and the secrets operator, since later waves need secrets.
3. Operators: Tailscale, PostgreSQL, Kueue, runner controller, Argo Workflows.
4. Monitoring.
5. Databases, queues, runners.
6. Applications, which then restore their own data.

After an etcd restore, the objects from steps 5 to 7 already exist, so those steps only
check them. etcd does not hold the data in databases and volumes.

### No loops

**Nothing needed to start or repair a system may depend on that system.** The test for
anything new: if this breaks, does the thing that fixes it still work? If not, it is
managed from outside.

| Loop | Way out |
| --- | --- |
| Argo CD upgrades itself | OpenTofu, from hosted runners |
| Argo CD needs the network that Cilium provides | OpenTofu, from hosted runners |
| Hosted runners reach the homelab through a pod in the cluster | Tailscale on the laptop's Ubuntu, built first since the two above need it |
| Changing Tailscale or the network on a host | By hand from the Mac, on the local network |
| Runners deploy the runners | Argo CD deploys them, and does not run on them |
| The runner image is built by runners that use it | Hosted runners (proposed, [ADR 00006](00006-checks-and-builds.md)) |
| The pipeline changes the AWS role it signs in with | By hand, with the owner's AWS login |
| The secrets operator needs a login to fetch logins | AWS trusts the cluster's own identity; CI applies the AWS side (ADR 00005) |
| The state bucket cannot hold the state that creates it | By hand |
| Waking workers needs the control plane | Power them on by hand |
| A down admission webhook pod blocks the pods it guards | Every webhook, including Kueue's and the OpenTelemetry Operator's, excludes system namespaces and runs on the control plane |

Some manual steps always remain, because something has to come first. Each one ends at
the owner, with the Mac, a login and a written step. Nexus, a cache on worker 02 for
builds and applications, is not a loop: nothing in the install order may need it.

## Alternatives

| Option | For | Why not |
| --- | --- | --- |
| Argo CD manages Cilium or itself | | A bad change could stop it from undoing that change |
| Flux | Lighter, and handles Helm releases natively | Little gain over a working tool, and no built-in UI |
| OpenTofu for all cluster resources | A real plan, and the same tool as other layers | Runners must reach the cluster, and hand edits to a release's objects do not show |
| Helm or Helmfile from a job | Simple | No drift detection, and needs push access |
| `kubectl apply` | Always available | No record of what to remove. Only for bootstrap and emergencies |
| Python and shell scripts | Flexible | Preview, ordering and rerun safety are ours to write. Only for actions and checks |
| Rancher Fleet, Sveltos | Many clusters | Made for many clusters, and we have one |

## Consequences

- Argo CD needs wide rights, close to cluster admin. One project per area keeps an
  application from touching the platform.
- Argo CD is upgraded to at least 3.5.13 or 3.6.7, for security fixes, before its rights
  are widened.
- Argo CD does not support Helm post-renderers, so placement goes into chart values, and
  into Kustomize patches only where a chart does not allow it.
- Argo CD uses memory on the laptop. Its load is measured again as applications are added.
- Values that other controllers change, such as replica counts set by the power
  coordinator, are ignored in Argo CD, or self-heal fights them.
- Whoever can merge to `main` can change the cluster, so branch rules matter more.
- No two tools ever own the same release. Bringing Argo CD into its Helm release must not
  recreate its custom resource definitions: deleting them deletes every application.
- Cilium is the only cluster component in the Talos control plane root. Storage is not.
- Safety checks in scripts that Argo CD replaces need a new home, or a reason to be dropped.
- The [observability stack](../../observability/ARCH/observability.md) is delivered
  through Argo CD.
