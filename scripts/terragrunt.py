#!/usr/bin/env python3
"""Run the pinned Terragrunt, downloading it on first use.

    scripts/terragrunt.py <terragrunt arguments>
    scripts/terragrunt.py install <directory>
"""
import hashlib
import os
from pathlib import Path
import platform
import sys

from cache_download import fetch

ROOT = Path(__file__).resolve().parents[1]
ARCHITECTURES = {'x86_64': 'amd64', 'amd64': 'amd64', 'aarch64': 'arm64', 'arm64': 'arm64'}


def asset_name(system, machine):
    architecture = ARCHITECTURES.get(machine.lower())
    if system not in ('linux', 'darwin') or architecture is None:
        raise SystemExit(f'No pinned Terragrunt for {system} {machine}')
    return f'terragrunt_{system}_{architecture}'


def checksums():
    lines = (ROOT / 'config/terragrunt.sha256').read_text().split('\n')
    return {name: digest for digest, name in (line.split() for line in lines if line)}


def install(directory, *, use_cache=False):
    version = (ROOT / '.terragrunt-version').read_text().strip()
    asset = asset_name(sys.platform, platform.machine())
    expected = checksums()[asset]
    binary = Path(directory) / 'terragrunt'
    if not binary.exists() or hashlib.sha256(binary.read_bytes()).hexdigest() != expected:
        binary.parent.mkdir(parents=True, exist_ok=True)
        fetch(f'https://github.com/gruntwork-io/terragrunt/releases/download/v{version}/{asset}',
              expected, binary, use_cache=use_cache)
    binary.chmod(0o755)
    return binary


def main(arguments):
    use_cache = bool(os.environ.get('HOMELAB_DEPENDENCY_CACHE'))
    if arguments[:1] == ['install']:
        install(arguments[1], use_cache=use_cache)
        return
    version = (ROOT / '.terragrunt-version').read_text().strip()
    binary = install(Path.home() / '.cache/pinned-terragrunt' / version, use_cache=use_cache)
    os.execv(binary, [str(binary), *arguments])


if __name__ == '__main__':
    main(sys.argv[1:])
