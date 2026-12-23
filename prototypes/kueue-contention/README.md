# Isolated interactive contention suite

This suite supports #461 and #441. It starts a disposable two-worker kind
cluster, installs the pinned Kueue manager, and renders the real queue and
admission policies. The Chat and Studio fixtures reuse the candidate producers'
role labels, scheduling gates and interactive resource requests and limits. It substitutes
the runtime processes with deterministic Python fixtures and omits the real
images, identity volumes, provider credentials, application databases and
ingress. It uses the coordinator's wake selection, quota partition, reservation
budget and AdmissionCheck functions with simulated worker readiness.

## Run locally

Use Docker, kind v0.31.0, Helm and uv. Pass a candidate checkout that contains
the protected flavor implementation (#500), grouped Chat producer (#501),
portable Gemini templates (#506), native Job admission (#507) and the aging
enforcement fixture (#511). Missing
contracts stop the run. The checkout can be a separate reviewed integration
worktree. The script uses its own kubeconfig and loopback API, verifies the
local kind identity and Kueue manager, and cleans up the cluster it created.

```sh
prototypes/kueue-contention/run.sh /path/to/candidate > contention.json
prototypes/kueue-contention/run.sh --aging /path/to/candidate > aging.txt
```

Use `--scenario worker-02-saturated` after the checkout path to run one case.
Progress and setup logs go to stderr. The JSON report contains relative
application-to-queue, reservation, admission, first-response, readiness and
release observations. Polling intervals and Kubernetes startup affect the
measurements. Runtime pressure is sampled from kubelet summaries after startup,
and Kueue reservations are tracked across polling samples. Cold wake timings
measure the simulation only. A report marks scenarios that fail and those it
could not reach.

## Scenarios

| Scenario | Expected evidence |
| --- | --- |
| Priority only | Standard work fills the one eligible worker. Chat stays pending with no protected quota. The fixture releases standard Pod output and verifies the older pending sync task completes. |
| Worker 02 saturated | ARC-light, compression and sync fill standard capacity. Grouped Chat, Studio web and generation run on protected capacity while another sync Job waits. Both Chat components are ready. Existing Pods complete in place and retain the expected fixture output. |
| Worker 01 only | One eligible worker runs compression, sync and the interactive roles while its peer is unavailable in the simulation. |
| Both awake | An unpinned ARC fixture spills to 01 after 02's standard quota fills. Chat and Studio still run together with saturated standard work on 02. |
| Both asleep | Simultaneous standard and interactive demand generates one simulated wake, on 02. Admission waits for simulated readiness. Replaying the persisted wake selection creates no duplicate wake. |
| Scratch pressure | The feasibility policy refuses a Job above the reviewed worker profile. A valid Job stays pending without a wake until enough worker-local standard scratch becomes available. |
| Bounded image burst | A synthetic queue of 100 items drains through bounded native Jobs under a running ARC-shaped fixture and protected interactive work. The real dispatcher window calculation reads observed Jobs and Kueue reservations. Check queue ages and no eviction, then release the original CI Pod intact. |

The 2 CPU, 4 GiB RAM, 6 GiB scratch and four-Pod protected allowance is a
synthetic test envelope. ARC memory and scratch requests come from the checked-in
light runner catalog. The suite halves ARC's requested CPU and caps the
compression request at 1.5 CPU so the isolated fixtures fit a four-core host.
The interactive shapes, including grouped Chat init requests, come from the
rendered candidates. Ordinary Pods use bounded scratch. Batch
fixtures write and verify 2 MiB before completing. The synthetic web and
generation path checks foreground HTTP and repeats a request ID to verify one
fake execution. Server-side negative controls deny background priority spoofing. When the
protected-headroom authorization policy is present, the suite also checks
that ordinary ARC Pods and Gemini Jobs cannot use either an exact or a wildcard
toleration. A local run can report this boundary as blocked. The hosted
check requires all four denials.
The final cleanup checks that Kueue returns to zero reservations.

## Bounded image burst

Run the focused scenario with `--scenario bounded-image-burst`. The test
models 80 compression and 20 sync items in four-item batches. It submits
actual suspended native Jobs using the checked-in dispatcher role/window
decision, based on real Kubernetes Job and Kueue Workload snapshots.
The fixture uses two compression slots, one sync slot, and the one-waiter-per-role
constraint. A clock-driven shadow replay uses the observed reservations and the
synthetic worker envelope to verify both unreserved and eligible age series
and the configured missed target. It checks that the unreserved series clear
after drain. The modeled headroom is 2 CPU, 11 GiB RAM, 9 GiB scratch and
three Pods.

At candidate revision `087ef70`, the burst drained in 150 seconds with 20
completed compression Jobs and five sync Jobs. The observed peak was two
waiting Jobs and two compression plus one sync Jobs outstanding. The oldest
unreserved Job waits reached nine seconds for both roles. Protected Chat
and Studio served fixture responses during saturation. The held CI Pod
completed with the same UID and verified output. No eviction occurred, and
cleanup found zero Workloads and reservations. Advancing the shadow clock
1,800 seconds produced 1,800-second eligible gauges for both roles and
selected worker 02 with CPU, memory, scratch and Pod capacity blocking the
oldest request. The separate protected aging replay passed, as did the
same-run scratch-pressure case.

The backlog and worker outputs are synthetic. This test does not run GitHub
dispatch or a runner registration, durable database claims, remote
throttling, or the real provider. It complements the separately run protected
aging fixture and does not give oversized AI requests access to the native
Gemini-only aging lane.

## Remaining cutover evidence

The hosted workflow stays independent of homelab runner admission. Draft PRs
can wait for the candidate dependencies. The workflow runs when a matching PR
is ready for review or an operator dispatches it on a candidate ref.

The hosted workflow runs the [aging fixture](../kueue-aging/README.md) in a
separate kind cluster for worker-local aging and mixed-size backfill. Rehearse actual gateway fencing, coordinator
restart and persisted ownership, service startup and sustained pressure with
the reviewed workload images and measured worker budgets. Verify the
protected-toleration authorization during the protected deployment. The fixture
uses the exact tolerations rendered by the opt-in grouped Chat and portable
Studio producers. Provider idempotency is in-memory here.
Production provider deduplication, durable output recovery, and physical boot
and wake remain separate checks. Keep #461 open until the required cutover
evidence is recorded.

## Local integration result

All six cases passed with Kubernetes 1.35.0 and Kueue 0.19.6 against a
local candidate assembled from #500, #501, #506 and #507. Under worker 02
saturation, the first fake responses arrived 4.5–5.5 seconds after submission.
The peak reservations on 02 were 3.45 CPU cores, 7.875 GiB memory,
9.75 GiB scratch and six Pods. The completion and cleanup checks passed.
Both the cold-demand and scratch-recovery cases requested one simulated wake,
on worker 02. The separate #511 replay also passed its UID fence, worker-local
drain, overflow, protected admission and quota restoration assertions.
A focused run with the candidate authorization policy also passed the four
standard-workload denials and admitted all protected interactive Pods on 02.
These measurements reflect the fixture resource envelope.
