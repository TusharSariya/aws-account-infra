# Interactive headroom in one ClusterQueue

Review prototype for #459, #488 and #441. It uses the Kueue chart and controller
pinned by the repository. The fixture capacities are synthetic.

Each physical worker has two ResourceFlavors in the same ClusterQueue. Both
flavors select the same worker. The protected flavor has a Kueue-only
`NoSchedule` taint. Authorized interactive Pods tolerate it. Standard Pods
cannot, including through an empty-key `Exists` toleration. The taint is
configured only in the ResourceFlavor. Both flavors account for CPU, memory,
ephemeral storage and pod slots in one resource group. Standard work keeps
one priority and the existing non-preemption behavior. Interactive work can
use spare standard quota when its protected flavor cannot fit the request.

With the original single flavor per worker, a priority change can order pending
work but does not stop standard reservations from using the entire worker
budget. A second ClusterQueue or a synthetic extended node resource is
unnecessary for the tested policy. Extended resources would also need
class-aware accounting and a corresponding Kubernetes scheduling contract.
Kueue AdmissionChecks operate after quota reservation.

See [Kueue ResourceFlavor taints][flavors] and [ClusterQueue quota][queue].

## Reproduce locally

Run from the repository root. The harness expects a fresh disposable kind
cluster and checks its context name and the installed controller image.
It creates objects in the local sandbox and leaves them available for inspection.

```sh
scratch="$(mktemp -d)"
kind create cluster --name headroom-459 --kubeconfig "$scratch/kubeconfig"
helm install kueue oci://registry.k8s.io/kueue/charts/kueue --version 0.19.4 \
  --kubeconfig "$scratch/kubeconfig" --kube-context kind-headroom-459 \
  --namespace kueue-system --create-namespace --wait \
  --values config/environments/kubernetes/homelab-ci/kueue-values.yaml
python3 prototypes/kueue-headroom/check.py --kubeconfig "$scratch/kubeconfig"
```

The harness checks Kueue reservations, including flavor assignments for all
four resources, against two asymmetric worker profiles. Its node selectors
represent the two workers. They do not match the sandbox node, so the workload
containers never run. The test covers the priority-only control, a wildcard
bypass with the guard absent, producer identity, denial of prebinding,
standard saturation, interactive reservations on both profiles, capacity
closure and recovery, and rollback. It uses server-side Pod admission and
RBAC checks for direct binding and Workload creation. The fixture authorization
policy gives a test service account permission to submit Pods directly.

## Worker measurements

Read-only snapshot on December 22, 2026. Allocatable comes from the Node
status. Requests and limits come from the active Pod specifications. The
worker-02 kubelet summary supplied an idle observation.

| Worker | Allocatable CPU | Allocatable memory | Allocatable ephemeral storage | Pod slots |
| --- | ---: | ---: | ---: | ---: |
| 01 | 37.95 | 114793124 KiB | 306828856017 bytes | 110 |
| 02 | 37.95 | 98278088 KiB | 1157142799697 bytes | 110 |

| Active Pod on 02 | CPU request / limit | Memory request / limit | Ephemeral-storage request / limit |
| --- | ---: | ---: | ---: |
| LiteLLM | 100m / 1 | 256 MiB / 1 GiB | 256 MiB / 1 GiB |
| Open WebUI | 100m / 2 | 1152 MiB / 2 GiB | 512 MiB / 2 GiB |
| Gemini web | 500m / 2 | 1 GiB / 4 GiB | Unspecified |

Open WebUI's two sequential init containers declare 25m / 48 MiB / 32 MiB
and 25m / 32 MiB / 96 MiB requests. Their respective limits are
500m / 128 MiB / 64 MiB and 500m / 64 MiB / 128 MiB. The app container's
request and limit exceed either init container in each dimension. No
sidecar was present in the three sampled Pods. Together the observed Pods
request 700m CPU, 2432 MiB of memory, at least 768 MiB of scratch and three
slots. In one idle sample they used about 13.3m CPU, 2.06 GiB of memory
working set and 99.7 MiB of ephemeral storage. No queued generation Pod was
observed. Workload startup peaks and actual generation demand remain open
inputs to per-worker production sizing.

