import json
import runpy
import unittest
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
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
            {
                "node": {
                    "nodeName": WORKER,
                    "fs": fs,
                    "runtime": {"imageFs": fs},
                    "cpu": {"time": fs["time"], "usageNanoCores": 500_000_000},
                    "memory": fs,
                }
            }
        )


class HeadroomTest(unittest.TestCase):
    def setUp(self):
        self.setup, self.pod = PROBE["objects"](RUN, WORKER)

    def test_kubelet_only_pull_secret_and_disposable_application_inputs(self):
        sa, deny = self.setup
        PROBE["verified"](sa, sa)
        self.assertEqual(deny["spec"]["policyTypes"], ["Ingress", "Egress"])
        self.assertNotIn("ingress", deny["spec"])
        self.assertNotIn("egress", deny["spec"])
        spec = self.pod["spec"]
        self.assertEqual(spec["imagePullSecrets"], [{"name": "gemini-ghcr"}])
        self.assertNotIn("imagePullSecrets", sa)
        self.assertNotIn("initContainers", spec)
        self.assertFalse(spec["automountServiceAccountToken"])
        self.assertTrue(all("emptyDir" in volume for volume in spec["volumes"]))
        self.assertEqual(
            {c["name"]: c["imagePullPolicy"] for c in spec["containers"]},
            {
                "chat-web": "Never",
                "litellm": "Never",
                "studio-web": "IfNotPresent",
                "mock-generation": "IfNotPresent",
            },
        )
        self.assertTrue(
            all("valueFrom" not in e for c in spec["containers"] for e in c["env"])
        )
        checked = deepcopy(self.pod)
        checked["spec"]["schedulerName"] = "default-scheduler"
        PROBE["verified"](checked, self.pod)
        checked["spec"]["imagePullSecrets"].append({"name": "unexpected"})
        with self.assertRaisesRegex(ValueError, "runtime restrictions"):
            PROBE["verified"](checked, self.pod)
        checked["spec"]["imagePullSecrets"].pop()
        checked["spec"]["containers"][0]["envFrom"] = [
            {"secretRef": {"name": "reject"}}
        ]
        with self.assertRaisesRegex(ValueError, "credentials"):
            PROBE["verified"](checked, self.pod)

    def test_sqlite_directory_is_mounted_and_loopback_proxy_uses_fixture_key(self):
        chat, proxy, _, _ = self.pod["spec"]["containers"]
        chat_env = {item["name"]: item["value"] for item in chat["env"]}
        proxy_env = {item["name"]: item["value"] for item in proxy["env"]}
        self.assertIn(
            {"name": "chat-data", "mountPath": chat_env["DATA_DIR"]},
            chat["volumeMounts"],
        )
        self.assertEqual(
            chat_env["DATABASE_URL"], f"sqlite:///{chat_env['DATA_DIR']}/webui.db"
        )
        self.assertEqual(chat_env["OPENAI_API_KEY"], proxy_env["LITELLM_MASTER_KEY"])
        self.assertTrue(
            proxy_env["LITELLM_MASTER_KEY"].startswith("sk-headroom-fixture-")
        )
        self.assertIn("os.environ/LITELLM_MASTER_KEY", proxy["command"][-1])

    def test_startup_failure_reasons_do_not_echo_messages_or_unexpected_names(self):
        status = {
            "containerStatuses": [
                {
                    "name": "studio-web",
                    "state": {
                        "waiting": {
                            "reason": "ErrImageNeverPull",
                            "message": "arbitrary raw node message",
                        }
                    },
                },
                {
                    "name": "chat-web",
                    "state": {"terminated": {"exitCode": 1, "message": "raw log"}},
                },
                {"name": "litellm", "state": {"waiting": {"reason": "raw reason"}}},
                {"name": "raw name", "state": {"waiting": {"reason": "ErrImagePull"}}},
            ],
        }
        self.assertEqual(
            PROBE["startup_reasons"](status),
            "chat-web=nonzero-process-exit, studio-web=image-unavailable-under-pull-policy",
        )

    def test_runtime_identity_must_match_digest_for_every_container(self):
        containers = self.pod["spec"]["containers"]
        statuses = [{"name": c["name"], "imageID": c["image"]} for c in containers]
        PROBE["verify_runtime_pins"](statuses, containers)
        statuses[-1]["imageID"] = statuses[0]["imageID"]
        with self.assertRaisesRegex(ValueError, "Runtime image IDs"):
            PROBE["verify_runtime_pins"](statuses, containers)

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
            with self.assertRaisesRegex(ValueError, "unstable platform commitment"):
                PROBE["node_status"](kube, WORKER, self.pod)
            kube.all.pop()
            kube.all.append(
                {
                    "metadata": {
                        "namespace": "production",
                        "ownerReferences": [
                            {"kind": "Job", "name": "incoming", "controller": True}
                        ],
                    },
                    "spec": {},
                    "status": {"phase": "Pending"},
                }
            )
            with self.assertRaisesRegex(ValueError, "Pending Pod"):
                PROBE["node_status"](kube, WORKER, self.pod)
            kube.all.pop()
            kube.queue.append(
                {"metadata": {"namespace": "production"}, "status": {"conditions": []}}
            )
            with self.assertRaisesRegex(ValueError, "active or unassigned queue work"):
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

    def test_stable_nexus_cnpg_and_envoy_can_coexist_with_peer_reservations(self):
        kube = Kube(self.pod)
        for namespace, kind, owner in (
            ("kube-system", "DaemonSet", "cilium-envoy"),
            ("homelab-cache", "ReplicaSet", "nexus-7fc59c7f6d"),
            ("homelab-data", "Cluster", "apps-db"),
        ):
            other = deepcopy(kube.all[0])
            other["metadata"].update(
                namespace=namespace,
                uid=owner,
                ownerReferences=[{"kind": kind, "name": owner, "controller": True}],
            )
            kube.all.append(other)
        assignment = {"flavors": {"cpu": "homelab-worker"}}
        kube.queue = [
            {
                "metadata": {"namespace": "homelab-services"},
                "status": {
                    "admission": {
                        "clusterQueue": "homelab-compute",
                        "podSetAssignments": [assignment],
                    }
                },
            }
        ]
        with patch.dict(PROBE["CANARY"], {"verify_node": lambda *args: None}):
            state = PROBE["node_status"](kube, WORKER, self.pod)
            self.assertEqual(
                {row["role"] for row in state["commitments"]},
                {"cilium", "cilium-envoy", "nexus", "apps-db"},
            )
            kube.queue[0]["metadata"]["namespace"] = "arc-runners"
            with self.assertRaisesRegex(ValueError, "active or unassigned queue"):
                PROBE["node_status"](kube, WORKER, self.pod)
            kube.queue[0]["metadata"]["namespace"] = "homelab-services"
            assignment["flavors"]["cpu"] = "homelab-secondary"
            with self.assertRaisesRegex(ValueError, "active or unassigned queue"):
                PROBE["node_status"](kube, WORKER, self.pod)
            kube.queue.clear()
            kube.all[-1]["metadata"]["deletionTimestamp"] = datetime.now(
                UTC
            ).isoformat()
            with self.assertRaisesRegex(ValueError, "unstable platform"):
                PROBE["node_status"](kube, WORKER, self.pod)

    def test_fails_if_fixture_limit_would_encroach_on_platform_envelope(self):
        kube = Kube(self.pod)
        kube.node["status"]["allocatable"]["memory"] = "8Gi"
        kube.all[0]["spec"]["containers"] = [
            {"resources": {"requests": {"memory": "7Gi"}}}
        ]
        with (
            patch.dict(PROBE["CANARY"], {"verify_node": lambda *args: None}),
            self.assertRaisesRegex(ValueError, "memory envelope"),
        ):
            PROBE["node_status"](kube, WORKER, self.pod)

    def test_gateway_idle_attestation_is_fresh_and_checks_background_work(self):
        gateway = "gemini-gateway"
        now = datetime.now(UTC)
        lease = {
            "metadata": {
                "name": gateway,
                "namespace": "homelab-services",
                "uid": "lease",
                "annotations": {
                    "homelab.tfdraw.dev/active": "0",
                    "homelab.tfdraw.dev/last-activity": str(now.timestamp() - 1),
                },
            },
            "spec": {"holderIdentity": "gateway", "renewTime": now.isoformat()},
        }
        status = {
            "at": now.timestamp(),
            "runs": 0,
            "pending": 0,
            "background": 0,
            "drained": "",
        }
        lease["metadata"]["annotations"]["homelab.tfdraw.dev/chat-status"] = json.dumps(
            status
        )
        pod = {
            "metadata": {
                "namespace": "homelab-services",
                "labels": {"app": gateway},
                "uid": "gateway",
            },
            "status": {"conditions": [{"type": "Ready", "status": "True"}]},
        }
        kube = type("LeaseReader", (), {"get": lambda *_: lease})()
        self.assertEqual(
            PROBE["idle_gateways"](kube, [pod], {gateway})[gateway][:2],
            ["lease", "gateway"],
        )
        status["background"] = 1
        lease["metadata"]["annotations"]["homelab.tfdraw.dev/chat-status"] = json.dumps(
            status
        )
        with self.assertRaisesRegex(ValueError, "background work"):
            PROBE["idle_gateways"](kube, [pod], {gateway})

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
