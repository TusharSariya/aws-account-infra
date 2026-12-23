from datetime import UTC, datetime, timedelta
import importlib.util
import json
from pathlib import Path
import unittest


SCRIPT = Path(__file__).parents[1] / "kueue-headroom-measure.py"
SPEC = importlib.util.spec_from_file_location("kueue_headroom_measure", SCRIPT)
measure = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(measure)


def container(name, cpu, *, sidecar=False, limited=True):
    resources = {"cpu": cpu, "memory": "1Gi", "ephemeral-storage": "1Gi"}
    return {
        "name": name,
        "resources": {
            "requests": resources,
            **({"limits": resources} if limited else {}),
        },
        "env": [{"name": "FIXTURE", "value": "fixture-private-value"}],
        **({"restartPolicy": "Always"} if sidecar else {}),
    }


def deployment(name, containers, **spec):
    return {
        "kind": "Deployment",
        "metadata": {"name": name},
        "spec": {
            "replicas": 0,
            "template": {"spec": {"containers": containers, **spec}},
        },
    }


class HeadroomMeasurementTests(unittest.TestCase):
    def test_grouped_chart_uses_one_pod_slot_and_adds_init_sidecars_and_overhead(self):
        chat = deployment(
            "open-webui",
            [container("open-webui", "1"), container("litellm", "1")],
            initContainers=[
                container("sidecar", "500m", sidecar=True),
                container("seed", "3"),
            ],
            overhead={"cpu": "100m"},
            volumes=[{"name": "scratch", "emptyDir": {"sizeLimit": "2Gi"}}],
        )
        web = deployment("gemini-studio", [container("web", "1", limited=False)])
        generation = deployment("gemini-generation", [container("generation", "1")])
        retired = deployment("litellm", [container("litellm", "1")])
        report = measure.rendered_report(
            [chat, retired, web, generation], "synthetic-render"
        )
        self.assertEqual(report["requests"]["cpu"], "5.600")
        self.assertEqual(report["requests"]["pods"], "3")
        self.assertEqual(report["missing_roles"], [])
        self.assertEqual(report["retired_templates"], ["litellm"])
        self.assertIsNone(report["limits"]["cpu"])
        self.assertEqual(report["pod_templates"][0]["limits"]["cpu"], "3.600")
        self.assertEqual(
            report["pod_templates"][0]["empty_dirs"][0]["size_limit"], "2Gi"
        )
        self.assertNotIn("fixture-private-value", json.dumps(report))
        retired["spec"]["replicas"] = 1
        with self.assertRaisesRegex(ValueError, "overlapping"):
            measure.rendered_report([chat, retired], "synthetic-render")

    def test_live_samples_reject_stale_metrics_and_wrong_pod_uid(self):
        now = datetime.now(UTC)
        worker = measure.WORKERS[0]
        pods = [
            {
                "metadata": {"uid": name, "labels": {"app": name}},
                "spec": {"nodeName": worker, "containers": [container(name, "1")]},
            }
            for name in measure.APPS
        ]

        def kubelet_pod(uid, time):
            return {
                "podRef": {"uid": uid, "namespace": measure.NAMESPACE},
                "cpu": {"time": time, "usageNanoCores": 100_000_000},
                "memory": {"time": time, "workingSetBytes": 100},
                "ephemeral-storage": {"time": time, "usedBytes": 200},
            }

        summary = {
            "node": {"nodeName": worker},
            "pods": [kubelet_pod(p["metadata"]["uid"], now.isoformat()) for p in pods],
        }
        sample = measure.sampled_worker(worker, pods, summary, now)
        self.assertEqual(sample["missing_roles"], [])
        self.assertEqual(sample["sampled_totals"]["cpu"], measure.Decimal("0.4"))
        self.assertEqual(sample["declared_requests"]["pods"], "4")

        generation = summary["pods"][-1]
        generation["cpu"]["time"] = (now - timedelta(seconds=31)).isoformat()
        sample = measure.sampled_worker(worker, pods, summary, now)
        self.assertIsNone(sample["sampled_totals"]["cpu"])
        self.assertEqual(sample["sampled_totals"]["memory"], 400)
        generation["podRef"]["uid"] = "older-generation"
        sample = measure.sampled_worker(worker, pods, summary, now)
        self.assertIsNone(sample["sampled_totals"]["memory"])
        self.assertNotIn("older-generation", json.dumps(sample, default=str))

        other = measure.sampled_worker(worker, pods[:-1], summary, now)
        self.assertEqual(other["missing_roles"], ["gemini-generation"])

    def test_peaks_for_partial_samples_stay_separate_from_all_roles(self):
        worker = measure.WORKERS[1]
        sample_number = 0

        def get(_, resource, *args):
            nonlocal sample_number
            if resource == "node":
                return {
                    "metadata": {"name": worker},
                    "status": {
                        "allocatable": dict.fromkeys(
                            (*measure.RESOURCES, "pods"), "100"
                        )
                    },
                }
            apps = measure.APPS[:-1] if sample_number == 0 else measure.APPS
            if resource == "pods":
                return {
                    "items": [
                        {
                            "metadata": {"uid": app, "labels": {"app": app}},
                            "spec": {
                                "nodeName": worker,
                                "containers": [container(app, "1")],
                            },
                        }
                        for app in apps
                    ]
                }
            sample_number += 1
            if sample_number == 3:
                raise RuntimeError("sample unavailable")
            rate = 1_000_000_000 if sample_number == 1 else 100_000_000
            now = measure.timestamp()
            return {
                "node": {"nodeName": worker},
                "pods": [
                    {
                        "podRef": {"uid": app, "namespace": measure.NAMESPACE},
                        "cpu": {"time": now, "usageNanoCores": rate},
                        "memory": {"time": now, "workingSetBytes": 100},
                        "ephemeral-storage": {"time": now, "usedBytes": 200},
                    }
                    for app in apps
                ],
            }

        result = measure.live_report(get, [worker], 3, 0)["workers"][worker]
        self.assertEqual(result["peak_sampled_usage"]["cpu"], "3")
        self.assertEqual(result["peak_all_roles_sampled_usage"]["cpu"], "0.4")
        self.assertEqual(result["all_roles_with_fresh_metrics_samples"], 1)
        self.assertEqual(result["unavailable_samples"], 1)
