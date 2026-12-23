# Shared Kueue rollout

The current candidate stages protected flavors and their authorization with zero
protected quota. Keep StrictFIFO, native Gemini submissions, and the shared
Cohort in their existing modes until the checks below pass. Review each
subsequent transition in its own protected management or application apply.

## Interactive sizing

Render grouped portable Chat using the current environment overrides, and
render portable Studio web and generation from the reviewed release.
Run `scripts/kueue-headroom-measure.py --manifests` on both manifest streams
together. The sizing render used schema-valid placeholder Studio image pins
because the current environment still deploys the legacy release. Replace
them with the reviewed distinct release digests and rerun the sizing check
before the application plan. Neither image content nor service startup was
part of the sizing render.

| Effective Pod | CPU request | Memory request | Scratch request | Slots | CPU, memory and scratch limits |
| --- | ---: | ---: | ---: | ---: | --- |
| Open WebUI and LiteLLM | 200m | 1408 MiB | 768 MiB | 1 | 3 CPU, 3 GiB, 3 GiB |
| Studio web | 500m | 1024 MiB | 3072 MiB | 1 | 2 CPU, 4 GiB, 4 GiB |
| Studio generation | 500m | 1024 MiB | 1024 MiB | 1 | 2 CPU, 4 GiB, 2 GiB |
| Combined | 1200m | 3456 MiB | 4864 MiB | 3 | 7 CPU, 11 GiB, 9 GiB |

Chat's helper and embedding seed run sequentially. Their individual peaks
are below the application pair in each resource. LiteLLM is a regular
container in that Pod. Studio web and generation have no init containers
or restartable sidecars in the render. The remote sync owner is unqueued
and belongs in the platform ledger when enabled. Its request adds 250m,
512 MiB, 1 GiB scratch and one slot there.

| Physical fixture | Ready time | Sampled CPU peak | Peak working set | Peak reported scratch |
| --- | ---: | ---: | ---: | ---: |
| Worker 01 | 49.901 s | 1.4823 cores | 1,422,942,208 B | 1,687,552 B |
| Worker 02 | 58.267 s | 1.2033 cores | 1,404,563,456 B | 1,687,552 B |

