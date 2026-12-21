import sys
import unittest
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parents[3]
with patch.object(
    sys,
    "path",
    [
        str(root / "kubernetes/platform/main"),
        str(root / "platform/main-control-plane"),
        *sys.path,
    ],
):
    import pressure
    from pressure_report import report, MIB


def observation(i):
    machine = dict(
        available=600 * MIB,
        swap_bytes=0,
        refaults=200 * i,
        full_us=1500000 * i,
        disks={"sda": {"read": i * MIB, "write": 0}},
    )
    return dict(
        time=i * 15,
        ready=i != 2,
        latency_ms=100,
        host=machine,
        guest=machine,
        allocatable={"cpu": "1", "memory": "1024Mi"},
        pods={
            "ns/api": {
                "spec": {
                    "containers": [
                        {"resources": {"requests": {"memory": "720Mi", "cpu": "500m"}}}
                    ]
                }
            }
        },
        working={"ns/api": i * MIB},
        reads={"ns/api": i * MIB},
    )


class PressureTests(unittest.TestCase):
    def test_do_not_double_count_containers_partitions_or_other_disks(self):
        metric = 'container_fs_reads_bytes_total{container="%s",device="%s",namespace="ns",pod="api"} %s 123'
        lines = [
            metric % row
            for row in [
                ("", "/dev/sda", "1e6"),
                ("api", "/dev/sda", "100"),
                ("", "/dev/sdc", "700"),
                ("", "/dev/sda1", "300"),
            ]
        ]
        self.assertEqual(pressure.pod_reads("\n".join(lines)), {"ns/api": 1000000})
        with self.assertRaises(ValueError):
            pressure.pod_reads(lines[1])

    def test_report_keeps_reserve_and_failed_probes(self):
        data = report([observation(i) for i in range(5)])
        self.assertEqual(data["min_spare_mib"], 48)
        self.assertEqual(data["min_spare_millicores"], 300)
        self.assertEqual(data["failed_ready"], 1)
        self.assertEqual(data["guest"]["full_io_percent"], 10)
        self.assertEqual(
            data["workloads"]["ns/api"], dict(read_mib=4, peak_mib=4, requested_mib=720)
        )

    def test_incomplete_and_reset_series_fail_closed(self):
        for times in ([0, 1, 2], [0, 1, 2, 3, 8], [0, 1, 2, 2, 3]):
            with self.assertRaises(ValueError):
                report(list(map(observation, times)))
        data = list(map(observation, range(5)))
        data[-1]["guest"]["refaults"] = 0
        with self.assertRaises(ValueError):
            report(data)

    def test_only_resource_fields_survive(self):
        node = '{"spec":{},"status":{"allocatable":{},"conditions":[{"type":"Ready","status":"True"}]}}'
        pods = '{"items":[{"metadata":{"namespace":"n","name":"p"},"status":{"phase":"Running"},"spec":{"containers":[{"env":[{"value":"private"}]}]}}]}'
        with patch.object(pressure, "kube", side_effect=[node, pods]):
            self.assertNotIn("private", str(pressure.inventory()))