### Startup sizing and usage sampling

Use the rendered Deployments from the Chat and Gemini releases to calculate one
startup Pod per producer. The grouped Chat render counts Open WebUI and
LiteLLM once and reports the zero-replica standalone LiteLLM rollback template
as retired. The report shows declared resources, effective init and sidecar
peaks, emptyDir limits, and the desired replica count. A null effective limit
means a container did not specify a limit for that resource.

```sh
uv run --with PyYAML==6.0.3 python scripts/kueue-headroom-measure.py \
  --synthetic --manifests "$CHAT_RENDER" --manifests "$GEMINI_RENDER"
python3 scripts/kueue-headroom-measure.py \
  --kubeconfig "$KUBECONFIG" --context "$CONTEXT" --samples 12 --interval 5
```

Use `--synthetic` for staging fixtures. Live sampling uses Kubernetes get
requests for the worker allocatable values, the selected Pods and the kubelet
summary. It emits only resource facts. It tracks per-worker maxima and
separates maxima from samples where all four roles had fresh metrics on the
same worker. CPU uses the kubelet's sampled rate, memory is working set, and
scratch is ephemeral storage usage. Correlate the sampling window with a
recorded startup and generation run before using it for production sizing.

On December 23, 2026, the #501 grouped Chat and #506 portable Gemini synthetic
renders totaled 1.2 CPU, 3.375 GiB memory, 4.75 GiB scratch and three Pod slots
at startup. The respective totals for the per-Pod limits were 7 CPU, 11 GiB
memory and 9 GiB scratch. In a separate three-sample read-only observation,
worker 02 ran the existing Chat and Gemini web Pods. Its observed maxima
were 13.1m CPU, 2.092 GiB working set and 100.62 MiB scratch. Worker 01 had
no matching Pods and neither worker had a Gemini generation Pod. There was
no sample with concurrent usage from all four roles.

## Production integration for review

- Keep the current worker preferences and storage ownership. Any work on
  worker 01 must meet the disposable overflow policy. Bind protected
  tolerations to approved producer identity, queue and priority classification.
  Validate at the producer and Pod API boundaries. For controller-created
  Pods, authorize the controller and validate its source objects. Deny
  direct binding and direct Workload creation to producer accounts. Include
  wildcard and exact tolerations, class-label spoofing and missing labels
  in rollout tests.
- Use one writer and patch both flavors for each host together. Calculate
  the partition from effective capacity after platform reservations and
  filesystem headroom. Map the two flavors back to one host for admission
  checks, wake/drain, and accounting. Subtract platform commitments once
  and charge Kueue-reserved Pods to their assigned flavor once. Existing
  reservations remain obligations while Pods are pending or the worker is
  sleeping. Close both flavors on absent, stale, or paused capacity.
- A downward revision may leave nominal quota below running reservations.
  Keep those reservations and account for them before reopening either
  flavor. Before increasing one side after a reduction on the other side,
  confirm Kueue has applied the reduction and account for reservations
  taken under the previous quota. If occupancy already exceeds effective
  capacity, close new admissions while existing workloads finish. Evaluate
  scratch forecasts against fresh measurements.
- Measure the final startup shape and verify it fits one worker's fully
  protected baseline at a time. Keep existing covered platform commitments
  in their existing budget until the producers actually move under Kueue.
  Verify remaining standard envelopes against the reviewed runner and Argo
  templates with #463, including exceptions, before changing quota. An
  oversized standard Pod can still block StrictFIFO, so producer validation
  must prevent persistent infeasibility. Coordinate #464 so aging only
  protects the resources still needed on the selected host.
- Stage closed protected flavors first. Review and verify the paired quota
  partition before moving production producers. Roll back by holding new
  submissions and letting protected reservations finish, then restoring the
  original quota and producer configuration. Validate with both measured
  worker profiles, near-full scratch, independent pauses, stale samples,
  standard saturation and concurrent interactive startup before activation.

[flavors]: https://kueue.sigs.k8s.io/v0.20/docs/concepts/resource_flavor/
[queue]: https://kueue.sigs.k8s.io/docs/concepts/cluster_queue/
