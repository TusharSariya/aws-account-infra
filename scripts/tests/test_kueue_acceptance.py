import importlib.util
import json
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "kueue-acceptance.py"
spec = importlib.util.spec_from_file_location("kueue_acceptance", SCRIPT)
acceptance = importlib.util.module_from_spec(spec)
spec.loader.exec_module(acceptance)


def fixture():
    workloads = {
        "homelab-worker": ("12001m", "24Gi", "253000000000", "3"),
        "homelab-secondary": ("28003m", "72Gi", "1T", "6"),
    }
    resources = (*acceptance.SMALL, "pods")
    group = {
        "coveredResources": list(resources),
        "flavors": [
            {
                "name": name,
                "resources": [
                    {"name": resource, "nominalQuota": amount}
                    for resource, amount in zip(resources, quota, strict=True)
                ],
            }
            for name, quota in workloads.items()
        ],
    }
    queue = {"spec": {"queueingStrategy": "BestEffortFIFO", "resourceGroups": [group]}}
    flavors = [
        {
            "metadata": {"name": name},
            "spec": {"nodeLabels": {acceptance.HOSTNAME: f"talos-worker-0{number}"}},
        }
        for number, name in enumerate(workloads, start=1)
    ]
    return queue, flavors


class KueueAcceptanceTests(unittest.TestCase):
    def test_unequal_quotas_follow_the_worker_and_preserve_kubernetes_units(self):
        queue, flavors = fixture()
        for _ in range(2):
            worker02, quotas02 = acceptance.worker_quota(
                queue, flavors, "talos-worker-02"
            )
            worker01, quotas01 = acceptance.worker_quota(
                queue, flavors, "talos-worker-01"
            )
            self.assertEqual(
                (worker02, worker01), ("homelab-secondary", "homelab-worker")
            )
            self.assertEqual(quotas02["ephemeral-storage"], Decimal(10**12))
            for scenario in (*acceptance.SMALL, "combined"):
                first, second = acceptance.contention_requests(quotas02, scenario)
                first01, second01 = acceptance.contention_requests(quotas01, scenario)
                for resource in (
                    acceptance.SMALL if scenario == "combined" else (scenario,)
                ):
                    blocker = acceptance.quantity(first[resource])
                    older = acceptance.quantity(second[resource])
                    self.assertGreater(blocker + older, quotas02[resource])
                    self.assertLessEqual(
                        blocker + acceptance.quantity(acceptance.SMALL[resource]),
                        quotas02[resource],
                    )
                    self.assertGreater(blocker, acceptance.quantity(first01[resource]))
                    self.assertGreater(older, acceptance.quantity(second01[resource]))
            self.assertEqual(
                acceptance.contention_requests(quotas02, "cpu")[0]["cpu"], "14.001"
            )
            queue["spec"]["resourceGroups"][0]["flavors"].reverse()
            flavors.reverse()

    def test_ambiguous_flavors_and_unavailable_worker_fail_closed(self):
        queue, flavors = fixture()
        flavors[0]["spec"]["nodeLabels"][acceptance.HOSTNAME] = "talos-worker-02"
        with self.assertRaisesRegex(ValueError, "exactly one compute flavor"):
            acceptance.worker_quota(queue, flavors, "talos-worker-02")
        with self.assertRaisesRegex(ValueError, "Every compute flavor"):
            acceptance.worker_quota(queue, flavors[1:], "talos-worker-02")

        queue, flavors = fixture()
        queue["spec"]["resourceGroups"][0]["flavors"][1]["resources"][-1][
            "nominalQuota"
        ] = "0"
        with self.assertRaisesRegex(ValueError, "at least two pods"):
            acceptance.worker_quota(queue, flavors, "talos-worker-02")
        queue["spec"]["cohort"] = "shared"
        with self.assertRaisesRegex(ValueError, "without cohort borrowing"):
            acceptance.worker_quota(queue, flavors, "talos-worker-02")

    def test_only_valid_protected_aliases_are_excluded_from_standard_quota(self):
        queue, flavors = fixture()
        quotas = queue["spec"]["resourceGroups"][0]["flavors"]
        protected = deepcopy(flavors[1])
        protected["metadata"]["name"] += "-protected"
        protected["spec"]["nodeTaints"] = [acceptance.PROTECTED_TAINT]
        alias_quota = deepcopy(quotas[1])
        alias_quota["name"] = protected["metadata"]["name"]
        alias_quota["resources"][0]["nominalQuota"] = "0"
        flavors.insert(0, protected)
        quotas.insert(0, alias_quota)
        chosen, budget = acceptance.worker_quota(queue, flavors, "talos-worker-02")
        self.assertEqual(chosen, "homelab-secondary")
        self.assertEqual(budget["cpu"], Decimal("28.003"))
        protected["spec"]["tolerations"] = [{"operator": "Exists"}]
        with self.assertRaisesRegex(ValueError, "Unexpected protected flavor"):
            acceptance.worker_quota(queue, flavors, "talos-worker-02")

    def test_admission_must_use_the_worker_flavor(self):
        assignments = dict.fromkeys(acceptance.RESOURCES, "homelab-secondary")
        workload = {
            "status": {
                "conditions": [{"type": "Admitted", "status": "True"}],
                "admission": {
                    "clusterQueue": "homelab-compute",
                    "podSetAssignments": [{"flavors": assignments}],
                },
            }
        }
        self.assertTrue(acceptance.admitted(workload, "homelab-secondary"))
        assignments["ephemeral-storage"] = "homelab-worker"
        with self.assertRaisesRegex(ValueError, "outside its worker flavor"):
            acceptance.admitted(workload, "homelab-secondary")

    def test_cli_defaults_to_02_and_sizes_the_same_workers_pod(self):
        cases = [
            ([], "talos-worker-02", "500000000000"),
            (["--worker", "talos-worker-01"], "talos-worker-01", "126500000000"),
        ]
        for worker_args, expected_worker, expected_scratch in cases:
            with self.subTest(worker=expected_worker):
                queue, flavors = fixture()
                created = []

                def kubectl(argv, *, input, timeout):
                    args = argv[4:]
                    if args[1] == "clusterqueue":
                        return json.dumps(queue)
                    if args[1] == "resourceflavors":
                        return json.dumps({"items": flavors})
                    if args[0] == "create":
                        created.append(json.loads(input))
                        raise ValueError("fixture stops before submission")
                    return '{"items": []}'

                argv = [
                    str(SCRIPT),
                    "--kubeconfig",
                    "mock",
                    "--scenario",
                    "ephemeral-storage",
                    *worker_args,
                ]
                with (
                    patch.object(sys, "argv", argv),
                    patch.object(
                        acceptance.subprocess, "check_output", side_effect=kubectl
                    ),
                    patch("builtins.print"),
                ):
                    with self.assertRaisesRegex(
                        ValueError, "fixture stops before submission"
                    ):
                        acceptance.main()

                [pod] = created
                pod_spec = pod["spec"]
                self.assertEqual(
                    pod_spec["nodeSelector"], {acceptance.HOSTNAME: expected_worker}
                )
                request = pod_spec["containers"][0]["resources"]["requests"]
                self.assertEqual(request["ephemeral-storage"], expected_scratch)
