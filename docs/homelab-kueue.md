# Shared homelab compute

## Policy and ownership

As of 2026-09-17, repository variable `CI_EXECUTOR=talos` makes the server the default for routine CI, at the owner's explicit direction. PR #87's failed workflows were retried after this change. Independent bootstrap/recovery jobs retain their hosted or Mac execution paths. Earlier rollout acceptance requirements below remain historical evidence requirements; changing the routing does not mark unobserved scenarios complete.

Kueue admits declared CPU, memory and ephemeral-storage requests against `homelab-compute`. Dynamic quotas reflect each retained worker's observed allocatable resources and protected platform reservations. Worker 02 is the default preference, with worker 01 available when eligible. The laptop admission check holds reserved work until its assigned worker and dependencies recover. Utilization does not affect reservations.

Kubernetes schedules admitted Pods and enforces limits. The AI lifecycle controller owns desired state, replicas, draining, idle shutdown and storage protection. ARC 0.14.2 owns disposable runners; Argo owns workflow execution. Platform controllers, DNS and operational commands stay outside Kueue.

AI retains 31.25 CPU / 77 GiB and its existing volumes. Each complete runner Pod reserves/limits its reviewed catalog CPU/RAM/scratch budget. Multiple disposable runners share admission, with zero idle runners and no ARC maximum. The shared scratch quota is 240 GiB. Trusted privileged runner/Docker containers use no host filesystem, host socket or host namespace mounts. GitHub fork PRs never run on Talos. The existing App registration key is not mounted into runner Pods; the runner service account has no Kubernetes API token.

## Interactive priority rollout

The management release provisions both application LocalQueues in `homelab-services` against the existing `homelab-compute` ClusterQueue. Kubernetes uses the zero-valued `homelab-nonpreempting` PriorityClass for newly queued compute Pods. Kueue uses a separate `kueue.x-k8s.io/priority-class` label for ordering. Both Kubernetes scheduler preemption and Kueue preemption are disabled for this compute path.

| Work | LocalQueue | Kueue class | Value |
| --- | --- | --- | ---: |
| Open WebUI, LiteLLM, Gemini web and generation | homelab-interactive | homelab-interactive | 1000 |
| Gemini compression and sync | homelab-background | homelab-compute | 0 |
| ARC runners, Argo execution and existing AI batch | ci, argo, ai | homelab-compute | 0 |

1. Apply the Kueue management release through the protected management workflow before enabling application producers. The management preflight requires idle runners. Verify both LocalQueues, the two workload classes, the scheduler class and the matching admission policy bindings. Check Kubernetes admission policy type-checking warnings and the Kueue webhook health. Existing producers using the old standard label may finish and release quota during the transition.
2. Add the queue and workload class labels to the approved Deployment and Pod template, select the dedicated service account for that app and set the scheduler class on the Pod template. Declare positive CPU, memory and ephemeral-storage requests on every container. The queue is assigned at Pod admission. Supported owners are the trusted release and standard Deployment/ReplicaSet controllers. System services, gateways and maintenance retain their existing unqueued paths.
3. Before moving an existing app, stop its producers through the existing ownership and drain flow. Activate producer changes in the protected app release once the management checks pass. Workloads of equal priority normally keep creation-time ordering. Under StrictFIFO, an eligible head that temporarily cannot fit blocks later work. GitHub's upstream queue continues to decide which jobs it dispatches to ARC. Kueue ordering starts when ARC submits an in-cluster workload.
4. Leave `strategy: StrictFIFO` active until #463 and #464 pass and the #255 starvation regression has evidence. The chart rejects BestEffortFIFO unless the reviewed configuration also sets `backfillSafeguardsReady: true`. Enable both in the same management release as the safeguard. Check the selected class and value on each live Workload, verify an eligible newer interactive workload wins the next suitable quota before a standard waiter, then verify running CI continues without eviction.

Restore StrictFIFO by setting `strategy: StrictFIFO` and `backfillSafeguardsReady: false` through the same protected management release. To roll back an application producer, drain it and scale its queued Deployment to zero first. Then remove the queue and class labels through the trusted app release while it stays stopped. Verify its previous Workloads and reservations have released before reopening the old producer path. Retain the management release and its classes during application rollback so existing runner and Argo templates can still create Pods.

