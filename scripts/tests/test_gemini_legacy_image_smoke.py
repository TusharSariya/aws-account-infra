import copy
import json
import runpy
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SMOKE = runpy.run_path(str(ROOT / "scripts/gemini-legacy-image-smoke.py"))
RUN = "a" * 32
REVISION = "b" * 40
NAMESPACE = SMOKE["NAMESPACE"]
RUN_LABEL = SMOKE["RUN_LABEL"]


class Kube:
    def __init__(self):
        self.resources = {}
        self.events = []
        self.deleted = []
        self.mutate = None
        self.node_override = {}
        self.runtime_image_id = None
        self.terminal_after = {}
        self.failures = {}
        self.observations = 0
        self.unexpected_network_policy = None

    def get(self, kind, name, namespace=None, ignore=False):
        if kind.lower() == "node":
            machine = SMOKE["CANARY"]["WORKERS"].get(name, {})
            node = {
                "metadata": {
                    "name": name,
                    "uid": machine.get("node_uid", "control-plane-uid"),
                    "labels": {SMOKE["CONTROL_ROLE"]: ""},
                },
                "spec": {},
                "status": {
                    "nodeInfo": {
                        "systemUUID": machine.get(
                            "system_uuid", "control-plane-system"
                        ),
                        "architecture": "amd64",
                        "operatingSystem": "linux",
                    },
                    "conditions": [
                        {"type": key, "status": "True" if key == "Ready" else "False"}
                        for key in (
                            "Ready",
                            "MemoryPressure",
                            "DiskPressure",
                            "PIDPressure",
                        )
                    ],
                },
            }
            node["metadata"].update(self.node_override)
            return node
        return copy.deepcopy(self.resources.get((kind, name)))

    def list(self, kind, namespace, selector=None):
        if kind == "networkpolicies":
            if self.unexpected_network_policy:
                return [self.unexpected_network_policy]
            return [
                copy.deepcopy(item)
                for (resource_type, _), item in self.resources.items()
                if resource_type == "NetworkPolicy"
            ]
        if kind == "pods":
            self.observations += 1
            return [
                self.pod_status(name)
                for resource_type, name in self.resources
                if resource_type == "Pod"
            ]
        return []

    def create(self, sample, dry_run=False):
        item = copy.deepcopy(sample)
        metadata = item["metadata"]
        kind, name = item["kind"], metadata["name"]
        self.events.append(("dry-run" if dry_run else "create", kind, name))
        metadata.update(uid="created-" + name, resourceVersion="1")
        if kind == "Pod":
            item["spec"].setdefault("tolerations", []).extend(
                SMOKE["DEFAULT_TOLERATIONS"]
            )
        if self.mutate:
            self.mutate(item, dry_run)
        if not dry_run:
            self.resources[kind, name] = item
        return copy.deepcopy(item)

    def pod_status(self, name):
        pod = self.resources["Pod", name]
        if self.observations < self.terminal_after.get(name, 0):
            # Pending image pulls may have no container status.
            return {**pod, "status": {"phase": "Pending"}}
        if name in self.failures:
            return {**pod, "status": self.failures[name]}
        pod["metadata"]["resourceVersion"] = "10"
        spec = pod["spec"]
        spec["nodeName"] = spec["nodeSelector"]["kubernetes.io/hostname"]
        pod["status"] = {
            "phase": "Succeeded",
            "containerStatuses": [
                {
                    "name": "runtime-smoke",
                    "imageID": self.runtime_image_id or spec["containers"][0]["image"],
                    "restartCount": 0,
                    "state": {"terminated": {"exitCode": 0}},
                }
            ],
        }
        return copy.deepcopy(pod)

    def call(self, *args, document=None, timeout=None):
        if args[0] == "wait":
            assert ("Pod", args[2].removeprefix("pod/")) not in self.resources
            return
        assert args[:2] == ("delete", "--raw")
        resource, name = args[2].split("/")[-2:]
        kind = next(
            key
            for key, value in SMOKE["RESOURCE_ENDPOINTS"].items()
            if value == resource
        )
        item = self.resources[kind, name]["metadata"]
        assert document["preconditions"] == {
            "uid": item["uid"],
            "resourceVersion": item["resourceVersion"],
        }
        self.deleted.append((kind, name))
        del self.resources[kind, name]


