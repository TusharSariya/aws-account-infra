from copy import deepcopy
from pathlib import Path
import runpy

import pytest

ROOT = Path(__file__).resolve().parents[1]
DB = runpy.run_path(str(ROOT / "gemini-physical-database-canary.py"))
RUN = "a" * 32


def fixture_node(name, identity):
    return {
        "metadata": {"name": name, "uid": identity["node_uid"]},
        "status": {
            "nodeInfo": {
                "systemUUID": identity["system_uuid"],
                "architecture": "amd64",
                "operatingSystem": "linux",
            },
            "conditions": [
                {"type": key, "status": value}
                for key, value in (
                    ("Ready", "True"),
                    ("MemoryPressure", "False"),
                    ("DiskPressure", "False"),
                    ("PIDPressure", "False"),
                )
            ],
        },
        "spec": {},
    }


def plan_for(*, nodes=None, addresses=None):
    if nodes is None:
        nodes = {
            name: fixture_node(name, entry) for name, entry in DB["WORKERS"].items()
        }
    return DB["build_plan"](RUN, "b" * 40, addresses or ["8.8.8.8"], nodes)


def test_review_pins_public_pooler_and_has_no_credentials():
    plan, digest = plan_for()
    assert plan_for()[1] == digest
    assert plan_for(addresses=["8.8.4.4"])[1] != digest
    assert plan["setup"][1]["spec"]["egress"] == [
        {
            "to": [{"ipBlock": {"cidr": "8.8.8.8/32"}}],
            "ports": [{"protocol": "TCP", "port": 5432}],
        }
    ]
    assert plan["setup"][0]["spec"] == {
        "podSelector": {"matchLabels": {DB["LABEL"]: RUN}},
        "policyTypes": ["Ingress", "Egress"],
    }
    assert {entry["kind"] for entry in plan["setup"]} == {
        "NetworkPolicy",
        "ServiceAccount",
        "ConfigMap",
    }
    assert plan["namespace"] == "homelab-services"
    for pod in plan["pods"]:
        assert pod["metadata"]["labels"] == {DB["LABEL"]: RUN}
        spec = pod["spec"]
        assert spec["nodeSelector"]["kubernetes.io/hostname"] in DB["WORKERS"]
        assert spec["automountServiceAccountToken"] is False
        assert spec["hostAliases"] == [{"ip": "8.8.8.8", "hostnames": [DB["HOST"]]}]
        assert [
            v["secret"]["secretName"] for v in spec["volumes"] if "secret" in v
        ] == [DB["credential_name"](RUN)]
        assert spec["imagePullSecrets"] == [{"name": "gemini-ghcr"}]


@pytest.mark.parametrize(
    "address", ["::1", "10.23.0.1", "127.0.0.1", "169.254.169.254", "224.0.0.1"]
)
def test_review_refuses_non_public_or_non_ipv4_addresses(address):
    with pytest.raises(ValueError):
        plan_for(addresses=[address])


def test_review_rejects_missing_or_replaced_worker():
    nodes = {name: fixture_node(name, entry) for name, entry in DB["WORKERS"].items()}
    with pytest.raises(ValueError, match="Both physical"):
        plan_for(nodes={})
    nodes["talos-worker-02"]["metadata"]["uid"] = "fixture-replacement"
    with pytest.raises(ValueError, match="identity"):
        plan_for(nodes=nodes)


class CleanupFixture:
    def __init__(self, pod, *, replace=False):
        self.pod = pod
        self.replace = replace
        self.calls = []

    def get(self, *_args, **_kwargs):
        response = deepcopy(self.pod)
        response["metadata"]["resourceVersion"] = "20"
        if self.replace:
            response["metadata"]["uid"] = "replacement"
        return response

    def call(self, *args, document):
        self.calls.append((args, document))


