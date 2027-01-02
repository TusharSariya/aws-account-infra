import copy
from pathlib import Path
import runpy

import pytest


ROOT = Path(__file__).resolve().parents[1]
CANARY = runpy.run_path(str(ROOT / "gemini-physical-storage-canary.py"))
RUN = "a" * 32
IMAGE = CANARY["PINNED_IMAGE"]
WORKERS = CANARY["WORKERS"]
ENDPOINTS = dict.fromkeys(CANARY["ENDPOINTS"], ["8.8.8.8"])


def ready_snapshot(worker):
    identity = WORKERS[worker]
    return {
        "metadata": {"name": worker, "uid": identity["node_uid"]},
        "spec": {},
        "status": {
            "nodeInfo": {
                "systemUUID": identity["system_uuid"],
                "architecture": "amd64",
                "operatingSystem": "linux",
            },
            "conditions": [{"type": "Ready", "status": "True"}]
            + [
                {"type": condition, "status": "False"}
                for condition in ("MemoryPressure", "DiskPressure", "PIDPressure")
            ],
        },
    }


def evidence():
    docs = CANARY["render"](
        RUN, IMAGE, ENDPOINTS, "jobs", {w: ready_snapshot(w) for w in WORKERS}
    )
    records = {}
    (probe,) = [
        entry
        for entry in CANARY["render"](RUN, IMAGE, ENDPOINTS, "setup")["items"]
        if entry["kind"] == "ConfigMap"
    ]
    for worker, fixture in zip(WORKERS, docs["items"], strict=True):
        ns = fixture["metadata"]["namespace"]
        fixture["metadata"]["uid"] = worker + "-job"
        fixture["status"] = {"conditions": [{"type": "Complete", "status": "True"}]}
        pod = copy.deepcopy(fixture["spec"]["template"])
        pod["spec"]["nodeName"] = worker
        pod["metadata"].update(
            namespace=ns,
            ownerReferences=[
                {"controller": True, "kind": "Job", "uid": worker + "-job"},
            ],
        )
        pod["status"] = {
            "phase": "Succeeded",
            "containerStatuses": [
                {
                    "name": "canary",
                    "imageID": IMAGE,
                    "state": {"terminated": {"exitCode": 0}},
                }
            ],
        }
        output = {
            "run": RUN,
            "worker": worker,
            **dict.fromkeys(CANARY["RESULT_FLAGS"], True),
        }
        records[worker] = {
            "node": ready_snapshot(worker),
            "job": fixture,
            "pod": pod,
            "result": output,
            "probe": copy.deepcopy(probe),
        }
    return records


def test_setup_separates_credentials_from_closed_network_and_job_phase():
    setup = CANARY["render"](RUN, IMAGE, ENDPOINTS, "setup")
    objects = {item["metadata"]["name"]: item for item in setup["items"]}
    assert {item["kind"] for item in setup["items"]} == {
        "ServiceAccount",
        "NetworkPolicy",
        "ConfigMap",
    }
    assert objects[CANARY["fixture_name"](RUN) + "-deny"]["spec"] == {
        "podSelector": {"matchLabels": {CANARY["RUN_LABEL"]: RUN}},
        "policyTypes": ["Ingress", "Egress"],
    }
    assert objects[CANARY["fixture_name"](RUN) + "-egress"]["spec"]["egress"] == [
        {"to": [{"ipBlock": {"cidr": "8.8.8.8/32"}}],
         "ports": [{"protocol": "TCP", "port": 443}]},
    ]
    for row in evidence().values():
        pod = row["pod"]["spec"]
        assert not pod["automountServiceAccountToken"]
        assert pod["hostAliases"] == [{"ip": "8.8.8.8", "hostnames": list(ENDPOINTS)}]
        assert pod["containers"][0]["imagePullPolicy"] == "Always"
        assert {v["secret"]["secretName"] for v in pod["volumes"] if "secret" in v} == {
            CANARY["credential_name"](RUN)
        }
        assert pod["restartPolicy"] == "Never"
        assert pod["enableServiceLinks"] is False
        assert pod["imagePullSecrets"] == [{"name": "gemini-ghcr"}]
        assert row["job"]["metadata"]["namespace"] == "homelab-services"
        assert row["pod"]["metadata"]["labels"] == {CANARY["RUN_LABEL"]: RUN}
        assert row["job"]["spec"]["backoffLimit"] == 0


def test_preflight_refuses_wrong_worker_and_unbounded_network():
    with pytest.raises(ValueError):
        CANARY["render"](RUN, IMAGE, dict.fromkeys(ENDPOINTS, ["0.0.0.0/0"]), "setup")
    with pytest.raises(ValueError):
        CANARY["render"](RUN, IMAGE, dict.fromkeys(ENDPOINTS, ["10.0.0.1"]), "setup")
    with pytest.raises(ValueError):
        CANARY["render"](RUN, IMAGE, ENDPOINTS, "jobs")
    nodes = {worker: ready_snapshot(worker) for worker in WORKERS}
    nodes["talos-worker-02"]["metadata"]["uid"] = "replacement"
    with pytest.raises(ValueError, match="worker identity"):
        CANARY["render"](RUN, IMAGE, ENDPOINTS, "jobs", nodes)


@pytest.mark.parametrize(
    "change, message",
    [
        (lambda e: e.pop("talos-worker-02"), "both retained"),
        (
            lambda e: e["talos-worker-01"]["pod"]["spec"].update(
                nodeName="talos-worker-02"
            ),
            "placement",
        ),
        (
            lambda e: e["talos-worker-01"]["job"]["metadata"].update(uid="replacement"),
            "placement",
        ),
        (
            lambda e: e["talos-worker-01"]["pod"]["status"]["containerStatuses"][
                0
            ].update(imageID="other"),
            "Pinned",
        ),
        (
            lambda e: e["talos-worker-02"]["result"].update(freshSession=False),
            "aggregate",
        ),
        (lambda e: e["talos-worker-02"]["result"].update(run="wrong"), "aggregate"),
        (
            lambda e: e["talos-worker-02"]["probe"].update(immutable=False),
            "fixture code",
        ),
        (
            lambda e: e["talos-worker-01"]["pod"]["spec"]["containers"][0].update(
                command=["other"]
            ),
            "command",
        ),
    ],
)
def test_verifier_requires_both_exact_jobs_and_scoped_results(change, message):
    packets = evidence()
    assert CANARY["verify"](RUN, IMAGE, packets, ENDPOINTS)["verifiedWorkerCount"] == 2
    change(packets)
    with pytest.raises(ValueError, match=message):
        CANARY["verify"](RUN, IMAGE, packets, ENDPOINTS)