## Bounded Gemini background Jobs

The Kueue management release registers the native Job integration. The Job webhook acts on queue-labeled Jobs in `homelab-services`. Existing unlabeled operational Jobs and existing plain Pod producers keep their current admission paths.

`geminiJobs.enabled` in `pool-values.yaml` defaults to false. The policy blocks new managed Jobs until the protected configuration enables it. Review the durable worker and dispatcher releases together before enabling submissions. The dispatcher identity is `homelab-platform/gemini-dispatcher`.

Each submission uses a stable `gemini-compression-` or `gemini-sync-` Job name, the matching worker service account and the `homelab-background` queue with workload class `homelab-compute` at value zero. Set the Kueue labels on the Job metadata. The Job starts suspended. Only Kueue may unsuspend it and inject the selected worker. A waiting Job has no Pod to acquire application leases. Each submission reserves one execution attempt, lasts no more than 900 seconds after it starts, and sets a cleanup TTL of 300 to 3600 seconds. The durable dispatcher owns retries and deduplication.

To pause submissions or roll back the producer, disable the dispatcher and set `geminiJobs.enabled: false` through the protected management release. Kueue can finish or release existing reservations while the gate is closed. Keep the Job integration enabled until outstanding work has drained.

## Staged interactive headroom

The queue chart defaults to disabled and empty. The management staging
configuration enables the flavors and authorization with an empty
`interactiveHeadroom.byWorker` map. The aliases publish zero quota when staged.
Protected flavors use the same host selectors and admission check as the
standard flavors. The configured headroom divides each worker's existing
effective CPU, memory, ephemeral storage and pod slots. It changes neither
worker placement eligibility nor disk ownership.

Wake planning applies the same partition after clamping each worker to its
reviewed eligibility, current allocatable values and measured budget. An
interactive PodSet can use protected capacity when its queue, priority and
toleration match. Standard work uses the remaining flavor and can still
prefer an awake worker when it fits there.

Grouped Chat checks the full Pod request and existing reservations before
pinning a stopped Deployment to a worker. It prefers an eligible awake
worker with a fresh capacity sample. A sleeping target must have a safe
pre-sleep budget. The resulting Kueue Workload remains responsible for the
cold-wake request. If a grouped startup waits five minutes before submission without new gateway
activity, the coordinator retires the pending startup, records the consumed
activity and releases the temporary startup fence. Changing an
existing Chat owner still requires confirmed isolation.

After a 20-minute startup timeout or a selected worker shutdown request,
portable Studio stops requesting that startup and keeps the generation
and predecessor in its placement journal. A new gateway request can
retry the same pair even if the first web process committed ownership
before becoming ready. A different owner still requires verified physical
isolation and retirement of the former Pods. Gateway completions and
drain telemetry do not count as a new request.

When Studio retires an interrupted start on a powered worker, it waits
for the current generation and active roles to acknowledge drain before
scaling them down. It releases its own temporary gateway drain after
Kubernetes observes the scale-down and the associated Pods and Kueue
reservations retire. Keep the journal and existing maintenance holds
while investigating an unavailable drain acknowledgement.

Deploy the alias-aware coordinator before introducing the closed protected
flavors. The flavor opt-in installs admission policies for Pod and producer
templates, including native Jobs and ARC runner templates. A trusted release
may add the exact toleration to an approved interactive Deployment. The
`interactiveHeadroom: true` app value enables it for grouped Chat or for
portable Studio web and generation. Enable it only after the protected
flavors and their admission policies are in place. Deployment and ReplicaSet
controllers carry it through to the Pod. The
policies reject the reserved key and matching wildcard tolerations for
standard work. Argo's plain-Pod admission checks the generated Pod before
Kueue can reserve capacity for it.

Keep per-worker profiles empty while verifying the policies and supported
producers. Inspect or drain queued work created before the policy was
installed because Kubernetes does not revalidate existing objects. Verify
the existing direct Workload and binding controls. Before assigning measured
profiles, verify
the actual startup requests and peaks, class-aware wake and feasibility,
large waiting work, and allowed overflow on worker 01. The initial sizing
and fixture evidence are tracked in #459 and #492.

