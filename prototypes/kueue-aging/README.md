# Worker-local batch protection with shared Kueue quota

Local prototype for #464, #488 and #441. The production chart remains on
StrictFIFO. This prototype changes no deployed configuration.

## Reservation model

Each worker has one standard capacity limit in a parent Cohort, using the same
ResourceFlavor for every queue that borrows from that worker. The standard
ClusterQueue and one protected ClusterQueue per worker use zero nominal quota.
The selected worker's standard borrowing limit falls by the protected
request. Workloads that already hold quota continue to account against the
shared pool as they drain. Kueue enforces the combined limit when it evaluates a
protected reservation, including while standard reservations exceed their
revised borrowing limit. Other worker limits are unaffected. The protected
queue has no borrowing ability on the other worker.

The interactive ClusterQueue has non-lendable nominal capacity and zero
borrowing. Kueue can admit its interactive priority-1000 workloads with the
standard worker limit saturated. The protected batch request keeps priority
zero. All fixture ClusterQueues disable preemption.

A scoped Kubernetes admission policy binds eligibility for the protected
LocalQueue to the selected Pod UID. The controller can first move the selected
Pod's queue label while its Kueue admission gate is still present. It observes
the resulting Workload in the protected LocalQueue with its gate intact before
removing the producer gate. The API rejects the same move for an equal-sized
peer. An ordinary AdmissionCheck occurs after quota reservation and cannot
enforce the separation.

The trial starts with 12 CPUs available on the service flavor. The standard
queue admits 4, 2, 1 and 2 CPU jobs while the 24-CPU producer is waiting. After
reducing the service flavor's standard borrowing limit, four ordinary
competitors remain pending there and four overflow jobs reserve on the other
flavor. Both flavors have asymmetric quotas. The protected Workload then
reserves 24 CPUs as old reservations finish. It remains reserved through
restoration of the standard borrowing limit. The same Cohort continues to
enforce overall quota, so ordinary work only claims newly released capacity
when the protected Workload completes.

## Reproduce locally

Use a fresh disposable cluster.

```sh
scratch="$(mktemp -d)"
kind create cluster --name aging-464 --kubeconfig "$scratch/kubeconfig"
helm install kueue oci://registry.k8s.io/kueue/charts/kueue --version 0.19.4 \
  --kubeconfig "$scratch/kubeconfig" --kube-context kind-aging-464 \
  --namespace kueue-system --create-namespace --wait \
  --values config/environments/kubernetes/homelab-ci/kueue-values.yaml
python3 prototypes/kueue-aging/check.py --kubeconfig "$scratch/kubeconfig"
```

The harness checks the disposable context name and the pinned v0.19.6 controller
image. No node has the synthetic worker labels, so the fixture containers do
not execute. It injects terminal Pod phase in the sandbox to exercise Kueue's
native Workload completion and quota release. This proves Kueue admission and
reservation behavior at the real API boundary. Execution time, power events
and production availability are outside the local proof.

The retired 31.35-CPU / 77-GiB profile from #255 cannot fit on the observed
service worker 02 before deducting interactive headroom. The 24-CPU fixture
uses a feasible substitute under synthetic budgets. See the historical profile
regression in the coordinator aging tests and #463.

## Single queue and Cohort trade-offs

The single-ClusterQueue headroom prototype (#492) keeps producer routes and
coordinator ownership close to today's configuration. It partitions a
worker into standard and interactive flavors. Different flavors have
separate Kueue accounting even when they select the same physical worker.
A dynamic aging flavor in that design would require a fenced transfer between
flavors. Existing and in-flight reservations admitted under the old standard
limit would need to be included before opening the aging flavor.

The Cohort trial keeps both batch lanes on the same worker flavor. Kueue
accounts standard and protected reservations against one pool through a
borrowing limit change, including when the limit is restored with protected
work still admitted. The trade-off is a larger migration. The rollout would
add a Cohort, dedicated queues and producer authorization for queue
transitions, with additional rules for startup, rollback and maintenance.
Interactive quota here is a non-lendable nominal partition. It has no
automatic fallback into unused batch capacity, which the single-queue
headroom design supports.

Both designs need a producer-bound protection grant before quota reservation.
The Cohort proof does not select a production design or satisfy the
`backfillSafeguardsReady` gate from #493.

## Remaining integration

- Integrate the release with each authorized producer lifecycle. The native
  gate must exist at producer creation and cannot be added back once removed.
  Unsupported producer kinds stay on the existing queue. Reserve an exclusive
  lane while the source is still gated. Source patches use UID and
  resourceVersion tests and wait for Kueue to observe the expected Workload
  owner, queue and gate before release.
- Authorize protected queue transitions and gate removal for the coordinator
  identity at each producer API. Deny protected routing via direct Workload
  writes to producer identities, queue-label inheritance and a replacement
  producer with the same name. The fixture policy covers only Pod UID
  membership and assumes trusted fixture administration. Production needs
  both identity and UID controls.
- Persist the selected producer UID, Workload UID, worker and phase. Pre-create
  one closed lane per worker and fail closed on an incomplete eligibility
  snapshot. If dependency readiness, eligibility or maintenance changes after
  gate release, stop new protected reservations before reusing the lane.
  Verify races between the lane's stop policy, stale Kueue observations and
  prior reservations without evicting admitted work.
- Adapt the #459 quota accounting to reserve the interactive nominal once,
  then share the standard remainder through the Cohort. The production
  prototype uses Kueue-only protected flavor aliases in one ClusterQueue.
  This fixture uses a separate interactive ClusterQueue with non-lendable
  quota. Review that migration, the single quota writer, capacity gates and
  normal deployment and rollback plans before changing any Helm configuration.
