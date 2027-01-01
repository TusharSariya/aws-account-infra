# Backstage placement gate

Collect a baseline while the workers sleep, then repeat with active CI, queue
traffic, dashboard queries and a warmed production portal benchmark. This
sampler only reads the main node, including kubelet summary and cAdvisor.
It does not use the application ingress or acquire a power lease.

```sh
umask 077
samples=$(mktemp)
ssh -o BatchMode=yes -o StrictHostKeyChecking=yes tushar@10.0.0.181 \
  python3 - --seconds 600 <platform/main-control-plane/pressure.py >"$samples" &&
python3 kubernetes/platform/main/pressure_report.py <"$samples"
```

Keep the raw inventory private. Require 41 samples for ten minutes. Verify
device mapping with Talos disk inventory first. On this VM sda is the system
disk, sdb is DNS and sdc is monitoring. Pod counters cover only sda and only
intervals between two observations of the same pod. They exclude container
duplicates and may lag the guest counters. Working sets include active cache.
The report subtracts 256 MiB and 200m from live unrequested capacity.
Ready latency includes kubectl startup. Check Talos etcd health and logs too.

## Baseline on 2026-12-21

First 11 consecutive samples, 150 seconds before CI, both workers unavailable
and cordoned, both Argo applications Healthy and Synced. No swap traffic,
11/11 successful readiness probes, maximum 292 ms.

| Metric | Ubuntu | Talos |
| --- | ---: | ---: |
| Minimum available MiB | 1025 | 1436 |
| Full I/O stall time | 8.41% | 7.84% |
| System disk read MiB | 5310.50 | 5296.22 |
| System disk written MiB | 19.85 | 13.76 |
| File page refaults/s | 0 | 8517 |

The guest repeatedly evicts and reloads file pages. About 33 MiB/s of
4 KiB refaults accompanies 35 MiB/s of system reads. Grafana led with
1520 MiB of system reads while its data disk read only 0.8 MiB across all
three monitoring services. Other readers included Cilium and Kueue.
The guest reports a rotational system disk and 8192 KiB read-ahead on an
SSD-backed VM. Test 128 KiB on the system disk alone, then compare the same
counters and etcd latency. A Talos 1.13.9 dry run accepted the change in
no-reboot mode. No setting changed during profiling.

Only 45 MiB and 505m remain beyond surge. API server peak was 1516 MiB
against 1024 requested and Grafana reached 390 against 384. Avoid cutting
those requests. Kueue peaked at 140 against 256 during idle. Measure it
during active admissions before reducing it.

## Decision

Hold placement. The earlier [loaded trial](monitoring-placement.md) reached
776 MiB available on Ubuntu. Subtracting each VM increment from that low
water mark gives the following screening estimates, before new services or
QEMU overhead. These are not measurements of the candidate sizes.

| VM MiB | Projected host low MiB | Approximate scheduling margin MiB before portal and proxy |
| ---: | ---: | ---: |
| 5760 | 648 | 173 |
| 5888 | 520 | 301 |
| 6144 | 264 | 557 |

Re-evaluate after host changes. Trial the smallest fitting size first.
Require 512 MiB available on both systems, no sustained swapping (run
capacity.py concurrently), no recurring etcd failures, preserved networking,
monitoring and coordinator health, and nonnegative scheduling margin after
the measured portal and proxy requests. Reject a trial on a failed probe
until explained. Keep the previous launcher for rollback. Do not resize
based on this projection. If no tested size fits, record the measured
shortfall and obtain hardware approval before placement.

## Follow-up measurements and placement decision

The published amd64 bundle uses PostgreSQL schema separation and PostgreSQL
search. The first production smoke tests peaked between 391 and 444 MiB.
Reserve 448 MiB for the portal and 32 MiB for its private proxy. Recheck
under concurrent authenticated use before accepting that request.

After applying the 128 KiB system read-ahead setting without a reboot, the
600-second test passed all 41 readiness probes. The maximum was 516 ms,
host and guest low water marks were 985 and 1371 MiB, swap movement was
4 KiB on the host and zero on the guest. Guest full I/O pressure was 15.78%
and system reads were 44,502 MiB. Different CI load limits the comparison
with baseline. A separate ARC stress run then failed three of the first
27 probes and lost the stats endpoint at 395 seconds. Guest full pressure
reached 22.73% and the scheduler and controller manager lost leadership.
This invalidates placement even if the scheduling arithmetic passes.

Reduce requests only for the following three containers. Keep their limits,
CPU, volumes, identities and placement unchanged.

| Workload | Observed peak MiB | Previous request MiB | Request MiB |
| --- | ---: | ---: | ---: |
| Prometheus | 191 including earlier load test | 288 | 224 |
| Argo CD repo server | 61 | 128 | 96 |
| Argo CD Redis | 14 | 64 | 32 |

After merging, dispatch portal-requests on main in plan mode. Check for
exactly the changes above. Apply during a quiet period with both existing
Applications healthy, then repeat plan and check time series continuity.
Prometheus uses Recreate, so allow a brief scrape gap. Roll back the same
three fields through the rollback operation on a failed acceptance test.
Apply and rollback take the [apply lock](apply-lock.md) and stop while anyone else holds it.
Do not reduce requests on the API server, power coordinator or workloads
already near their request to manufacture scheduling capacity.

| VM MiB | Projected host low MiB using 985 | Projected margin MiB after 480 MiB portal and 256 MiB reserve |
| ---: | ---: | ---: |
| 5760 | 857 | -179 |
| 5888 | 729 | -51 |
| 6144 | 473 | 205 |