When reviewed headroom is configured, admission subtracts it from the
durable maximum for standard PodSets before reservation. Interactive
PodSets with the exact protected toleration may fit either whole flavor.
Busy, sleeping, maintenance and stale observations continue to affect only
dynamic admission and wake. The offline ARC and Argo checks apply the
ordinary percentage to the benchmark after reserving headroom. The
reviewed large-job exception skips the ordinary percentage and still fits
inside the eligible worker's standard ceiling.

The coordinator waits for Kueue to observe a quota reduction before
transferring available quota to the other flavor. It considers current
reservations even when a flavor's quota has already dropped. If existing
reservations exceed effective host capacity, both flavors close to new
reservations. The existing physical capacity check still applies before
workload admission.

For rollback, stop new protected producer submissions and remove the
per-worker profiles while leaving the flavors installed. Wait for protected
reservations to finish and confirm standard quotas recover. Then remove
the protected aliases and producer opt-in.

See the [shared Kueue rollout](runbooks/shared-kueue-rollout.md) for sizing,
the staged apply and rollback sequence, and contention verification.

## Automatic platform recovery

The existing control plane runs on the Ubuntu laptop under `main-control-plane.service`. Both Proxmox workers have `on_boot=true`; retired source VM 100 remains stopped with autostart disabled. Worker 01 has 112 GiB of RAM. Its 31.25-CPU / 84-GiB compute pool plus 6.5-CPU / 24-GiB platform reserve fits the observed allocatable memory, which is checked before admission deployment. The laptop coordinator restores its saved platform journal before releasing admission. ARC listeners and other submission controllers stay on the laptop. The configurable idle threshold is currently five minutes; automatic shutdown is still in acceptance. See `docs/runbooks/automatic-server-power.md`.

## Historical initial rollout

Review three PRs in order: foundation; admission/runners; routing/acceptance. Keep AI off during migration and do not credit intermediate branch checks to a different source revision. Previous VM design/checkmarks are retained under the OpenSpec change's `evidence/pre-kueue-plan/`. Preserve all existing deployment logs and failed attempts.

1. Retire the old CI VM and restore worker RAM using the next section. Verify Pi-hole and actual allocatable capacity.
2. Deploy the independent CI/admission root with the hosted workflow or Mac path. Enroll the existing GitHub App privately. Existing application namespaces must already exist.
3. Deploy AI/lifecycle/Argo chart changes through the existing application root with AI off. New compute templates carry an admission gate even if Kueue has not yet installed its webhook. Operational templates have neither gate nor queue label.
4. The original rollout required complete live acceptance before setting `CI_EXECUTOR=talos`. The owner explicitly directed the default switch on 2026-09-17. Keep remaining live acceptance gaps recorded; do not treat this routing choice as proof they passed.

Changing `CI_EXECUTOR` is explicit; unknown values fail workflow runner selection. There is no automatic paid fallback. CI/admission bootstrap, Proxmox/Talos changes and worker/recovery operations never use ARC: they run on the macOS operator runner when `vars.CI_OPERATOR=mac`, otherwise hosted. Routine application-only/AWS deployments can use Talos; a combined Proxmox/Talos apply follows `CI_OPERATOR`. Required plan/apply/publish gates retain their conditions.

The required checks (`plan-gate`, `apply-gate`, `gitleaks`, `dependency-review`) and the `detect` jobs of `tofu-plan` and `tofu-apply` always run hosted, because a fix for the ARC runners must be able to pass them. Other selection, gating and validation jobs (`select`, `validation-gate`, `enable-auto-merge`, and the offline Kubernetes, main-platform and pilot validations) run on ARC through the same `CI_EXECUTOR` switch. The Pages deployment already follows the switch. Cluster-mutating bootstrap/maintenance jobs, the off-cluster Proxmox/Talos plans and a combined Proxmox/Talos apply form the operator class. They route through `vars.CI_OPERATOR`: `mac` selects the `[self-hosted, macOS, homelab-operator]` runner described in [the operator runner runbook](runbooks/mac-operator-runner.md), and every such job declares `environment: prod`, which is unrestricted because PR plans and apply-before-merge need it. A main-only `operator` environment is documented there as future hardening. The daily etcd backup and the `ci-runner-image` build stay hosted by design. Leaving either variable unset restores hosted execution as the fallback. `scripts/tests/test_ci_executor_routing.py` enforces this with an explicit, reasoned allowlist of operator, hosted-only and hard-wired ARC jobs.

