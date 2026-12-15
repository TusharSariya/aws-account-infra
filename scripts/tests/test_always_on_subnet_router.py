"""Contracts for the always-on Tailscale Connector subnet router on talos-cp-01."""
from pathlib import Path
import subprocess
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "charts/homelab-always-on"
VALUES = ROOT / "config/environments/kubernetes/homelab/coordinator-values.yaml"
ALWAYS_ON_TF = ROOT / "live/kubernetes/homelab-management/always-on.tf"


def render(*extra_args):
    output = subprocess.check_output(
        ["helm", "template", "homelab-always-on", str(CHART), *extra_args],
        text=True,
        stderr=subprocess.PIPE,
    )
    return [doc for doc in yaml.safe_load_all(output) if doc]


class AlwaysOnSubnetRouterTests(unittest.TestCase):
    def test_disabled_by_default_in_chart_values(self):
        docs = render()
        connectors = [doc for doc in docs if doc.get("kind") == "Connector"]
        self.assertEqual(connectors, [])

    def test_live_values_render_control_plane_connector_with_exact_host_routes(self):
        docs = render("-f", str(VALUES))
        connectors = [doc for doc in docs if doc.get("kind") == "Connector"]
        self.assertEqual(len(connectors), 1)
        connector = connectors[0]
        self.assertEqual(connector["apiVersion"], "tailscale.com/v1alpha1")
        self.assertEqual(connector["metadata"]["name"], "homelab-control-plane-router")
        spec = connector["spec"]
        self.assertEqual(spec["hostname"], "homelab-cp-router")
        self.assertEqual(spec["proxyClass"], "primary-applications")
        self.assertEqual(spec["tags"], ["tag:k8s"])
        self.assertEqual(
            spec["subnetRouter"]["advertiseRoutes"],
            ["10.0.0.231/32", "10.0.0.224/32", "10.0.0.221/32", "10.0.0.222/32"],
        )

    def test_rejects_empty_or_non_host_cidr_routes(self):
        for set_args in (
            ["--set", "subnetRouter.enabled=true"],
            ["--set", "subnetRouter.enabled=true", "--set", "subnetRouter.routes={10.0.0.0/24}"],
        ):
            with self.subTest(args=set_args):
                with self.assertRaises(subprocess.CalledProcessError):
                    render(*set_args)

    def test_management_release_depends_on_tailscale_operator(self):
        text = ALWAYS_ON_TF.read_text()
        self.assertIn("helm_release.tailscale_operator", text)


if __name__ == "__main__":
    unittest.main()