These estimates include the 128 MiB request saving and exclude additional
QEMU overhead. No resize was performed. The largest candidate falls 39 MiB
below the host minimum in this run and 248 MiB below it using the historical
776 MiB host minimum. Recheck after unused services are disabled. If the
shortfall persists, use a host with more usable RAM, allowing at least the
measured deficit plus overhead and a margin for cache. Verify model-specific
upgrade limits before proposing a purchase. Do not place the portal until a
full ARC load run meets every threshold without recurring etcd failures.

### Post-rollout trial with hosted CI

The 600-second run after the three request changes included the network,
capacity and PVC acceptance jobs. All 41 readiness probes passed, the slowest
taking 1,521 ms. Guest full I/O pressure was 3.73% with 8,197 MiB of system
disk reads. Host and guest available memory reached minima of 986 and
1,360 MiB. Swap movement was 4 and 0 KiB. After the 256 MiB rollout reserve,
minimum spare capacity was 157 MiB and 495m CPU. This trial does not reproduce
ARC pressure. Keep the full ARC trial as a separate acceptance gate.

| VM MiB | Projected host low MiB | Minimum margin after portal MiB |
| ---: | ---: | ---: |
| 5760 | 858 | -195 |
| 5888 | 730 | -67 |
| 6144 | 474 | 189 |

The current machine is a Dell Studio 1458. The [model compatibility guide](https://www.kingston.com/en/memory/search/model/63132/dell-alienware-studio-1458-1457)
lists 8 GB maximum. Do not assume a larger DIMM will work. If service
cleanup and a representative retrial cannot recover enough margin, use
a replacement always-on host with more memory. A 16 GiB machine with an
SSD would provide room for the VM, host overhead and disk cache. Verify
virtualization support, networking, power recovery and actual capacity
before placement. Hardware acquisition needs separate approval.

## Native sizing after the 6144 MiB trial

After service cleanup the 5632 MiB configuration passed both ten-minute
tests. Ubuntu reached a minimum of 1036 MiB. Adding 512 MiB seemed possible
with just 12 MiB above the floor. Trial #410 disproved that projection.
With 6144 MiB the independent capacity check measured 398 MiB minimum on
Ubuntu and 1794 MiB in Talos over 605 seconds. The host fell below 512 MiB
in 31 of 41 observations. The separate pressure run passed 41 readiness
checks and measured 77,072 KiB of host swap movement. The 5632 MiB launcher
was restored. Do not repeat the 6144 MiB trial on this hardware.

The AMD64 image running under ARM Mac emulation peaked at 450 MiB. Native
AMD64 peaked at 217 MiB in #405 and 216 MiB in #411, including 320
authenticated requests over 122 seconds in the latter. Use 352 MiB for
the staged app request with the 640 MiB limit unchanged. Require a native
peak of at most 288 MiB in CI, leaving 64 MiB for variation in the workload.
Keep the 32 MiB proxy allowance, 256 MiB rollout reserve and both 512 MiB
availability floors. Recheck actual Pod usage under load before acceptance.

With 157 MiB remaining beyond the reserve and a 384 MiB combined request,
a 5760 MiB VM is at least 99 MiB short. An extra 256 MiB for 5888 MiB
projects about 25 MiB spare after allowing for the observed guest overhead.
Require both the post-rollback host measurement and a separate reversible
trial before accepting 5888 MiB. Stop if any gate fails.

## Decision after the 5888 MiB trial on 2026-12-21

Keep the 5632 MiB recovery configuration. Block the Backstage rollout on
this host. The scheduler could fit the request at 5888 MiB, but the host
failed its own memory requirement before Backstage even started.

| Gate | Result at 5888 MiB |
| --- | --- |
| Ubuntu available memory | 464 MiB minimum, below 512 MiB in 17 of 41 capacity samples over 605 seconds |
| Independent host checks | 499 MiB pressure minimum, 464 MiB minimum across 285 two-second checks with 65 below 512 MiB |
| Talos available memory | 1639 MiB capacity minimum, 1637 MiB pressure minimum |
| Scheduling | 409 MiB and 495m left after the 256 MiB and 200m reserves, 25 MiB and 335m after budgeting the portal and proxy |
| Stability | 41 of 41 etcd readiness checks passed over 600 seconds, maximum 235 ms, no scheduler or controller manager leadership changes during the test |
| I/O and swap | 1.75% host and 1.58% guest full I/O stall time, 42.34 MiB guest system reads, no swap movement |

The [encrypted snapshot](https://github.com/TusharSariya/aws-account-infra/actions/runs/50839516734)
passed exact-version readback. The bounded restart preserved the etcd member,
4 node identities, 21 namespace identities, 33 PV and 33 PVC identities.
All five guest data volumes were ready and system read-ahead was 128 KiB.
[Network, PVC and telemetry checks](https://github.com/TusharSariya/aws-account-infra/actions/runs/50843882842)
ran on the primary worker. The [secondary hardware incident](https://github.com/TusharSariya/aws-account-infra/issues/416)
required separate isolation. This run cannot establish two-worker recovery.

Do not lower the reserves, disable monitoring or repeat the 6144 MiB trial.
The 5760 MiB candidate fails scheduling by calculation and both larger sizes
failed live host measurements. Before placement, move to an approved host
with more usable memory, targeting 16 GiB and an SSD as described above.
Preserve the single control-plane identity and original disks. Repeat the
loaded capacity, disk pressure and readiness checks before deploying, then
verify the actual portal footprint and worker-off operation separately.
No purchase is authorized by this runbook.
