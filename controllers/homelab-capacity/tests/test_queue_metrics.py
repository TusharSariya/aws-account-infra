from datetime import UTC, datetime
from http.client import HTTPConnection

from homelab_capacity.queue_metrics import QueueMetrics, queue_samples


def stamp(seconds):
    return datetime.fromtimestamp(seconds, UTC).isoformat()


def condition(kind, seconds):
    return {"type": kind, "status": "True", "lastTransitionTime": stamp(seconds)}


def ref(kind, uid, name, api_version="v1"):
    return {
        "kind": kind,
        "uid": uid,
        "name": name,
        "apiVersion": api_version,
        "controller": True,
    }


def workload(
    uid, namespace, queue, parent, *, created=100, reserved=None, admitted=None
):
    status = {"conditions": []}
    if reserved is not None:
        status["admission"] = {"clusterQueue": "homelab-compute"}
        status["conditions"].append(condition("QuotaReserved", reserved))
    if admitted is not None:
        status["conditions"].append(condition("Admitted", admitted))
    return {
        "metadata": {
            "uid": uid,
            "namespace": namespace,
            "creationTimestamp": stamp(created),
            "ownerReferences": [parent],
        },
        "spec": {"queueName": queue},
        "status": status,
    }


def test_waits_are_grouped_by_class_role_and_actual_phase():
    compression = ref("Job", "job-1", "gemini-compression-sensitive", "batch/v1")
    sync = ref("Job", "job-2", "gemini-sync-sensitive", "batch/v1")
    objects = {
        "workloads": [
            workload("old", "homelab-services", "homelab-background", compression),
            workload(
                "new",
                "homelab-services",
                "homelab-background",
                compression,
                created=140,
            ),
            workload(
                "held", "arc-runners", "ci", ref("Pod", "pod-1", "runner"), reserved=130
            ),
            workload(
                "startup",
                "homelab-services",
                "homelab-background",
                sync,
                reserved=130,
                admitted=200,
            ),
            workload("foreign", "desktop", "other", ref("Pod", "pod-2", "desktop")),
        ],
        "pods": [],
    }
    data = queue_samples(
        objects, now=260, first_eligible={"old": 200}, aging_alert_seconds=1700
    ).decode()
    assert 'role="compression",stage="unreserved"} 160.000' in data
    assert 'role="compression",stage="unreserved"} 2' in data
    assert 'role="compression",stage="eligible_unreserved"} 60.000' in data
    assert 'role="ci",stage="reserved_waiting_admission"} 130.000' in data
    assert 'role="sync",stage="admitted_waiting_start"} 60.000' in data
    assert "1700" in data
    assert "sensitive" not in data and "foreign" not in data

    objects["pods"].append(
        {
            "metadata": {"uid": "sync-task-pod", "ownerReferences": [sync]},
            "status": {
                "containerStatuses": [{"state": {"running": {"startedAt": stamp(255)}}}]
            },
        }
    )
    refreshed = queue_samples(objects, now=265, first_eligible={"old": 200}).decode()
    assert 'role="sync",stage="admitted_waiting_start"' not in refreshed
    assert 'role="compression",stage="unreserved"} 165.000' in refreshed


def test_starts_use_owner_uid_and_terminal_work_is_omitted():
    parent = ref("Pod", "pod-1", "sensitive-web-name")
    web = workload(
        "web",
        "homelab-services",
        "homelab-interactive",
        parent,
        reserved=150,
        admitted=155,
    )
    web["spec"].update(
        priority=1000,
        priorityClassRef={
            "group": "kueue.x-k8s.io",
            "kind": "WorkloadPriorityClass",
            "name": "homelab-interactive",
        },
    )
    objects = {
        "workloads": [web],
        "pods": [
            {
                "metadata": {"uid": "pod-1", "labels": {"app": "open-webui"}},
                "status": {"phase": "Pending"},
            }
        ],
    }
    data = queue_samples(objects, now=175).decode()
    assert (
        'priority_class="interactive",role="chat",stage="admitted_waiting_start"} 20.000'
        in data
    )
    assert "eligible_unreserved" not in data and "aging_alert" not in data

    objects["pods"][0]["status"]["containerStatuses"] = [
        {"lastState": {"terminated": {"startedAt": stamp(160)}}},
    ]
    assert "oldest_wait" not in queue_samples(objects, now=190).decode()
    objects["pods"] = []
    web["status"]["conditions"].append(condition("Finished", 185))
    assert "oldest_wait" not in queue_samples(objects, now=190).decode()


def test_endpoint_serves_last_successful_snapshot_and_no_other_path():
    metrics = QueueMetrics()
    server = metrics.start(0)
    client = HTTPConnection("localhost", server.server_port, timeout=2)
    try:
        client.request("GET", "/metrics")
        response = client.getresponse()
        assert response.status == 503
        response.read()
        metrics.publish({"workloads": [], "pods": []}, now=100)
        client.request("GET", "/metrics")
        response = client.getresponse()
        assert response.status == 200
        assert response.read() == b"homelab_kueue_observed_timestamp_seconds 100.000\n"
        client.request("GET", "/private")
        response = client.getresponse()
        assert response.status == 404
        response.read()
    finally:
        client.close()
        server.shutdown()
        server.server_close()
