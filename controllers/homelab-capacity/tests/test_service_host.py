import os
import subprocess
import sys
from pathlib import Path


def test_promotion_preserves_hardware_and_refuses_old_journals():
    script = """
from types import SimpleNamespace
from homelab_capacity import kueue, placement, policy, roles, platform
from homelab_capacity.config import INVENTORY

assert roles.WAKE_ORDER == ("secondary", "primary")
assert INVENTORY["primary"]["vm"] == 102
assert INVENTORY["secondary"]["vm"] == 103
assert policy.WAKE_SCHEDULES["homelab-data", "apps-db-backup"] == "secondary"
assert placement.route({"host": "primary", "namespace": "homelab-services",
    "name": "gemini-gateway", "activityPolicy":"gemini-studio"}, {}) == "secondary"
for flavor, expected in [("homelab-secondary", {"secondary"}),
                         ("homelab-worker", {"primary", "secondary"})]:
    assignment = {"flavors": {"cpu": flavor}}
    workload = {"metadata":{"namespace":"arc-runners"},
        "status":{"admission":{"clusterQueue":"homelab-compute",
            "podSetAssignments":[assignment]}}}
    assert kueue.dependencies(workload) == expected
record = {"phase":"quiesced"}
controller = platform.Platform(None, None, SimpleNamespace(read=lambda _:record))
for action in [controller.restore, controller.quiesce]:
    try:
        action("secondary", {})
    except RuntimeError as e:
        assert "previous service host" in str(e)
    else:
        raise AssertionError("unsafe replay")
record["phase"]="complete"
assert controller.unfinished("secondary") == record
"""
    subprocess.run(
        [sys.executable, "-c", script],
        check=True,
        env={
            **os.environ,
            "HOMELAB_SERVICE_HOST": "secondary",
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        },
    )
