from unittest.mock import Mock

from homelab_capacity.aging_native import (
    ADMISSION_GATE,
    BACKGROUND,
    GATE_ANNOTATION,
    LANES,
    NAMESPACE,
    QUEUE_LABEL,
    native_handoff,
)


def test_native_handoff_waits_for_kueue_before_releasing_the_gate():
    queue = LANES["secondary"]
    annotations = {GATE_ANNOTATION: ADMISSION_GATE}
    job = {
        "metadata": {
            "name": "gemini-compression-1",
            "namespace": NAMESPACE,
            "uid": "job",
            "resourceVersion": "1",
            "labels": {QUEUE_LABEL: BACKGROUND},
            "annotations": annotations.copy(),
        },
        "spec": {
            "suspend": True,
            "template": {"spec": {"serviceAccountName": "gemini-compression"}},
        },
    }
    workload = {
        "metadata": {
            "namespace": NAMESPACE,
            "uid": "workload",
            "annotations": annotations.copy(),
            "ownerReferences": [
                {
                    "apiVersion": "batch/v1",
                    "kind": "Job",
                    "uid": "job",
                    "name": job["metadata"]["name"],
                    "controller": True,
                }
            ],
        },
        "spec": {"queueName": BACKGROUND},
    }
    kube = Mock()
    kube.get.return_value = job
    grant = {"jobUID": "job", "workloadUID": "workload", "queue": queue}

    assert (
        native_handoff(kube, workload, grant | {"workloadUID": "old"}, "secondary")
        is None
    )
    kube.get.assert_not_called()
    assert native_handoff(kube, workload, grant, "secondary") == "routed"
    assert kube.guarded.call_args.args[2] == [
        {
            "op": "replace",
            "path": "/metadata/labels/kueue.x-k8s.io~1queue-name",
            "value": queue,
        }
    ]

    kube.guarded.reset_mock()
    job["metadata"]["labels"][QUEUE_LABEL] = queue
    assert native_handoff(kube, workload, grant, "secondary") is None
    kube.guarded.assert_not_called()

    workload["spec"]["queueName"] = queue
    workload["status"] = {"admission": {"clusterQueue": "old"}}
    assert native_handoff(kube, workload, grant, "secondary") is None
    kube.guarded.assert_not_called()
    workload["status"] = {}
    assert native_handoff(kube, workload, grant, "secondary") == "released"
    assert kube.guarded.call_args.args[2] == [
        {
            "op": "remove",
            "path": "/metadata/annotations/kueue.x-k8s.io~1admission-gated-by",
        }
    ]


def test_native_grant_uses_one_generation_and_never_reassigns_an_existing_owner():
    from homelab_capacity.aging_native import GRANT, reserve_native_grant

    queue = LANES["secondary"]
    workload = {
        "metadata": {
            "namespace": NAMESPACE,
            "uid": "workload",
            "annotations": {GATE_ANNOTATION: ADMISSION_GATE},
            "ownerReferences": [
                {
                    "apiVersion": "batch/v1",
                    "kind": "Job",
                    "uid": "job",
                    "name": "gemini-compression-1",
                    "controller": True,
                }
            ],
        },
        "spec": {"queueName": BACKGROUND},
    }
    kube = Mock()
    configmap = {"data": {"jobUID": "", "workloadUID": "", "queue": ""}}
    kube.get.return_value = configmap
    expected = {"jobUID": "job", "workloadUID": "workload", "queue": queue}
    assert reserve_native_grant(kube, workload, "secondary") == expected
    kube.get.assert_called_once_with("configmaps", GRANT, NAMESPACE)
    kube.guarded.assert_called_once_with(
        "configmaps", configmap, [{"op": "add", "path": "/data", "value": expected}]
    )

    kube.guarded.reset_mock()
    configmap["data"] = expected
    assert reserve_native_grant(kube, workload, "secondary") == expected
    workload["metadata"]["uid"] = "replacement"
    assert reserve_native_grant(kube, workload, "secondary") is None
    kube.guarded.assert_not_called()
