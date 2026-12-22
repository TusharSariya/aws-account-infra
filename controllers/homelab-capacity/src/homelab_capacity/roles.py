"""Service placement is independent of the physical power and journal keys."""

import os

from .config import INVENTORY

# The rollout must leave the previous deployment intact until data is fenced.
SERVICE_HOST = os.environ.get("HOMELAB_SERVICE_HOST", "primary")
if SERVICE_HOST not in INVENTORY:
    raise ValueError("Unknown service host")

WAKE_ORDER = (SERVICE_HOST, *(host for host in INVENTORY if host != SERVICE_HOST))
