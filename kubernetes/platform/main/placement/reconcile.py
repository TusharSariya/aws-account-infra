"""Apply the live placement plan only to workloads still owned by this reconciler."""

from pathlib import Path

import plan

ROOT = Path(__file__).resolve().parents[4]


def managed(deployments, homelab):
    # Use the same reviewed ownership transfer as the Argo release guard.
    # During recovery the live templates can be in either placement mode.
    transfer = homelab / "transfers/llm-chat.tf.tmpl"
    if (homelab / "llm-chat.tf").read_bytes() != transfer.read_bytes():
        return deployments
    return {
        **deployments,
        "homelab-services": deployments["homelab-services"] - {"litellm", "open-webui"},
    }


if __name__ == "__main__":
    plan.DEPLOYMENTS = managed(plan.DEPLOYMENTS, ROOT / "live/kubernetes/homelab")
    plan.main()
