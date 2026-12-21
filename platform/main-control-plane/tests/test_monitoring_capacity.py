import sys
import unittest
from pathlib import Path
from unittest.mock import patch

with patch.object(
    sys,
    "path",
    [str(Path(__file__).resolve().parents[3] / "kubernetes/platform/main"), *sys.path],
):
    import monitoring_capacity as capacity


def pod(cpu, mem):
    resources = {"requests": {"cpu": f"{cpu}m", "memory": f"{mem}Mi"}}
    return {
        "metadata": {"namespace": "default"},
        "spec": {"nodeName": capacity.NODE, "containers": [{"resources": resources}]},
        "status": {"phase": "Running"},
    }


class MonitoringBudget(unittest.TestCase):
    def setUp(self):
        self.node = {
            "metadata": {"name": capacity.NODE},
            "spec": {},
            "status": {
                "allocatable": {"cpu": "3", "memory": "4323256Ki"},
                "conditions": [{"type": "Ready", "status": "True"}],
            },
        }
        self.deployments = [
            {
                "metadata": {"name": name},
                "spec": {"replicas": 0, "template": pod(cpu, mem)},
            }
            for name, cpu, mem in [
                ("prometheus", 250, 512),
                ("grafana", 100, 256),
                ("alertmanager", 50, 64),
                ("loki", 200, 256),
                ("alloy", 100, 128),
            ]
        ]
        self.surge = {"spec": {"template": pod(200, 256)}}

    def test_worker_sleep_does_not_hide_demand(self):
        result = capacity.budget(
            self.node, [pod(1895, 3916)], self.deployments, self.surge
        )
        self.assertEqual(
            result["memory"],
            {"free": 305, "move": 832, "surge": 256, "remaining": -783},
        )
        self.assertEqual(result["cpu"]["remaining"], 505)

    def test_terminal_pods_and_remote_nodes_do_not_count(self):
        done = pod(2000, 4000)
        done["status"]["phase"] = "Succeeded"
        other = pod(2000, 4000)
        other["spec"]["nodeName"] = "talos-worker-01"
        self.surge["spec"]["template"] = pod(350, 512)
        result = capacity.budget(self.node, [done, other], self.deployments, self.surge)
        self.assertEqual(result["memory"]["remaining"], 2877)
        self.assertEqual(result["cpu"]["remaining"], 2250)

    def test_partial_moves_and_missing_inventory_block(self):
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            capacity.budget(self.node, [], self.deployments[:-1], self.surge)
        existing = pod(100, 256)
        existing["metadata"] = {"namespace": "monitoring", "labels": {"app": "grafana"}}
        with self.assertRaisesRegex(ValueError, "partial"):
            capacity.budget(self.node, [existing], self.deployments, self.surge)