def test_plan_binds_role_images_and_physical_nodes():
    kube = Kube()
    plan, digest = SMOKE["review"](kube, RUN, REVISION)
    assert len(digest) == 64
    assert not kube.events
    assert len(plan["nodes"]) == 3
    assert len(plan["pods"]) == 5
    assert plan["source"] == "bf3c3c630bcd3c6beba4419d542c288884fd9ffc"
    assert plan["publication"] == "51256636514"
    assert {item["kind"] for item in plan["setup"]} == {
        "NetworkPolicy",
        "ServiceAccount",
    }
    for pod in plan["pods"]:
        spec = pod["spec"]
        node = spec["nodeSelector"]["kubernetes.io/hostname"]
        container = spec["containers"][0]
        role = container["command"][-1]
        assert role in SMOKE["NODE_ROLES"][node]
        assert not any(
            spec.get(key)
            for key in ("volumes", "automountServiceAccountToken", "hostNetwork")
        )
        assert not any(container.get(key) for key in ("envFrom", "env", "volumeMounts"))
        assert spec["imagePullSecrets"] == [{"name": "gemini-ghcr"}]
        assert container["image"] == SMOKE["IMAGES"][role]
        assert container["imagePullPolicy"] == "Always"
        assert spec["activeDeadlineSeconds"] == 300
        assert container["terminationMessagePolicy"] == "FallbackToLogsOnError"
        assert container["resources"]["limits"]["cpu"] == (
            "250m" if role == "compression" else "500m"
        )
        assert (SMOKE["CONTROL_ROLE"] in spec["nodeSelector"]) == (role == "monitor")
    kube.node_override["uid"] = "new-control-plane-uid"
    with pytest.raises(ValueError, match="worker identity"):
        SMOKE["review"](kube, RUN, REVISION)


def test_protected_execution_cleans_only_exact_created_resources():
    kube = Kube()
    plan, digest = SMOKE["review"](kube, RUN, REVISION)
    with pytest.raises(ValueError, match="Exact reviewed"):
        SMOKE["execute"](kube, plan, digest, "0" * 64)
    assert not kube.events

    receipt = SMOKE["execute"](kube, plan, digest, digest)
    assert len(receipt["verified"]) == 5
    assert [entry[0] for entry in kube.deleted] == ["Pod"] * 5 + [
        "NetworkPolicy",
        "ServiceAccount",
    ]
    assert not kube.resources
    created = [event[1] for event in kube.events if event[0] == "create"]
    assert created == ["ServiceAccount", "NetworkPolicy", *(["Pod"] * 5)]


def test_runtime_digest_mismatch_keeps_no_smoke_pods():
    kube = Kube()
    plan, digest = SMOKE["review"](kube, RUN, REVISION)
    kube.runtime_image_id = "ghcr.io/tusharsariya/gemini-studio@sha256:" + "0" * 64
    with pytest.raises(ValueError, match="Kubelet image pull"):
        SMOKE["execute"](kube, plan, digest, digest)
    assert not kube.resources
    assert [entry[0] for entry in kube.deleted] == ["Pod"] * 5 + [
        "NetworkPolicy",
        "ServiceAccount",
    ]


@pytest.mark.parametrize("kind", ("envFrom", "label", "toleration", "execHook"))
def test_admission_changes_stop_before_creating_any_pod(kind):
    kube = Kube()
    plan, digest = SMOKE["review"](kube, RUN, REVISION)

    def mutate(item, dry_run):
        if item["kind"] != "Pod" or not dry_run:
            return
        container = item["spec"]["containers"][0]
        if kind == "envFrom":
            container["envFrom"] = [{"secretRef": {"name": "extra-secret"}}]
        elif kind == "toleration":
            item["spec"]["tolerations"].append({"operator": "Exists"})
        elif kind == "execHook":
            container["lifecycle"] = {"postStart": {"exec": {"command": ["false"]}}}
        else:
            item["metadata"]["labels"]["app"] = "other"

    kube.mutate = mutate
    with pytest.raises(ValueError):
        SMOKE["execute"](kube, plan, digest, digest)
    assert ("create", "Pod") not in [event[:2] for event in kube.events]
    assert not kube.resources