Each worker completed eight local request rounds. These sampled lower
bounds come from one disposable Pod with SQLite, local Studio state and a
generation stub. They leave production auth, offline embedding init,
durable I/O, the real generation process and the three-slot Kueue startup
for separate verification. The scratch measurements are especially sensitive
to kubelet sampling. [Worker evidence](https://github.com/TusharSariya/aws-account-infra/issues/459#issuecomment-7991511155)

Use this initial trial ceiling on each eligible worker after review.

```yaml
interactiveHeadroom:
  flavorsEnabled: true
  byWorker:
    primary: {cpu: "2", memory: "11Gi", ephemeral-storage: "9Gi", pods: "3"}
    secondary: {cpu: "2", memory: "11Gi", ephemeral-storage: "9Gi", pods: "3"}
```

Two CPU cores round above both observed peaks and the declared requests.
CPU is compressible and the trial ceiling controls admission. The three
Pods can burst toward their container limits when CPU is available.
Reserve the combined full memory and scratch limits until production
profiles have evidence. The slot count covers one replica of each
producer. Review it before changing replica counts or introducing surge
Pods. Worker 01 remains disposable overflow with its rollback storage
fenced.

The raw profiles minus this reserve bound standard submission to 35.95 CPU
and 107 slots on either worker. Worker 01 has 103258788 KiB RAM and
297165179601 B scratch in that upper bound. Worker 02 has 86743752 KiB and
1147479123281 B. The coordinator must still subtract known platform
commitments and use current pressure, scratch and reservations before
advertising dynamic quota. These upper bounds are independent of where
physical scratch and persistent data are backed. Keep the worker roles and
filesystem protections in place.

## Activation

1. Verify the ready `retained-host-coordinator` Pod uses the reviewed
   alias-aware image. The coordinator image pinned in #550 contains
   protected flavor accounting and the standalone quota partitioner.
   If the active image predates this support, use a protected management
   plan that changes only the image while the existing queue shapes are
   still in place. The management configuration applies the queue before
   the coordinator when both releases change. Verify the replacement
   writer is ready, has loaded its configuration and has restored the
   current quota and admission check before planning the alias stage.
   Use a fresh protected plan from the exact intended revision. Verify
   Kueue 0.19.6, host identities, the protected apply runner and absence
   of competing deployments. Quiesce producer submissions and wait for
   active work before structural changes. Apply the alias-only stage with
   an empty reserve, StrictFIFO and the native Job gate still closed.
   Wait for the coordinator rollout and Kueue to observe the current
   queue generation. Check both protected aliases are zero for all four
   resources, standard quota and normal admission recover, policy
   type-check warnings are empty, preemption remains disabled, and the
   registry/data/Chat/Studio services stay healthy.
2. Before assigning protected quota, review workloads admitted under the
   previous limits. Wait for any reservation that would exceed its new
   standard ceiling. Verify a genuine approved app opts into the exact
   toleration through the trusted release, while a standard ARC, Argo
   or Job template with exact or wildcard toleration is refused. Verify a
   request at its post-reserve ceiling is accepted by the API, a request
   over it is refused before reservation or wake, and a temporarily busy
   eligible request remains pending. Confirm both machines have fresh
   effective budget and current safe storage before advertising capacity.
   Open only the reviewed per-worker values in a separate management
   plan. See the grouped Chat and portable Studio owner and drain
   prerequisites before changing their application releases. Keep the
   current writer and StrictFIFO for this phase.
3. Adopt shared quota in a separate drained maintenance window after the
   aging actuator tests and rollback rehearsal. Before enabling a reviewed
   Deployment, publish and verify a coordinator image containing its UID
   handoff code and pin it through a separate protected management plan.
   Confirm the new writer runs with the current standalone queue before
   planning Cohort adoption. Stop new producers,
   including native dispatch. Hold `homelab-compute` using `Hold`, leave any
   running reservation to finish, and confirm Kueue observes the hold.
   Pause the standalone writer through the reviewed coordinator mode
   configuration before closing its nominal quota. Review and verify the
   guarded zero-quota transition against the observed generation and
   reservation inventory. Helm refuses Cohort adoption with any nonzero
   existing standard nominal quota and preserves an existing `Hold`.
   Stage the Cohort, two aging lanes and scoped authorization. The chart
   requires the native Job and aging admission policies for this step.
   Keep the authorized dispatcher disabled so it cannot submit a Job.
   Confirm the Cohort snapshots, lanes held at
   zero, alias capacity separate, no extra members, and no standard
   nominal quota. Restore the shared writer once its full queue structure
   is present and verify the measured standard ceilings appear as
   borrowing limits from that single Cohort. Remove the main Hold only
   after the two workers, registry and admission check verify.
4. Keep StrictFIFO until the sustained-arrival test for #255, native
   Gemini aging and registered non-native aging all pass. Start with the
   600/1200/1800 second selection, protection and alert thresholds.
   Recheck the measured capacity and producer requirements below before
   registering any Deployment.
5. Enable the reviewed protected producer registration and BestEffortFIFO
   together with its safeguard, only after the gates above. Enable native
   dispatcher Jobs and its aging gate only after the policy, grant, queues
   and coordinator have been verified end to end.

## Deployment capacity for #255

The dormant `homelab-models/ai-runtime` Deployment is pinned to Worker 02
and remains outside tracked infrastructure. Its four regular containers
request 31.25 CPU, 77 GiB memory, and 1 GiB ephemeral storage combined.
The sequential init container requests 100m CPU, 64 MiB memory, and
16 MiB ephemeral storage. Those requests fall below the combined regular
requests for every resource, so the effective Pod uses the regular
totals and one Pod slot.

| Worker 02 budget | CPU | Memory | Ephemeral storage | Pods |
| --- | ---: | ---: | ---: | ---: |
| Staged raw ceiling after the proposed reserve | 35.95 | 82.73 GiB | 1,147,479,123,281 B | 107 |
| Effective budget observed 2026-12-22 before reserve | 28.730 | 71.54 GiB | 1,112,881,587,537 B | 92 |
| Same effective budget after the proposed reserve | 26.730 | 60.54 GiB | 1,103,217,911,121 B | 89 |
| Minimum effective budget before reserve for this Pod | 33.25 | 88 GiB | 10 GiB | 4 |

The measured budget falls short by 4.52 CPU and 16.46 GiB after reserve.
It also falls short without reserve. Worker 01 had enough measured
capacity after reserve, but the hostname constraint and its disposable
scratch role exclude it. The aging observer leaves the source outside
the eligibility clock at the measured budget, and the wake planner
does not wake a worker for it. A local capacity regression exercises
each of the four minimum resource boundaries and starts the clock only
when Worker 02 meets all four.

A registered Deployment must use the `Recreate` strategy. With one
replica, a rolling update keeps the old Pod until its replacement is
Ready, while the old Pod still holds the only aging grant and its quota.
The replacement can then stay gated indefinitely. The same single grant
means a second registered Pod or a gated native Job gets no starvation
protection while an admitted Deployment Pod runs. Native Jobs that fit
are still released to the standard queue.

Keep the Deployment registration empty until an approved producer
fits after platform commitments and reserve. For this unchanged shape,
require a fresh Worker 02 measurement at or above all four minima.
A changed request, placement or producer needs its own review.

## Contention smoke and rollback

Use a dedicated approved proof identity, fixed reviewed image digests,
run-owned object UIDs, and an independent protected runner. Record the
matched queue, worker, flavor, resource usage and admission generation
for every proof object. Unrelated jobs, stale capacity, a paused host,
missing application attestations, queue changes, unreviewed storage state
or a missing owner-isolation check stop the run. The existing standalone
`scripts/kueue-acceptance.py` rejects Cohort configurations. Use the
isolated contention and aging harnesses to rehearse the same manifests and
queue policies before any approved live test.

Test each worker separately with side-effect-free standard work consuming
its reviewed standard quota. Show another standard request stays pending
while grouped Chat, Studio web and the separate generation Pod receive the
protected flavor, start, and complete bounded requests. Verify no running
standard Workload is evicted, compare samples with declared limits, verify
untested services and the peer worker remain available, and confirm
cleanup releases all proof reservations. Test wake on a separate approved
path. A quiet-window test with an awake worker cannot establish wake
behavior. For aging, keep a stream of smaller work arriving while an
eligible large candidate waits. Verify standard headroom is transferred
only on the selected worker, exactly one source UID completes, all
unrelated work keeps running, alerts report blocked resources, and the
reserve returns after completion or cancellation. A CPU-only synthetic
fixture does not verify real application startup.

Restore StrictFIFO first if backfilling fails. Disable new producer
entries and let running work and protected reservations finish. Keep the
grant, Cohort, admission policies and lanes until each held lane's observed
generation and reservation inventory show it is clear. If reverting
shared capacity, hold the main queue, pause its shared writer, zero the
Cohort and borrowing limits under the guarded maintenance plan, and verify
the main queue is detached before the standalone writer can advertise
nominal quota again. If reverting interactive headroom, close producer
opt-in and drain any protected reservations, set the reserve to zero with
aliases still installed, then verify standard quota recovers. Remove
aliases after the producers no longer carry the toleration and no
reservation refers to aliases. Follow the application-specific rollback
before moving any existing owner. Never use `HoldAndDrain` for this rollout.

[Isolated contention](../../prototypes/kueue-contention/README.md) ·
[Aging rehearsal](../../prototypes/kueue-aging/README.md) ·
[Dispatcher rollout](gemini-backlog-dispatcher.md)
