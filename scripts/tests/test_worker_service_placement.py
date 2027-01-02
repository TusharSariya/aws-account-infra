"""Check both sides of a service promotion without contacting the cluster."""

import json
from pathlib import Path
import subprocess
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "config/environments/kubernetes"


def render(chart, *args):
    output = subprocess.check_output(
        [
            "helm",
            "template",
            "test",
            str(ROOT / "charts" / ("homelab-" + chart)),
            *args,
        ],
        text=True,
    )
    return [doc for doc in yaml.safe_load_all(output) if doc]


class Placement(unittest.TestCase):
    def test_queue_order_and_physical_identity(self):
        for promoted in (False, True):
            docs = render("queue", "--set", "preferWorker02=" + str(promoted).lower())
            nodes = {
                d["metadata"]["name"]: d["spec"]["nodeLabels"]["kubernetes.io/hostname"]
                for d in docs
                if d["kind"] == "ResourceFlavor"
            }
            self.assertEqual(
                nodes,
                {
                    "homelab-worker": "talos-worker-01",
                    "homelab-secondary": "talos-worker-02",
                },
            )
            queue = next(d["spec"] for d in docs if d["kind"] == "ClusterQueue")
            flavors = queue["resourceGroups"][0]["flavors"]
            order = ["homelab-worker", "homelab-secondary"]
            self.assertEqual(
                [f["name"] for f in flavors], order[::-1] if promoted else order
            )
            for flavor in flavors:
                self.assertEqual(
                    {r["name"]: str(r["nominalQuota"]) for r in flavor["resources"]},
                    dict.fromkeys(["cpu", "memory", "ephemeral-storage", "pods"], "0"),
                )

    def test_cache_pv_names_match_prebindings(self):
        volumes = json.loads((CONFIG / "homelab-ci/cache-storage.json").read_text())
        for node, prefix in (("talos-worker-01", ""), ("talos-worker-02", "w02-")):
            docs = render(
                "cache",
                "--set-json",
                "volumes=" + json.dumps(volumes),
                "--set",
                "node=" + node,
            )
            pvs = {
                d["metadata"]["name"]: d["spec"]
                for d in docs
                if d["kind"] == "PersistentVolume"
            }
            claims = {
                d["metadata"]["name"]: d["spec"]["volumeName"]
                for d in docs
                if d["kind"] == "PersistentVolumeClaim"
            }
            self.assertEqual(set(claims), set(volumes))
            for claim, volume in claims.items():
                self.assertEqual(volume, prefix + "homelab-cache-" + claim)
                pv = pvs[volume]
                self.assertEqual(pv["persistentVolumeReclaimPolicy"], "Retain")
                terms = pv["nodeAffinity"]["required"]["nodeSelectorTerms"]
                self.assertEqual(terms[0]["matchExpressions"][0]["values"], [node])
                self.assertEqual(
                    pv["local"]["path"],
                    "/var/mnt/local-path-provisioner/" + volumes[claim]["path"],
                )

    def test_gemini_services_and_coordinator(self):
        for role, node in (
            ("primary", "talos-worker-01"),
            ("secondary", "talos-worker-02"),
        ):
            docs = render(
                "gemini-studio",
                "-f",
                str(CONFIG / "homelab/gemini-values.yaml"),
                "--set",
                "node=" + node,
                # Legacy placement, whichever mode the committed values record.
                "--set",
                "portable=false,migration=false,compact=true,expose=true,syncEnabled=true,"
                "megaCmd=true,compressionReplicas=2,interactiveHeadroom=false,"
                "fullBackup.enabled=false,fullBackup.incremental=false",
            )
            apps = {
                d["metadata"]["name"]: d["spec"]["template"]["spec"]["nodeSelector"]
                for d in docs
                if d["kind"] == "Deployment"
                and d["metadata"]["name"] != "gemini-gateway"
            }
            self.assertEqual(
                set(apps), {"gemini-studio", "gemini-compression", "gemini-sync"}
            )
            for selector in apps.values():
                self.assertEqual(selector["kubernetes.io/hostname"], node)
                self.assertEqual(selector["homelab.tfdraw.dev/worker-role"], role)
                self.assertEqual(
                    selector["homelab.tfdraw.dev/storage"], "local-primary"
                )
            docs = render(
                "always-on",
                "-f",
                str(CONFIG / "homelab/coordinator-values.yaml"),
                "--set",
                "coordinator.serviceHost=" + role,
            )
            controller = next(
                d
                for d in docs
                if d["kind"] == "Deployment"
                and d["metadata"]["name"] == "retained-host-coordinator"
            )
            env = controller["spec"]["template"]["spec"]["containers"][0]["env"]
            self.assertEqual(
                [v["value"] for v in env if v["name"] == "HOMELAB_SERVICE_HOST"], [role]
            )
