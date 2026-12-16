"""Unit tests for scripts/discover-cluster-images.py."""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'scripts/discover-cluster-images.py'

_SPEC = spec_from_file_location('discover_cluster_images', SCRIPT)
assert _SPEC and _SPEC.loader
discover_mod = module_from_spec(_SPEC)
_SPEC.loader.exec_module(discover_mod)


class DiscoverClusterImagesTests(unittest.TestCase):
    def test_extracts_single_line_and_split_yaml_refs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'values.yaml').write_text(
                '\n'.join([
                    'controller:',
                    '  image:',
                    '    repository: registry.k8s.io/kueue/kueue',
                    '    tag: v0.19.6@sha256:' + 'a' * 64,
                    'registry_split:',
                    '  image:',
                    '    registry: ghcr.io',
                    '    repository: actions/gha-runner-scale-set-controller',
                    '    tag: 0.14.2@sha256:' + 'b' * 64,
                    'inline:',
                    '  image: python:3.14-slim@sha256:' + 'c' * 64,
                    'legacy_org:',
                    '  image: ghcr.io/tusharsariyaorg/homelab-ci-runner@sha256:' + 'd' * 64,
                    'templated:',
                    '  image:',
                    '    repository: "{{ .Values.repo }}"',
                    '    tag: "{{ .Values.tag }}"',
                ]),
                encoding='utf-8',
            )
            # Vendor directory must be excluded.
            vendor = root / 'vendor'
            vendor.mkdir()
            (vendor / 'ignored.yaml').write_text(
                'image: docker.io/library/alpine:3.20@sha256:' + 'e' * 64 + '\n',
                encoding='utf-8',
            )

            entries = discover_mod.discover_images((root,))
            refs = {entry['ref'] for entry in entries}

            self.assertIn('registry.k8s.io/kueue/kueue:v0.19.6@sha256:' + 'a' * 64, refs)
            self.assertIn('ghcr.io/actions/gha-runner-scale-set-controller:0.14.2@sha256:' + 'b' * 64, refs)
            self.assertIn('python:3.14-slim@sha256:' + 'c' * 64, refs)
            self.assertFalse(any('tusharsariyaorg' in r for r in refs))
            self.assertFalse(any('alpine' in r for r in refs))

    def test_repo_discovery_includes_split_yaml_cluster_images(self):
        entries = discover_mod.discover_images((
            ROOT / 'charts',
            ROOT / 'config/environments/kubernetes',
            ROOT / 'kubernetes',
        ))
        refs = [entry['ref'] for entry in entries]
        self.assertTrue(any('registry.k8s.io/kueue/kueue:' in r for r in refs), refs)
        self.assertTrue(any('ghcr.io/actions/gha-runner-scale-set-controller:' in r for r in refs), refs)
        self.assertTrue(any('ghcr.io/tusharsariya/homelab-coordinator@sha256:' in r for r in refs), refs)
        self.assertEqual(len(entries), len({e['slug'] for e in entries}))


if __name__ == '__main__':
    unittest.main()