def test_cleanup_uses_own_uid_and_current_resource_version():
    plan, _ = plan_for()
    pod = plan["pods"][0]
    pod["metadata"].update(uid="fixture-original", resourceVersion="5")
    kube = CleanupFixture(pod)
    DB["cleanup"](kube, plan["namespace"], RUN, pod, pod["metadata"])
    assert kube.calls == [
        (
            (
                "delete",
                "--raw",
                f"/api/v1/namespaces/{plan['namespace']}/pods/{pod['metadata']['name']}",
                "-f",
                "-",
            ),
            {
                "apiVersion": "v1",
                "kind": "DeleteOptions",
                "preconditions": {"uid": "fixture-original", "resourceVersion": "20"},
            },
        )
    ]
    replacement = CleanupFixture(pod, replace=True)
    with pytest.raises(ValueError, match="replacement"):
        DB["cleanup"](replacement, plan["namespace"], RUN, pod, pod["metadata"])
    assert replacement.calls == []


def test_only_runtime_password_goes_into_immutable_secret():
    ns = DB["namespace_for"](RUN)
    secret = DB["runtime_secret"](ns, RUN, "f" * 32)
    assert secret["immutable"] is True
    assert list(secret["data"]) == ["runtime"]
    with pytest.raises(ValueError, match="credential"):
        DB["runtime_secret"](ns, RUN, "invalid")


def test_failed_probe_cleans_only_owned_pod_and_runtime_secret(monkeypatch):
    plan, digest = plan_for()

    class ClusterFixture:
        def __init__(self):
            self.objects = {}
            self.removed = []

        def create(self, document, dry_run=False):
            value = deepcopy(document)
            name = value["metadata"]["name"]
            value["metadata"].update(uid=name + "-uid", resourceVersion="101")
            if not dry_run:
                self.objects[(document["kind"].lower(), name)] = value
            return value

        def get(self, kind, name, namespace, ignore=False):
            value = deepcopy(self.objects.get((kind, name)))
            if value is not None and kind == "pod":
                value["metadata"]["resourceVersion"] = "105"
            return value

        def list(self, kind, namespace=None, selector=None):
            return [
                value
                for (resource, _), value in self.objects.items()
                if resource in {"networkpolicy"} and kind == "networkpolicies"
            ]

        def call(self, *args, document):
            self.removed.append((args[2].rsplit("/", 1)[-1], document["preconditions"]))

    cluster = ClusterFixture()

    def failed_probe(*_args):
        raise ValueError("simulated TLS proof failure")

    monkeypatch.setitem(DB["execute"].__globals__, "evidence", failed_probe)
    with pytest.raises(ValueError, match="simulated TLS proof failure"):
        DB["execute"](cluster, plan, digest, digest, "f" * 32)
    pod_name = plan["pods"][0]["metadata"]["name"]
    secret_name = DB["credential_name"](RUN)
    assert cluster.removed == [
        (pod_name, {"uid": pod_name + "-uid", "resourceVersion": "105"}),
        (secret_name, {"uid": secret_name + "-uid", "resourceVersion": "101"}),
    ]


@pytest.mark.parametrize(
    "kind, resource",
    [
        ("services", {"spec": {"selector": {DB["LABEL"]: RUN}}}),
        (
            "networkpolicies",
            {"metadata": {"name": "default"}, "spec": {"podSelector": {}}},
        ),
        ("ciliumclusterwidenetworkpolicies.cilium.io", {"spec": {}}),
        (
            "ciliumnetworkpolicies.cilium.io",
            {"spec": {"endpointSelector": {"matchExpressions": []}}},
        ),
    ],
)
def test_shared_namespace_cannot_select_proof_pods(kind, resource):
    plan, _ = plan_for()

    class Fixtures:
        def list(self, requested, *_args):
            return [resource] if requested == kind else []

    with pytest.raises(ValueError):
        DB["check_isolation"](Fixtures(), plan)


def test_pod_dry_run_refuses_extra_credentials():
    plan, _ = plan_for()
    expected = plan["pods"][0]["spec"]
    DB["reviewed_pod"](deepcopy(expected), expected)
    admission = deepcopy(expected)
    admission["containers"][0]["envFrom"] = [{"secretRef": {"name": "unexpected"}}]
    with pytest.raises(ValueError, match="credentials"):
        DB["reviewed_pod"](admission, expected)
