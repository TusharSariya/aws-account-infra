from copy import deepcopy
from unittest.mock import Mock

from homelab_capacity.aging_deployment import (
    ADMISSION_GATE,
    GATE_ANNOTATION,
    LANES,
    MODEL_NAMESPACE,
    QUEUE_LABEL,
    SCHEDULING_GATE,
    deployment_handoff,
    deployment_source,
)


def fixture():
    def make(kind, name, uid, owner=None):
        meta = {"namespace": MODEL_NAMESPACE, "name": name, "uid": uid}
        if owner:
            meta["ownerReferences"] = [
                {
                    "apiVersion": "v1" if owner["kind"] == "Pod" else "apps/v1",
                    "kind": owner["kind"],
                    "controller": True,
                    "name": owner["metadata"]["name"],
                    "uid": owner["metadata"]["uid"],
                }
            ]
        return {"kind": kind, "metadata": meta, "spec": {}}

    dep = make("Deployment", "ai-runtime", "dep")
    dep["metadata"]["labels"] = {QUEUE_LABEL: "ai"}
    dep["spec"]["template"] = {
        "metadata": {"annotations": {GATE_ANNOTATION: ADMISSION_GATE}}
    }
    rs = make("ReplicaSet", "ai-runtime-rs", "rs", dep)
    rs["spec"]["template"] = {"spec": {"serviceAccountName": "default"}}
    pod = make("Pod", "ai-runtime-rs-pod", "pod", rs)
    pod["metadata"]["labels"] = {QUEUE_LABEL: "ai"}
    pod["metadata"]["annotations"] = {GATE_ANNOTATION: ADMISSION_GATE}
    pod["spec"]["schedulingGates"] = [{"name": SCHEDULING_GATE}]
    wl = make("Workload", "wl", "wl", pod)
    wl["metadata"]["annotations"] = {GATE_ANNOTATION: ADMISSION_GATE}
    wl["spec"] = {"podSets": [{"count": 1}], "queueName": "ai"}
    return wl, {"pods": [pod], "replicasets": [rs], "deployments": [dep]}


def test_deployment_source_rejects_ungated_replaced_unreviewed_and_running_pods():
    wl, objects = fixture()
    pod = objects["pods"][0]
    reviewed = [{"name": "ai-runtime", "serviceAccount": "default"}]
    assert deployment_source(wl, objects, reviewed) == pod
    assert deployment_source(wl, objects, []) is None
    wrong_identity = deepcopy(objects)
    wrong_identity["deployments"][0]["metadata"]["uid"] = "replacement"
    assert deployment_source(wl, wrong_identity, reviewed) is None
    pod["spec"]["nodeName"] = "retained-worker"
    assert deployment_source(wl, objects, reviewed) is None
    del pod["spec"]["nodeName"]
    pod["metadata"]["annotations"].clear()
    assert deployment_source(wl, objects, reviewed) is None


def test_deployment_handoff_routes_only_the_selected_gated_pod_then_waits_for_kueue():
    wl, objects = fixture()
    pod = objects["pods"][0]
    kube = Mock()
    kube.get.return_value = pod
    grant = {
        "podUID": "pod",
        "workloadUID": "wl",
        "jobUID": "",
        "queue": LANES["secondary"],
    }
    assert (
        deployment_handoff(
            kube, wl, pod, grant | {"podUID": "replacement"}, "secondary"
        )
        is None
    )
    kube.guarded.assert_not_called()
    assert deployment_handoff(kube, wl, pod, grant, "secondary") == "routed"
    assert kube.guarded.call_args.args[2] == [
        {
            "op": "replace",
            "path": "/metadata/labels/kueue.x-k8s.io~1queue-name",
            "value": grant["queue"],
        }
    ]
    kube.guarded.reset_mock()
    pod["metadata"]["labels"][QUEUE_LABEL] = grant["queue"]
    assert deployment_handoff(kube, wl, pod, grant, "secondary") is None
    kube.guarded.assert_not_called()
    wl["spec"]["queueName"] = grant["queue"]
    wl["status"] = {"admission": {"clusterQueue": grant["queue"]}}
    assert deployment_handoff(kube, wl, pod, grant, "secondary") is None
    kube.guarded.assert_not_called()
    wl["status"] = {}
    assert deployment_handoff(kube, wl, pod, grant, "secondary") == "released"
    assert kube.guarded.call_args.args[2] == [
        {
            "op": "remove",
            "path": "/metadata/annotations/kueue.x-k8s.io~1admission-gated-by",
        }
    ]