## Historical retirement of the old CI VM

Do not repeat this migration: VM 103 now identifies worker 02 on secondary Proxmox. The following records the earlier primary-host CI VM retirement, before the two-worker layout.

The only retirement targets are `proxmox_virtual_environment_vm.ci_runner[0]`, its pinned `ci_ubuntu[0]` import, and the worker's exact 156-to-172-GiB RAM change. Existing backends and Talos disks/identities remain unchanged. Normal deployment guards reject deletion; the migration uses its dedicated guard.

- Quiesce old CI and record AI Off with no remaining AI Pods. Run `scripts/ci-runner-stop.sh` on `pve` through the existing verified administration SSH connection. It verifies VM name, MAC, RAM, CPU and disk before graceful shutdown; it never forces shutdown.
- Use a fresh private directory and existing Mac tool/credential enrollment. Run `python3 scripts/ci-runner-bootstrap.py plan --stage retirement --record-dir PRIVATE --kubeconfig KUBECONFIG`, review the saved-plan receipt, then the same command with `apply`. Every retirement plan/apply also verifies AI Off and an empty AI Pod listing. The guard requires exactly the identified stopped VM/image deletion and RAM restoration; stale/modified plans and other changes are rejected. If VM 103 was never created, do not manufacture a retirement receipt: verify the already-restored worker directly and retain evidence of absent resources.
- Run `python3 scripts/ci-runner-worker-maintenance.py --restore-for-kueue --record-dir NEW_PRIVATE --bootstrap-record PRIVATE/record.json --kubeconfig KUBECONFIG --talosconfig TALOSCONFIG`. It requires the successful retirement receipt and absent VM 103, drains/shuts down the worker gracefully, starts it, observes a new boot/lease and 172-GiB effective memory, then verifies Pi-hole over UDP/TCP. Failed shutdown never falls back to force.
- VM 103 and its laptop DHCP reservation were retired. The laptop network tools now refuse mutation; use `scripts/homelab-network-validate.sh` to verify the direct LAN.
- On `pve`, run `scripts/ci-runner-permissions-retire.sh` after VM absence is verified. It removes only dedicated CI ACL entries, retaining shared provider identities and the GitHub App/key. Role definitions without any grants carry no authority.

If retirement applies VM deletion/RAM configuration but fails only the pinned image deletion with `Datastore.Allocate`, use `scripts/ci-runner-retirement-recover.py --failed-record PRIVATE/record.json --record-dir NEW_PRIVATE --kubeconfig KUBECONFIG`. It checks the original guarded plan and exact live identities, removes only the checksum-verified image through existing root SSH and requires a fresh empty hardware plan. Retain the failed receipt; use the new recovery receipt for maintenance.

Do not enable the pool on a 156-GiB worker. `scripts/kueue_capacity.py` checks actual allocatable against the 31.5 CPU / 144 GiB pool plus a reviewed 6 CPU / 24 GiB platform reserve. It includes restartable init containers and Pod overhead in observed platform requests. If the check fails, inspect and review the budget; do not silently shrink it or disregard platform reservations.

## Independent bootstrap and recovery

Management state root: `live/kubernetes/homelab-management`; S3 key: `kubernetes/homelab-management/terraform.tfstate`. Nexus remains in `live/kubernetes/homelab-ci` with its original backend. Existing release state was transferred with private backups; source removed blocks use `destroy=false`. `deploy-units.json` marks it outside the general matrix because `.github/workflows/homelab-ci-admission.yml` exclusively owns its hosted plan/apply flow. The workflow uses the existing `prod` environment, OIDC roles, Tailscale enrollment and original Talos identity. Dispatch `mode=apply` with `confirm=homelab-ci` only after review. It applies the exact guarded saved plan and requires a fresh empty post-plan. Plans/credentials remain private; only a non-secret receipt is uploaded. Bootstrap can run with ARC absent.

The Mac remains the recovery path when hosted allowance is exhausted. Keep the existing Mac bootstrap and original secret recovery procedures. Use the pinned repository OpenTofu/kubectl setup (`scripts/local_lifecycle_tools.py`), Helm 3.19.0 and `uv`; connect through the existing tailnet and original cluster identity. With an owned mode-0700 directory containing a mode-0600 `kubeconfig`:

