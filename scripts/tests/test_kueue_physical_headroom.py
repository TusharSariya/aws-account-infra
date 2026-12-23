from copy import deepcopy
from datetime import UTC, datetime
import json
from pathlib import Path
import runpy
import unittest
from unittest.mock import patch


PROBE = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "kueue-physical-headroom.py")
)
RUN = "0" * 32
WORKER = "talos-worker-02"


class Kube:
    def __init__(self, pod):
        self.all = [
            {
                "metadata": {
                    "namespace": "kube-system",
                    "uid": "cni",
                    "ownerReferences": [
                        {"kind": "DaemonSet", "name": "cilium", "controller": True}
                    ],
                },
                "spec": {"nodeName": WORKER},
                "status": {"conditions": [{"type": "Ready", "status": "True"}]},
            }
        ]
        self.queue = []
        self.lease = {
            "metadata": {
                "uid": "freeze",
                "annotations": {
                    "homelab.tfdraw.dev/hold-mode": "freeze",
                    "homelab.tfdraw.dev/hosts": "secondary",
                    "homelab.tfdraw.dev/frozen-secondary": "freeze",
                },
            }
        }
        self.node = {
            "metadata": {"uid": "physical-node"},
            "status": {
                "images": [{"names": [c["image"] for c in pod["spec"]["containers"]]}],
                "allocatable": {
                    "cpu": "32",
                    "memory": "96Gi",
                    "ephemeral-storage": "1T",
                    "pods": "110",
                },
            },
        }
        self.mode = "default"

    def get(self, kind, *_args):
        return self.node if kind == "node" else {"data": {"enable-policy": self.mode}}

    def list(self, kind, namespace, selector=None):
        assert kind == "leases" and namespace == "homelab-platform"
        return [self.lease] if self.lease else []

    def call(self, *args, **_kwargs):
        if args[1] != "--raw":
            assert "-A" in args
            result = self.queue if args[1].startswith("workloads") else self.all
            return json.dumps({"items": result})
        fs = {"time": datetime.now(UTC).isoformat(), "availableBytes": 1024**4}
        return json.dumps(
            {"node": {"nodeName": WORKER, "fs": fs, "runtime": {"imageFs": fs}}}
        )


class HeadroomTest(unittest.TestCase):
    def setUp(self):
        self.setup, self.pod = PROBE["objects"](RUN, WORKER)

    def test_cache_only_no_writable_or_credentialled_inputs(self):
        sa, deny = self.setup
        PROBE["verified"](sa, sa)
        self.assertEqual(deny["spec"]["policyTypes"], ["Ingress", "Egress"])
        self.assertNotIn("ingress", deny["spec"])
        self.assertNotIn("egress", deny["spec"])
        spec = self.pod["spec"]
        self.assertNotIn("imagePullSecrets", spec)
        self.assertNotIn("initContainers", spec)
        self.assertFalse(spec["automountServiceAccountToken"])
        self.assertTrue(all("emptyDir" in volume for volume in spec["volumes"]))
        self.assertTrue(
            all(c["imagePullPolicy"] == "Never" for c in spec["containers"])
        )
        self.assertTrue(
            all("valueFrom" not in e for c in spec["containers"] for e in c["env"])
        )
        checked = deepcopy(self.pod)
        checked["spec"]["schedulerName"] = "default-scheduler"
        PROBE["verified"](checked, self.pod)
        checked["spec"]["containers"][0]["envFrom"] = [
            {"secretRef": {"name": "reject"}}
        ]
        with self.assertRaisesRegex(ValueError, "credentials"):
            PROBE["verified"](checked, self.pod)

    def test_busy_workers_missing_freeze_uncached_images_and_disabled_policy_fail_closed(
        self,
    ):
        with patch.dict(PROBE["CANARY"], {"verify_node": lambda *args: None}):
            kube = Kube(self.pod)
            self.assertEqual(
                PROBE["node_status"](kube, WORKER, self.pod)["hold_uid"], "freeze"
            )
            kube.all.append(
                {
                    "metadata": {"namespace": "production", "uid": "foreign"},
                    "spec": {"nodeName": WORKER},
                }
            )
            with self.assertRaisesRegex(ValueError, "non-system Pods"):
                PROBE["node_status"](kube, WORKER, self.pod)
            kube.all.pop()
            kube.queue.append({"status": {"conditions": []}})
            with self.assertRaisesRegex(ValueError, "queues are busy"):
                PROBE["node_status"](kube, WORKER, self.pod)
            kube.queue.clear()
            kube.lease = None
            with self.assertRaisesRegex(ValueError, "freeze"):
                PROBE["node_status"](kube, WORKER, self.pod)
            kube.node["status"]["images"] = []
            with self.assertRaisesRegex(ValueError, "cache"):
                PROBE["node_status"](kube, WORKER, self.pod)
            kube = Kube(self.pod)
            kube.mode = "never"
            with self.assertRaisesRegex(ValueError, "policy enforcement"):
                PROBE["node_status"](kube, WORKER, self.pod)

    def test_uid_mismatch_leaves_replacement_and_policy_untouched(self):
        class Cleanup:
            def get(self, *_args, **_kwargs):
                return {
                    "metadata": {
                        **self.pod["metadata"],
                        "uid": "replacement",
                        "resourceVersion": "5",
                    }
                }

            def call(self, *_args, **_kwargs):
                raise AssertionError("A replacement must not be deleted")

        kube = Cleanup()
        kube.pod = self.pod
        with self.assertRaisesRegex(ValueError, "ownership changed"):
            PROBE["clean"](kube, self.pod, "original")

    def test_wrong_plan_digest_cannot_read_or_write(self):
        with self.assertRaisesRegex(ValueError, "digest"):
            PROBE["execute"](None, {}, "1" * 64, "2" * 64)


if __name__ == "__main__":
    unittest.main()
