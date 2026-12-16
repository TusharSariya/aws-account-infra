#!/usr/bin/env python3
"""Discover container image references across Helm charts and Kubernetes manifests.

Extracts both:
1. Single-string digest-pinned references (e.g. ``python:3.14-slim@sha256:...``).
2. Split YAML ``{registry?, repository, tag}`` blocks used by Helm values files
   (e.g. Kueue, ARC controller, Argo Workflows, CloudNativePG, Pi-hole).

Outputs a deterministic JSON array of ``{"ref": ..., "slug": ...}`` objects to
stdout (or appends ``images=...`` to ``GITHUB_OUTPUT`` when ``--github-output``
is passed).
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys

import yaml

DEFAULT_ROOTS = (
    Path('charts'),
    Path('config/environments/kubernetes'),
    Path('kubernetes'),
)

# Matches single-line digest-pinned image references inside YAML or Helm templates.
DIGEST_REF_RE = re.compile(
    r'(?:^|[\s"\'])([a-z0-9]+(?:[._/-][a-z0-9]+)*(?::[A-Za-z0-9._-]+)?@sha256:[0-9a-f]{64})'
)

# Skip retired org namespace that is no longer accessible on GHCR.
SKIP_PREFIXES = (
    'ghcr.io/tusharsariyaorg/',
)


def _should_skip(ref: str) -> bool:
    return any(ref.startswith(prefix) for prefix in SKIP_PREFIXES)


def _is_templated(value: str) -> bool:
    return '{{' in value or '}}' in value or '${' in value


def _extract_from_yaml_node(node: object, images: set[str]) -> None:
    if isinstance(node, list):
        for item in node:
            _extract_from_yaml_node(item, images)
        return
    if not isinstance(node, dict):
        return

    repo = node.get('repository')
    tag = node.get('tag')
    if isinstance(repo, str) and repo.strip() and tag is not None:
        repo_s = repo.strip()
        tag_s = str(tag).strip()
        if tag_s and not _is_templated(repo_s) and not _is_templated(tag_s):
            registry = node.get('registry')
            if isinstance(registry, str) and registry.strip() and not _is_templated(registry):
                reg_s = registry.strip().rstrip('/')
                if not repo_s.startswith(f'{reg_s}/'):
                    repo_s = f'{reg_s}/{repo_s}'
            if tag_s.startswith('@sha256:'):
                ref = f'{repo_s}{tag_s}'
            else:
                ref = f'{repo_s}:{tag_s}'
            if not _should_skip(ref):
                images.add(ref)

    for value in node.values():
        _extract_from_yaml_node(value, images)


def discover_images(roots: tuple[Path, ...] = DEFAULT_ROOTS) -> list[dict[str, str]]:
    images: set[str] = set()
    for root in roots:
        if not root.exists():
            continue
        for path in sorted(root.rglob('*')):
            if path.suffix not in ('.yaml', '.yml') or not path.is_file():
                continue
            if 'vendor' in path.parts:
                continue
            text = path.read_text(encoding='utf-8')

            # 1. Single-string digest-pinned references (works even in Go-templated Helm files).
            for match in DIGEST_REF_RE.finditer(text):
                ref = match.group(1)
                name_part = ref.split('@sha256:', 1)[0]
                if '/' not in name_part and ':' not in name_part:
                    continue
                if _should_skip(ref):
                    continue
                images.add(ref)

            # 2. Structured YAML {registry?, repository, tag} blocks.
            try:
                for doc in yaml.safe_load_all(text):
                    _extract_from_yaml_node(doc, images)
            except yaml.YAMLError:
                # Helm template files containing Go template expressions aren't valid YAML.
                pass

    entries: list[dict[str, str]] = []
    used_slugs: set[str] = set()
    for ref in sorted(images):
        base = ref.split('@sha256:', 1)[0]
        slug = re.sub(r'[^a-zA-Z0-9._-]+', '-', base).strip('-')
        if slug in used_slugs:
            digest_suffix = ref.split('@sha256:', 1)[1][:8] if '@sha256:' in ref else str(len(used_slugs))
            slug = f'{slug}-{digest_suffix}'
        used_slugs.add(slug)
        entries.append({'ref': ref, 'slug': slug})
    return entries


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--github-output',
        action='store_true',
        help='Append images=<json> to $GITHUB_OUTPUT instead of printing to stdout.',
    )
    args = parser.parse_args(argv)

    entries = discover_images()
    payload = json.dumps(entries)
    if args.github_output:
        output_path = os.environ['GITHUB_OUTPUT']
        with open(output_path, 'a', encoding='utf-8') as handle:
            handle.write(f'images={payload}\n')
    else:
        print(payload)
    return 0


if __name__ == '__main__':
    sys.exit(main())