def test_unexpected_selector_and_replacement_uid_fail_closed():
    kube = Kube()
    kube.unexpected_network_policy = {
        "metadata": {"name": "match-all"},
        "spec": {"podSelector": {}},
    }
    with pytest.raises(ValueError, match="collide"):
        SMOKE["review"](kube, RUN, REVISION)
    pod = SMOKE["resources"](RUN)[1][0]
    kube.create(pod)
    with pytest.raises(ValueError, match="ownership changed"):
        SMOKE["clean_resource"](kube, RUN, "Pod", pod["metadata"]["name"], "old-uid")
    assert not kube.deleted


def test_failed_sync_does_not_interrupt_the_cold_monitor(monkeypatch):
    kube = Kube()
    plan, digest = SMOKE["review"](kube, RUN, REVISION)
    sync_name = SMOKE["fixture_name"](RUN) + "-worker-01-sync"
    monitor_name = SMOKE["fixture_name"](RUN) + "-cp-01-monitor"
    kube.terminal_after[monitor_name] = kube.observations + 3
    kube.failures[sync_name] = {
        "phase": "Failed",
        "containerStatuses": [
            {
                "state": {
                    "terminated": {"message": "Studio image smoke failed at readiness"}
                }
            }
        ],
    }
    sleeps = []
    monkeypatch.setattr(SMOKE["time"], "sleep", sleeps.append)

    with pytest.raises(SMOKE["SmokeFailed"], match=sync_name + ": readiness"):
        SMOKE["execute"](kube, plan, digest, digest)
    assert sleeps == [2, 2]
    assert not kube.resources


def test_cohort_timeout_redacts_raw_termination_and_image_errors(monkeypatch):
    kube = Kube()
    plan, digest = SMOKE["review"](kube, RUN, REVISION)
    sync_name = SMOKE["fixture_name"](RUN) + "-worker-01-sync"
    monitor_name = SMOKE["fixture_name"](RUN) + "-cp-01-monitor"
    kube.failures[sync_name] = {
        "phase": "Failed",
        "containerStatuses": [
            {"state": {"terminated": {"message": "raw output must stay private"}}}
        ],
    }
    kube.failures[monitor_name] = {
        "phase": "Pending",
        "containerStatuses": [
            {
                "state": {
                    "waiting": {
                        "reason": "ImagePullBackOff",
                        "message": "raw registry error",
                    }
                }
            }
        ],
    }
    ticks = iter((0, SMOKE["COHORT_WAIT_SECONDS"]))
    monkeypatch.setattr(SMOKE["time"], "monotonic", lambda: next(ticks))

    with pytest.raises(SMOKE["SmokeFailed"]) as result:
        SMOKE["execute"](kube, plan, digest, digest)
    assert sync_name + ": container failed without an approved diagnostic" in str(
        result.value
    )
    assert monitor_name + ": image pull did not complete" in str(result.value)
    assert "raw" not in str(result.value)
    assert not kube.resources


def test_plan_summary_excludes_pull_secret_and_node_identifiers(monkeypatch, capsys):
    monkeypatch.setitem(SMOKE["STORAGE"], "Kube", lambda *_: Kube())
    monkeypatch.setattr(
        "sys.argv",
        [
            "smoke",
            "plan",
            "--run",
            RUN,
            "--revision",
            REVISION,
            "--kubectl",
            "/kubectl",
            "--kubeconfig",
            "/kubeconfig",
        ],
    )

    assert SMOKE["main"]() == 0
    output = capsys.readouterr().out
    assert set(json.loads(output)) == {
        "digest",
        "revision",
        "publication",
        "source",
        "images",
        "placements",
    }
    assert "gemini-ghcr" not in output
    assert "control-plane-uid" not in output


def test_workflow_uses_only_protected_operator_inputs():
    workflow = yaml.load(
        (ROOT / ".github/workflows/gemini-legacy-image-smoke.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    assert set(workflow["on"]) == {"workflow_dispatch"}
    job = workflow["jobs"]["smoke"]
    assert job["environment"] == "prod"
    assert "github.ref == 'refs/heads/main'" in job["if"]
    assert "github.event.repository.fork == false" in job["if"]
    assert job["concurrency"] == {"group": "tofu-apply", "cancel-in-progress": "false"}
    assert job["permissions"] == {"contents": "read", "id-token": "write"}
    step = job["steps"][-1]
    assert set(step["env"]) == {
        "TALOS_SECRETS_B64",
        "OPERATION",
        "RUN_ID",
        "REVIEWED_DIGEST",
    }
    assert "unset TALOS_SECRETS_B64" in step["run"]