```sh
uv run --with PyYAML==6.0.3 python scripts/homelab-ci.py setup
tofu -chdir=live/kubernetes/homelab-management init -input=false -lockfile=readonly
uv run --with PyYAML==6.0.3 python scripts/homelab-ci.py plan --private "$PRIVATE"
# Review the source/plan/capacity receipt before apply.
uv run --with PyYAML==6.0.3 python scripts/homelab-ci.py enroll --private "$PRIVATE" --app-json "$APP_JSON"
uv run --with PyYAML==6.0.3 python scripts/homelab-ci.py apply --private "$PRIVATE"
```

`APP_JSON` is an owned private file with exactly three string fields: `github_app_id`, `github_app_installation_id`, `github_app_private_key`. Recover the existing repository-scoped App/key; do not create a replacement App. Hosted enrollment takes the same JSON base64-encoded in protected secret `ARC_GITHUB_APP_JSON_B64`. It is applied directly as Secret `arc-runners/github-app`, never passed to OpenTofu values/state or job environments. Do not put key contents in command-line arguments or Git.

Every plan/apply rechecks AI termination, worker capacity and Pi-hole. Reuse no attempted receipt. Preserve failures before retrying in a new private directory. Applying this root never starts AI or switches routine routing.

## Status and cancellation

```sh
uv run --with PyYAML==6.0.3 python scripts/homelab-ci.py status --private "$PRIVATE"
python3 scripts/ai-control.py status --credentials "$LIFECYCLE_CREDENTIALS"
```

Queue order comes from Kueue's visibility API, not an estimate from CPU usage or creation timestamps. Status reports requested/reserved resources and workload conditions. AI's existing API states remain unchanged, with an added `queue` field and waiting reasons. Missing queue visibility is reported separately and cannot prevent Stop/Status. Read the current lifecycle revision before `start`, `stop` or `force-stop`; pass it with `--revision` using the existing API semantics.

Stop cancels a waiting start or drains running work. The lifecycle controller sets replicas to zero after draining; Kueue releases quota after it observes termination. Waiting does not count toward the configurable idle timer. Runtime template updates remain off-only. Kueue webhooks exclude operational Pods; lifecycle replica/annotation changes and off-template adoption also bypass Deployment webhook calls. New compute Pods require their queue, equal priority and Kueue's gate. Only Kueue may remove the gate. Oversized aggregate/init requests fail with a reduce-requests/review-budget message.

Argo admits each execution Pod independently. Reviewed smoke execution uses a 300-second process alarm after its container starts; time spent waiting for admission does not consume it. Future ordinary templates must supply an execution-only timeout too. Existing UTC schedules, suspended rollout default, `Forbid` and mutexes remain. Start/Stop/Force Stop/Status templates bypass the queue.

## Batch starvation protection trial

The queue continues to use `StrictFIFO`. The chart's `backfillSafeguardsReady` gate stays off until
the #463 and #464 safeguards and the #255 regression are verified.
Kueue's host-readiness check runs after quota reservation.
It cannot prevent a competitor from taking the last available quota. Keep
`strategy: StrictFIFO` in the pool values for rollback.

The planner records first continuous eligibility in the private coordinator
journal. For an observation-only trial, `capacity.pool.batchAging.observe`
opts the coordinator into durable eligibility tracking and logging missed
targets. It skips incomplete observations. The optional `thresholdsSeconds`
mapping accepts `select`, `protect` and `alert`. It selects a compatible, dependency-ready worker after 10
minutes and plans protection for the request there after 20 minutes. Free batch
capacity above the protected amount and all capacity on other eligible workers
remain available for backfill. At 30 minutes it records the blocking resources
in the journal. The planner accepts the standard budgets after interactive
headroom and excludes quota already claimed by Kueue from aging. It does not
write to the Kubernetes API or wake workers.

The [local Cohort prototype](../prototypes/kueue-aging/README.md) exercises
UID-bound protection against real Kueue quota accounting. It uses a separate
queue per protected worker. Adoption still requires integration with the
authorized producers and a decision between shared Cohort accounting and the
single-ClusterQueue partition from #492.

