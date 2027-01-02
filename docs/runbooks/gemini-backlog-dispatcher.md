# Gemini backlog dispatcher

The dispatcher is a disabled-by-default, one-shot CronJob on the laptop control plane. It uses the existing coordinator image, with a PostgreSQL CLI for the read-only backlog query. It makes at most one submission per minute. The CronJob uses the Kubernetes same-schedule concurrency and start-deadline controls. [Kubernetes CronJob reference](https://kubernetes.io/docs/concepts/workloads/controllers/cron-jobs/) The first trial asks for 50 millicores and 48 MiB on the laptop. Confirm the actual footprint before enabling it.

The dispatcher creates suspended Jobs only. It uses its own projected Kubernetes service account token and has no privilege to patch or remove Jobs, change quota, or call the power controller. The native Job admission policy enforces the worker identity and Kueue class. The existing Kueue and power coordinator retain queue ordering, reservation, placement, and wake ownership. The dispatcher checks reviewed potential per-worker limits before submission. It leaves dynamic quota decisions to Kueue, including runtime zero quota while both workers sleep.

## Activation prerequisites

- Use the private Studio images and reviewed Helm Job templates. Obtain the template ConfigMap UID, Studio source revision, and SHA-256 of the exact `compression.json` and `sync.json` data values. Store those three pins in the dispatcher values using a reviewed configuration change.
- Provision the environment-specific backlog-observer database role with the [`gemini-schema` workflow](../../platform/databases/README.md#gemini-schema-and-backlog-login), which grants only the aggregate view. Mount its session pooler URL and CA certificate as `url` and `ca.crt` keys of the observer secret on the control plane. The dispatcher verifies the pooler hostname and serves no HTTP endpoint.
- Verify native Job admission and the active `homelab-background` LocalQueue. Set potential profiles from reviewed measurements, including CPU, memory, ephemeral storage and pod count. Start with at most two outstanding compression Jobs and one sync Job. Keep the template's four-unit batch bound. The positive limits are trial values.
- Preserve `gemini-dispatcher-state` across deployment changes. Argo uses server-side apply for it and leaves the runtime-owned data field out of the desired object. Verify a no-op sync preserves its data before admitting any real work.

## Reconciliation

Every pass validates the two role counters and a shared database sample timestamp. Unknown or stale observations produce no Jobs. The dispatcher checks live Jobs and their Kueue Workload reservations by Job UID. It caps suspended unreserved Jobs at one per role and two total. It charges current Jobs toward the remaining role backlog and prefers the oldest eligible backlog. Finished or cancelled Jobs are observed without changing their objects. Failure or cancellation causes exponential backoff before another intent.

Before submitting, the dispatcher persists an intent containing a stable name using a resourceVersion compare-and-swap on the state ConfigMap. An uncertain submission is reconciled against the API and retries the same name inside its submission window. An unconfirmed expired submission requires operator reconciliation. Review both the Job and its Kueue Workload before modifying state. The controller neither deletes Jobs nor resets unknown state.

Suspended Jobs have no running workload deadline until admitted. [Kubernetes Job suspension](https://kubernetes.io/docs/concepts/workloads/controllers/job/#suspending-a-job) An aged suspended Job is reported and remains charged against its cap. No automatic cancellation races a new Kueue reservation. Normal Kubernetes TTL cleanup handles completed and failed Jobs. During rollback, suspend the dispatcher first. Preserve job receipts and the state ConfigMap while existing Jobs complete or go through the reviewed operational cancellation procedure.

Output is aggregate JSON with application age, runnable work, delayed retries, active leases, retained successes and failures, outstanding Jobs, and waiting and running ages. The cold-start trial must record queue wait distributions, run times, resource peaks and idle return under both workers and real ARC contention. The synthetic checks validate control behavior without making those measurements.

## Optional native aging

Keep `geminiDispatcher.nativeAging` off until the shared Cohort, native aging admission policy, and retained-host coordinator are active together. The dispatcher refuses to attach an aging gate unless it observes the Cohort, the exact grant binding and the standard-release policy. It keeps the same gate choice in a persisted create intent. While a grant is active, submissions pause and related Job and Workload reservations remain charged.

The coordinator releases one ordinarily fitting Job after charging earlier eligible demand and reservations. It leaves that Job in the priority-zero background queue. A blocked Job stays gated while it ages. Only the coordinator can change its queue or remove its gate, and the protected handoff still binds both UIDs. Neither path suspends an already running Job.

The isolated Kind fixture in `prototypes/kueue-aging/check-dispatch.py` requires a fresh cluster named `gs-native-dispatch`, Kueue 0.19.6, an opt-in queue chart render, and the portable Studio chart render with the two JSON templates. Use a dedicated kubeconfig and an unused journal directory. It substitutes a BusyBox command for the private Studio payload. It verifies real native Job creation and unsuspension, normal release, a blocked aged request, preservation of its existing competitor's reservation, cancellation, grant reclaim, and a distinct replacement. It does not exercise real Studio image transfers or measure host wake or storage latency.
