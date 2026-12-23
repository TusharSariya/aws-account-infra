"""Check the actual runner and WorkflowTemplate containers before deployment."""

import subprocess
import sys

import yaml

from runner_catalog import CONFIG, ROOT, rendered_values

sys.path.insert(0, str(ROOT / "controllers/homelab-capacity/src"))
from homelab_capacity.feasibility import available_budget, excess, podset_requests


def checked_templates():
    for name, values in rendered_values().items():
        yield "runner/" + name, values["template"]
    platform = ROOT / "config/environments/kubernetes/homelab"
    argo = yaml.safe_load((platform / "argo-values.yaml").read_text())
    executor = {"resources": argo["executor"]["resources"]}
    rendered = subprocess.check_output([
        "helm", "template", "homelab-jobs", ROOT / "charts/homelab-jobs",
        "-n", "homelab-jobs",
    ])
    for doc in yaml.safe_load_all(rendered):
        if not doc or doc["kind"] != "WorkflowTemplate":
            continue
        spec = doc["spec"]
        if "kueue.x-k8s.io/queue-name" not in spec.get("podMetadata", {}).get("labels", {}):
            continue
        for task in spec["templates"]:
            yield "argo/" + doc["metadata"]["name"] + "/" + task["name"], {
                "spec": {"containers": [task["container"], executor], "initContainers": [executor]}
            }


def verify_template(name, template, config):
    demand = podset_requests({"template": template})
    ordinary = available_budget(
        config["ordinaryBatchReference"], percent=config["ordinaryBatchPercent"]
    )
    if not 0 < config["ordinaryBatchPercent"] <= 100:
        raise ValueError("ordinaryBatchPercent must be between 1 and 100")
    configured = config.get("largeBatchProfiles", {}).get(name)
    if configured:
        if not configured.get("reason", "").strip():
            raise ValueError(f"{name} requires a reviewed large-job justification")
        profiles = {configured["worker"]: config["feasibilityProfiles"][configured["worker"]]}
    else:
        profiles = config["feasibilityProfiles"]
    selected = template["spec"].get("nodeSelector", {}).get("kubernetes.io/hostname")
    failures = []
    for worker, profile in profiles.items():
        if selected and selected != worker:
            continue
        maximum = available_budget(profile)
        if not configured:
            maximum = {r: min(amount, ordinary[r]) for r, amount in maximum.items()}
        exceeded = excess(demand, maximum)
        if not exceeded:
            return
        failures.extend(
            f"{worker} {resource} {requested} > {limit}"
            for resource, requested, limit in exceeded
        )
    detail = ", ".join(failures) or "no eligible worker profile"
    raise ValueError(
        f"{name} exceeds its reviewed batch placement ({detail}). "
        "Resize, split into bounded jobs, or review a large-job profile."
    )


if __name__ == "__main__":
    config = yaml.safe_load((CONFIG / "pool-values.yaml").read_text())
    for name, template in checked_templates():
        verify_template(name, template, config)
        print(f"PASS: {name} fits its reviewed batch profile")