The retired Playground request in #255 was 31.35 CPU and 77 GiB. Its CPU request
exceeds the 31.25 CPU reviewed rollback quota by 100m. In the 2026-12-22
pre-headroom nominal quota snapshot, Worker 02 had 28.730 CPU and about 71.54 GiB.
Worker 01 had 37.830 CPU and about 109.16 GiB and is eligible for disposable
overflow. The legacy service profile needs a new feasibility review under
#463. The 24-CPU contention test uses asymmetric simulated standard capacities.

Before enabling best-effort backfill, verify that Kueue's scheduler can only
grant the protected capacity to the selected workload, including during
coordinator restart, cancellation, and worker maintenance. Verify the
12-CPU-available scenario and 4/2/1/2 CPU backfill, then sustained arrivals on both
workers until a feasible 24-CPU request starts and completes. Collect sanitized
Workload and ClusterQueue observations that show no eviction, double-counting,
lost interactive headroom or unnecessary wake.

## Acceptance and evidence

Leave all unobserved acceptance unchecked in OpenSpec. Record source commit, run URL or local receipt, actual runner identity, before/after workload conditions, quota and cleanup evidence. Local tests cannot satisfy required GitHub checks.

- With AI off, no other waiting/running compute and scheduled jobs quiesced, run `python3 scripts/kueue-acceptance.py --kubeconfig "$KUBECONFIG" --scenario cpu`, then `--scenario memory`, `--scenario ephemeral-storage` and `--scenario combined`. The default target is worker 02. With worker 01 eligible, pass `--worker talos-worker-01` to run the same isolated proof there. Each fixture sizes its requests from the ResourceFlavor associated with that worker, verifies the admitted flavor, and exercises contention, queued cancellation, normal completion and cleanup. It never restarts a node/controller or deletes unrelated work.
- Dispatch `homelab-arc-acceptance` before changing routine routing. It explicitly selects the ARC scale set and covers checkout, Docker, a privileged bounded fixture, ARM Linux tests and private cluster networking. Repeat with a queued GitHub run and cancel it; verify its EphemeralRunner, Pod and Workload disappear. Record an expired-request case separately; a cancelled run does not prove expiry.
- AI-first: Start AI, verify its 31.25/77 reservation, dispatch an ARC job and observe it waiting. Stop AI and observe runner admission only after AI termination. CI-first: run a held ARC job, Start AI, observe AI pending with zero idle time, complete CI, then observe AI admission. End with AI Off.
- Exercise controller restart while queued/running, then node restart through the existing hosted worker-maintenance workflow. Verify no stale reservations, duplicate runners or unexpected AI desired-state change.
- During a controlled Kueue outage, prove operator Stop/Status and Pi-hole UDP/TCP remain usable, new compute cannot start and cleanup completes after controller recovery. Preserve and restore the exact controller replica count; do not force-remove workload finalizers to manufacture success.
- Run actual ARM candidate packaging/upload, Docker image publishing, the existing privileged disposable quota/reboot suite and a reviewed application-only private deployment on ARC. The latter still needs all protected environments, saved-plan checks and merge gates. Neither the local ARM test nor the acceptance network check proves private deployment.
- With ARC absent, dispatch hosted CI/admission plan/recovery. Require fresh empty post-deployment plans for every changed root, successful required GitHub checks and all three PR reviews before cutover.

## Upstream contracts

