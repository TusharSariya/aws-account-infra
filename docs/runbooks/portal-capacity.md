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
