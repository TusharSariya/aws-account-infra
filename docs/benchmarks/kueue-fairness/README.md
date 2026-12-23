# Retained compute fairness rehearsal

This isolated rehearsal covers the Kueue ordering and CI protection portion of #462. It uses the checked-in admission policies and Kueue v0.19.6 on a fresh Kind v1.35.0 cluster. Its single synthetic worker has a quota of 1 CPU, 1 GiB RAM and 1 GiB scratch. Sleep-and-exit containers represent ARC-shaped plain Pods and native Gemini compression and sync Jobs. A short-lived Open WebUI Deployment exercises interactive queue priority. The fixture uses public images and sends no external application requests.

## Reproduce

Supply the pinned `kueue-0.19.4.tgz` artifact downloaded by `scripts/homelab-ci.py setup`. Run from the repository root on a host with Docker, Kind, kubectl, Helm and uv.

```sh
uv run --with PyYAML==6.0.3 python scripts/kueue-fairness-kind.py \
  --kueue-chart live/kubernetes/homelab-management/.terraform/kueue-0.19.4.tgz \
  --output /tmp/kueue-fairness.json
```

The script creates a dedicated cluster and kubeconfig, and deletes that cluster on exit. Existing cluster contexts are outside its scope. Every timestamp ending in `_ms` is an observation relative to the start of its scenario. Wait is the difference between `submitted_ms` and `admitted_ms`. Allow for the 250 ms polling cadence and Kubernetes reconciliation time. These are queue and fixture measurements. GitHub dispatch delay, app execution latency, and physical wake are outside the trace.

## Observed results

The [sanitized trace](queue-trace.json) was captured against the merged Job admission and wake policy at `daff502`. Running CI completed with its original Pod identity and completion output. The rehearsal observed no Kueue eviction, scheduler priority change or priority boost. The queue ended with zero pending and zero reserving workloads.

| Scenario | Admission order after the blocker | Submission-to-admission wait |
| --- | --- | --- |
| StrictFIFO, equal sizes | Interactive, compression, CI, sync | 25.17 s, 60.39 s, 65.00 s, 68.58 s |
| StrictFIFO, mixed sizes | 900m compression, 200m sync | 15.25 s, 21.05 s |
| Raw BestEffortFIFO, mixed sizes | 200m sync during the 700m CI run, then 900m compression | 0.10 s, 16.35 s |

The three standard roles resolved the explicit Kueue class at value zero. Interactive resolved value 1000 and took the first release of quota after CI completed. The equal-size standard waits include deliberate interactive cancellation and its Pod termination grace period. Those waits are observations from this fixture and do not establish operating bounds.

In the mixed-size cases, the large request fit the worker when alone. StrictFIFO held the smaller request behind it. BestEffortFIFO placed the smaller request in free quota while the original CI Pod continued. The API separately denied a request for 1,001m CPU on the fixed 1,000m profile and a forged interactive label in the CI queue. The BestEffortFIFO result isolates the ordering change. Age-based protection is covered by #464 and was absent from this scenario.

## Diagnosing stuck work

Use the shared queue status workflow and the Kueue Workload conditions to locate a delay. Compare the workflow dispatch time with Pod creation for ARC. For Gemini, compare the durable request record with Job creation, Workload creation and the quota reservation. Inspect the resolved workload class, eligible worker profile, admission-check state and current reservations.

- A request exceeding every eligible profile must be resized or split. The admission rejection should identify the resource or placement constraint.
- A feasible request with no current quota should wait for an eligible worker or an existing reservation to release. Check whether the worker is intentionally unavailable before treating the wait as starvation.
- With sustained smaller admissions and repeatedly missed quota for a feasible head request, capture the aged request, worker, current reservations and active protection status before modifying policy. Preserve runner execution and let normal completion release quota. If protected backfill behaves unexpectedly, review the [StrictFIFO rollback procedure](../../homelab-kueue.md#interactive-priority-rollout).

## Cutover gates

The single-worker rehearsal checks ordering and absence of eviction under its declared quota. #461 covers worker topology, wake and interactive readiness. #464 covers durable age and worker-local headroom under sustained arrivals. Run the combined profiles before claiming bounded progress under saturation. Review a maximum wait for each class against measured demand and protected capacity. Dashboard and alert acceptance require class-level oldest eligible age, throughput, Kueue wait, GitHub dispatch delay and released reservations from that combined profile.

The 100-image burst, remote throttling, durable retry, publication deduplication and production CI telemetry remain integration gates. Include the live verification in #454 and the cutover evidence in #453.