- [Kueue Deployment integration](https://kueue.sigs.k8s.io/docs/tasks/run/deployment/)
- [Argo plain-Pod integration](https://kueue.sigs.k8s.io/docs/tasks/run/external_workloads/argo_workflow/)
- [ClusterQueue policy](https://kueue.sigs.k8s.io/docs/concepts/cluster_queue/)
- [Kueue visibility API](https://kueue.sigs.k8s.io/docs/tasks/manage/monitor_pending_workloads/pending_workloads_on_demand/)
- [ARC 0.14.2 chart inputs](https://github.com/actions/actions-runner-controller/blob/gha-runner-scale-set-0.14.2/charts/gha-runner-scale-set/values.yaml)

## Runner catalog and measured admission

`config/environments/kubernetes/homelab-ci/runner-catalog.json` is authoritative.
CPU is cores to whole-millicore precision; memory and scratch are integer MiB.
These are arbitrary reviewed amounts, not fixed size tiers. OpenTofu generates
one homogeneous ARC scale set per entry, using the existing App/controller/state.
Adding a configuration requires catalog review and deployment before workflow use.

| runs-on | Whole-Pod CPU | RAM | Scratch | Docker |
| --- | ---: | ---: | ---: | --- |
| homelab-talos-light | 1 | 2 GiB | 2 GiB | No |
| homelab-talos-checks | 2 | 4 GiB | 4 GiB | No |
| homelab-talos | 4 | 16 GiB | 30 GiB | Yes |

Lightweight sizing is an initial budget. Promote a job through review when actual
usage exceeds it; do not automatically escalate resources or fall back to hosted.
`runner_catalog.py` validates all workflow names and effective resources from the
production OpenTofu locals. Contract tests additionally render the pinned ARC
chart and check aggregate requests/limits, including initialization and Docker.
All compute containers must declare ephemeral-storage so omitted requests cannot
bypass scratch admission. Pod limits include emptyDir, logs and writable layers.

Before plan and again before apply, the guard requires AI Off, idle runners,
fresh kubelet root/image storage samples, the 60-GiB pool plus 8-GiB additional
storage headroom fitting measured allocatable/free storage, all desired listener
requests inside the existing CPU/8-GiB RAM reserve, and sufficient Pod slots with
10 slots reserved for platform/ordinary Argo. Missing/stale measurements fail.
AI retained storage is never a fallback. Preserve the compatible Helm release
through the OpenTofu moved block; do not uninstall active runners.

### Job audit

- Light: detection, comments, required result gates, merge helpers, shell checks,
  Gitleaks, recovery unit tests, SDK spec lint and catalog validation.
- Checks: AWS/application plans and application-only apply, shell validation, Trivy,
  TFLint, SDK smoke, API docs build and reusable live acceptance.
- Docker: Checkov's Docker action, config/application tests using Docker,
  LocalStack/Compose, SDK generation/publication, image builds/publication,
  ARM packaging/upload and disposable storage quota enforcement.
- Operator (macOS runner via `CI_OPERATOR=mac`, hosted otherwise): admission
  bootstrap/upgrades, Proxmox/Talos plans or combined hardware apply,
  node/lifecycle/storage maintenance and migration.
- Independent hosted: dispatched admission contracts (PR-only offline contracts run
  on Talos), independent etcd backup and recovery. Mac recovery remains available.
  There is no automatic paid fallback.

The prerequisite action takes explicit `packages`, `aws`, `docker` and `tailscale`
inputs. Non-Docker jobs never wait for a Docker daemon. Workflow-only changes keep
the existing affected-state selector and cannot select unrelated infrastructure.

The trusted PR label `arc-acceptance` explicitly selects Talos for routine jobs
without changing CI_EXECUTOR. Add the label, then synchronize the PR to run all
applicable workflows with its updated event payload. Hosted recovery exceptions
remain independent. Run the explicit ARC acceptance matrix before cutover. Preserve timestamps and
actual identities to prove overlapping light/checks jobs and inspect simultaneous
Kueue reservations including scratch. Completion requires all remaining OpenSpec
runtime scenarios, not only these probes. GitHub's [24-hour self-hosted queue
limit](https://docs.github.com/en/enterprise-cloud%40latest/actions/reference/limits)
requires an independent full-duration expiry observation, external monitoring and
cleanup; cancelling a job proves only cancellation. The owner-directed default switch does not satisfy this expiry proof.

### Independent 24-hour expiry observation

After other proofs finish and all AI/CI/Argo workloads are quiesced, prepare a new
owned mode-0700 directory containing the existing mode-0600 kubeconfig, then run:

```sh
python3 scripts/arc-expiry.py start --private "$PRIVATE" --ref feat/job-sized-kueue-runners
```

This intentionally holds the entire compute CPU pool with a sleeping disposable
Pod, while leaving platform/Pi-hole/operator controls outside Kueue. It dispatches
one uniquely named expiry-only GitHub job to the existing light scale set. The
job must never execute. A detached Mac observer records GitHub job state every
minute, preserves reason annotations for review, and removes only its UID-matched
blocker. The Pod has a 26-hour active deadline as an independent fail-safe.

Keep the Mac connected during the observation. Observer source and logs are copied
into the private directory, independent of checkout edits. Gaps longer than ten
minutes, early cancellation or any runner acquisition invalidate the proof.
`expiry-record.json` records its process ID, run ID, timestamps, conclusion and
observed Pod/Workload cleanup. Review GitHub's actual reason after 24 hours; elapsed
time plus a cancelled conclusion alone is not credited as verified expiry.
Unobserved expiry stays unchecked independently of the owner-directed routing setting.

The local Nexus cache extension is staged, not deployed. See the OpenSpec cache
rollout tasks and image-inclusive storage evidence before applying these budgets.

### Submission feasibility

The retained queue rejects an impossible Pod or reviewed producer template before
Kueue can reserve quota. The worker profiles in
`config/environments/kubernetes/homelab-ci/pool-values.yaml` record allocatable
CPU, memory, node-local ephemeral storage and Pod slots. The profile-based check
requires one eligible worker per PodSet. Each PodSet is charged for its minimum
indivisible replica count, including restartable sidecars, ordered init peaks and
Pod overhead. The retained flavors do not advertise GPUs. A mismatch reports
the requested resource and reviewed profile bounds.

Hardware bounds are stable across busy periods and sleep. The coordinator uses
current measured safe quotas after platform commitments, root/image storage
usage and eviction headroom, then subtracts existing reservations for wake
planning. Workers under pressure or maintenance are skipped. A worker with no
measured quota is held for observation on ordinary startup or operator recovery.
No workload repeatedly starts a worker just to discover its capacity. Resizing
hardware requires updating the reviewed profiles and verifying both latest
allocatable and effective budgets.

The runner catalog and reviewed batch WorkflowTemplates are checked in CI,
including the Argo executor and runner-side initialization. The initial ordinary
benchmark uses 75% of the reviewed reference budget, which yields 23.4375 CPU,
63 GiB of memory and 180 GiB of ephemeral storage. This benchmark is independent
of a live measurement. Split larger independent work into bounded, explicitly
sized jobs. A legitimate large job can use a reviewed
`largeBatchProfiles` entry keyed by template name with its worker and sizing
justification. Whole-worker requests retain the regular Kueue admission and
reservation path.

Roll back the profile-based admission change through the protected Helm release
and coordinator workflow. Profile policy removal does not require recreating a
worker or modifying an admitted workload.

## Queue wait telemetry

The Main platform dashboard shows current workload count and oldest observed age by priority, producer role and queue phase. Use it alongside the queue visibility command when investigating saturation.

| Phase | Clock |
| --- | --- |
| Unreserved | Workload creation. Includes infeasible, dependency-blocked and inactive-capacity waits where still queued. |
| Eligible and unreserved | Continuously eligible time recorded by the #464 planner on its current scoped workload set. Absent when the coordinator lacks complete eligibility data. |
| Reserved, awaiting admission | Kueue's current `QuotaReserved` transition. Includes host and dependency checks. |
| Admitted, awaiting startup | Kueue's current `Admitted` transition until an owner-linked Pod reports a regular container start. Covers Pod and native Job owners. |

These are current oldest ages, not historical latency percentiles or app readiness measurements. GitHub dispatch time, durable Gemini backlog before submission, time to a first response, and per-role completion throughput require their own producer observations. Compare an unreserved wait with the reviewed worker feasibility profile and the current reservations before diagnosing starvation.

`RetainedQueueAgingTargetMissed` applies the configured #464 alert threshold, 30 minutes by default, only to fresh eligibility samples. `RetainedQueueTelemetryStale` reports a discovered scrape that is unavailable or more than 90 seconds old. Investigate the coordinator and its aging observation before using missing series as evidence. An empty successful snapshot emits its observation timestamp and no waiting series.

Ship and pin a coordinator image containing the exporter before enabling `coordinator.queueMetrics` in the protected Helm release. The default is disabled. With the flag enabled, only the private Prometheus Pod can scrape the Service. The exporter adds no Kubernetes API calls and exposes aggregate class and role labels without workload identifiers. Check scrape freshness and class series with isolated requests before using the dashboard for rollout acceptance.
