import copy
import hashlib
import json
import runpy
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
FILL = runpy.run_path(str(ROOT / "scripts/gemini-fullbackup-fill.py"))
RECEIPT = {
    "version": 1,
    "sourceRevision": "a" * 40,
    "sourceRepository": "TusharSariya/googleCloudAgentPlatformStudio",
    "sourceRef": "refs/heads/homelab/kubernetes",
    "workflow": ".github/workflows/homelab.yml",
    "image": "ghcr.io/tusharsariya/gemini-studio",
    "anonymousPullDenied": True,
    "roles": {
        role: {"manifestDigest": "sha256:" + letter * 64}
        for role, letter in (("web", "1"), ("compression", "2"), ("sync", "3"), ("generation", "4"))
    },
}
VALUES = """# comment stays
sourceRevision: PENDING_NEW_STUDIO_RELEASE
fullBackup:
  enabled: true
  sourceRevision: PENDING_NEW_STUDIO_RELEASE
  infrastructureRevision: PENDING_NEW_STUDIO_RELEASE
  configRevision: PENDING_NEW_STUDIO_RELEASE
images:
  web: ghcr.io/tusharsariya/gemini-studio@sha256:PENDING_NEW_STUDIO_RELEASE
  compression: ghcr.io/tusharsariya/gemini-studio@sha256:PENDING_NEW_STUDIO_RELEASE
  sync: ghcr.io/tusharsariya/gemini-studio@sha256:PENDING_NEW_STUDIO_RELEASE
"""


def git(root, *args):
    return subprocess.check_output(
        ["git", "-C", str(root), "-c", "user.name=fixture", "-c", "user.email=fixture@invalid",
         "-c", "commit.gpgsign=false", *args], text=True,
    ).strip()


@pytest.fixture
def checkout(tmp_path):
    git(tmp_path, "init", "-q")
    path = tmp_path / FILL["VALUES"]
    path.parent.mkdir(parents=True)
    path.write_text(VALUES)
    git(tmp_path, "add", ".")
    # The real checkout already records the private submodule commit.
    git(tmp_path, "update-index", "--add", "--cacheinfo", "160000," + "b" * 40 + "," + FILL["SUBMODULE"])
    git(tmp_path, "commit", "-qm", "fixture")
    return tmp_path, path, git(tmp_path, "rev-parse", "HEAD")


def test_fill_pins_receipt_gitlink_and_runbook_config_revision(checkout):
    root, path, head = checkout
    digest = FILL["fill"](root, RECEIPT, head)
    text = path.read_text()
    assert "PENDING" not in text and text.startswith("# comment stays\n")
    values = yaml.safe_load(text)
    assert values["images"]["web"].endswith("@sha256:" + "1" * 64)
    assert values["sourceRevision"] == values["fullBackup"]["sourceRevision"] == "a" * 40
    assert values["fullBackup"]["infrastructureRevision"] == head
    assert git(root, "ls-files", "--stage", FILL["SUBMODULE"]).split()[:2] == ["160000", "a" * 40]
    del values["fullBackup"]["configRevision"]
    canonical = json.dumps(values, sort_keys=True, separators=(",", ":")).encode()
    assert digest == hashlib.sha256(canonical).hexdigest()
    # Running again changes nothing.
    assert FILL["fill"](root, RECEIPT, head) == digest and path.read_text() == text


@pytest.mark.parametrize("change", [
    {"anonymousPullDenied": False},
    {"sourceRef": "refs/heads/other"},
    {"sourceRepository": "other/repository"},
    {"sourceRevision": "main"},
    {"version": 2},
    {"roles": {**RECEIPT["roles"], "web": {"manifestDigest": "sha256:short"}}},
    {"roles": {**RECEIPT["roles"], "web": RECEIPT["roles"]["sync"]}},
])
def test_fill_rejects_an_unpublished_or_altered_receipt(checkout, change):
    root, path, head = checkout
    with pytest.raises(ValueError):
        FILL["fill"](root, {**copy.deepcopy(RECEIPT), **change}, head)
    assert path.read_text() == VALUES


@pytest.mark.parametrize("revision", ["main", "f" * 40])
def test_fill_requires_a_known_infrastructure_commit(checkout, revision):
    root, path, _ = checkout
    with pytest.raises((ValueError, subprocess.CalledProcessError)):
        FILL["fill"](root, RECEIPT, revision)
    assert path.read_text() == VALUES
