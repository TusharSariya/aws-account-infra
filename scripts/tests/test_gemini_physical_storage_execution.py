import base64
import copy
from datetime import UTC, datetime
import hashlib
import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer
import shutil
import socket
import ssl
from threading import Thread
from pathlib import Path
import runpy
import subprocess

import pytest


SCRIPTS = Path(__file__).resolve().parents[1]
EXECUTION = runpy.run_path(str(SCRIPTS / "gemini-physical-storage-execution.py"))
FIXTURES = runpy.run_path(
    str(Path(__file__).with_name("test_gemini_physical_storage_canary.py"))
)
RUN = FIXTURES["RUN"]
NS = EXECUTION["CANARY"]["inputs"](RUN, FIXTURES["IMAGE"])
REV = "c" * 40
WEB_SECRET = EXECUTION["CANARY"]["credential_name"](RUN)
ENDPOINTS = FIXTURES["ENDPOINTS"]


def cert_bundle(tmp_path, cn):
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "2",
            "-subj",
            f"/CN={cn}",
            "-keyout",
            str(tmp_path / "key"),
            "-out",
            str(tmp_path / "cert"),
        ],
        check=True,
        capture_output=True,
    )
    delivery = EXECUTION["DELIVERY"]
    base = f"arn:aws:rolesanywhere:{delivery['REGION']}:{delivery['ACCOUNT']}:"
    return {
        "certificate": (tmp_path / "cert").read_text(),
        "private_key": (tmp_path / "key").read_text(),
        "bucket": delivery["BUCKET"],
        "trust_anchor": base + "trust-anchor/11111111-1111-1111-1111-111111111111",
        "profile": base + "profile/22222222-2222-2222-2222-222222222222",
        "role": f"arn:aws:iam::{delivery['ACCOUNT']}:role/homelab/homelab-gemini-active-web",
    }


def test_canary_uses_fresh_dedicated_leaf_with_existing_scoped_signer(tmp_path):
    good = cert_bundle(tmp_path, "gemini-active-web-canary-" + RUN[:12])
    web, fingerprint = EXECUTION["canary_secret"](RUN, NS, good, datetime.now(UTC))
    assert web["metadata"]["namespace"] == NS and web["immutable"]
    assert len(fingerprint) == 64
    config = base64.b64decode(web["data"]["config"]).decode()
    assert "/objects/tls.key" in config and "--session-duration 900" in config
    bad = cert_bundle(tmp_path, "gemini-active-web-current")
    with pytest.raises(ValueError, match="identify this run"):
        EXECUTION["canary_secret"](RUN, NS, bad, datetime.now(UTC))


class KubeFixture:
    def __init__(self, existing=False, fail_job=False, services=None, policies=None, pods=None):
        self.existing = existing
        self.fail_job = fail_job
        self.writes = []
        self.deleted = []
        self.services = services or []
        self.policies = policies or []
        self.pods = pods or []

    def get(self, kind, name, namespace=None, ignore=False):
        if kind == "node":
            return FIXTURES["ready_snapshot"](name)
        assert namespace == NS and ignore and kind != "Secret"
        return {"metadata": {"name": name}} if self.existing else None

    def list(self, kind, namespace, selector=None):
        if kind == "ciliumclusterwidenetworkpolicies.cilium.io":
            assert namespace is None
            return []
        if kind == "ciliumnetworkpolicies.cilium.io":
            assert namespace == NS
            return [{"spec": {"endpointSelector": {"matchLabels": {"app": "gateway"}}}}]
        assert namespace == NS
        if kind == "pods":
            assert selector == f'{EXECUTION["RUN_LABEL"]}={RUN}'
        return {"services": self.services, "networkpolicies": self.policies, "pods": self.pods}[kind]

    def create(self, document, dry_run=False):
        self.writes.append((document["kind"], document["metadata"]["name"], dry_run))
        name = document["metadata"]["name"]
        if self.fail_job and document["kind"] == "Job":
            raise RuntimeError("synthetic create failure")
        result = copy.deepcopy(document)
        result["metadata"].update(uid=name + "-uid", resourceVersion="1")
        if result["kind"] == "NetworkPolicy" and not dry_run:
            self.policies.append(result)
        return result

    def delete_credential(self, *fields):
        self.deleted.append(fields)

    def evidence(self, plan, worker):
        return FIXTURES["evidence"]()[worker]


def web_fixture():
    return {
        "kind": "Secret",
        "metadata": {"name": WEB_SECRET, "namespace": NS},
        "immutable": True,
        "data": {
            "config": base64.b64encode(b"fixture configuration").decode(),
            "tls.key": base64.b64encode(b"fixture private data").decode(),
        },
    }


def review(kube, ips=None):
    return EXECUTION["review"](
        kube, RUN, dict.fromkeys(ENDPOINTS, ips) if ips else ENDPOINTS, web_fixture(), "b" * 64, REV
    )


def test_review_is_read_only_and_binds_inputs_without_secret_material():
    kube = KubeFixture()
    plan, digest = review(kube)
    assert review(kube)[1] == digest
    assert review(kube, ["1.1.1.1"])[1] != digest
    assert "fixture private data" not in json.dumps(plan)
    summary = EXECUTION["plan_summary"](plan, digest)
    assert summary == {
        "digest": digest,
        "image": FIXTURES["IMAGE"],
        "approvedWorkers": sorted(FIXTURES["WORKERS"]),
        "jobCount": 2,
        "endpointAddressCount": 1,
        "approvedAwsEndpoints": ENDPOINTS,
        "reviewedTlsEndpointsPinned": True,
        "registryPullVerified": True,
    }
    assert all(value not in json.dumps(summary) for value in (RUN, NS, REV, "b" * 64))
    assert web_fixture()["data"]["tls.key"] not in json.dumps(plan)
    assert kube.writes == []
    with pytest.raises(ValueError, match="reuse"):
        review(KubeFixture(existing=True))
    bad = KubeFixture()
    with pytest.raises(ValueError, match="Exact reviewed"):
        EXECUTION["execute"](bad, plan, digest, "0" * 64, web_fixture())
    assert bad.writes == []


def test_apply_creates_only_reviewed_fixture_and_cleans_exactly_its_credential_uids():
    kube = KubeFixture()
    plan, digest = review(kube)
    assert EXECUTION["execute"](kube, plan, digest, digest, web_fixture())[
        "verifiedWorkerCount"
    ] == 2
    assert kube.deleted == [(NS, WEB_SECRET, WEB_SECRET + "-uid", "1")]
    real = [kind for kind, _, dry_run in kube.writes if not dry_run]
    assert real == ["NetworkPolicy", "NetworkPolicy", "ServiceAccount", "ConfigMap", "Secret", "Job", "Job"]
    assert {name for kind, name, _ in kube.writes if kind == "Secret"} == {WEB_SECRET}
    failure = KubeFixture(fail_job=True)
    with pytest.raises(RuntimeError):
        EXECUTION["execute"](failure, plan, digest, digest, web_fixture())
    assert failure.deleted == [(NS, WEB_SECRET, WEB_SECRET + "-uid", "1")]
    assert not any(kind == "Job" and not dry for kind, _, dry in failure.writes)


def test_real_transport_sends_uid_and_revision_preconditions():
    kube = EXECUTION["Kube"]("/fixture/kubectl", "/fixture/kubeconfig")
    calls = []
    kube.call = lambda *args, **options: calls.append((args, options))
    kube.delete_credential(NS, WEB_SECRET, "fixture-uid", "2")
    assert calls == [
        (
            (
                "delete",
                "--raw",
                f"/api/v1/namespaces/{NS}/secrets/{WEB_SECRET}",
                "-f",
                "-",
            ),
            {
                "document": {
                    "apiVersion": "v1",
                    "kind": "DeleteOptions",
                    "preconditions": {"uid": "fixture-uid", "resourceVersion": "2"},
                }
            },
        )
    ]
    with pytest.raises(ValueError, match="Unsafe"):
        kube.delete_credential(NS, "gemini-ghcr", "fixture-uid", "2")
    with pytest.raises(ValueError, match="Unsafe"):
        kube.delete_credential(NS, "other-secret", "fixture-uid", "2")


@pytest.mark.skipif(
    not shutil.which("kubectl"), reason="kubectl required for transport check"
)
def test_kubectl_transmits_cleanup_preconditions_to_disposable_loopback(tmp_path):
    class Handler(BaseHTTPRequestHandler):
        def do_DELETE(self):
            if self.headers.get("Transfer-Encoding") == "chunked":
                chunks = []
                while size := int(self.rfile.readline().strip(), 16):
                    chunks.append(self.rfile.read(size))
                    self.rfile.read(2)
                payload = b"".join(chunks)
            else:
                payload = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.server.received = (self.path.split("?", 1)[0], json.loads(payload))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"kind":"Status","status":"Success"}')

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        config = {
            "apiVersion": "v1",
            "kind": "Config",
            "current-context": "fixture",
            "clusters": [
                {
                    "name": "fixture",
                    "cluster": {"server": f"http://127.0.0.1:{server.server_port}"},
                }
            ],
            "users": [{"name": "fixture", "user": {}}],
            "contexts": [
                {
                    "name": "fixture",
                    "context": {"cluster": "fixture", "user": "fixture"},
                }
            ],
        }
        kubeconfig = tmp_path / "kubeconfig"
        kubeconfig.write_text(json.dumps(config))
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            kube = EXECUTION["Kube"](shutil.which("kubectl"), str(kubeconfig))
            kube.delete_credential(NS, WEB_SECRET, "fixture-uid", "2")
            assert server.received == (
                f"/api/v1/namespaces/{NS}/secrets/{WEB_SECRET}",
                {
                    "apiVersion": "v1",
                    "kind": "DeleteOptions",
                    "preconditions": {"uid": "fixture-uid", "resourceVersion": "2"},
                },
            )
        finally:
            server.shutdown()
            worker.join()


def test_dns_snapshot_is_exact_and_refuses_missing_or_private_addresses():
    calls = []

    def resolve(hostname, port, family, socktype):
        calls.append((hostname, port, family, socktype))
        addresses = ["1.1.1.1", "8.8.8.8", "1.1.1.1"]
        return [(family, socktype, 6, "", (ip, port)) for ip in addresses]

    assert EXECUTION["resolve_endpoints"](resolve) == dict.fromkeys(
        ENDPOINTS, ["1.1.1.1", "8.8.8.8"]
    )
    assert [call[0] for call in calls] == list(ENDPOINTS)
    assert all(call[1] == 443 for call in calls)
    with pytest.raises(ValueError, match="public IPv4"):
        EXECUTION["resolve_endpoints"](lambda *_: [])
    with pytest.raises(ValueError, match="exact canary endpoint"):
        EXECUTION["CANARY"]["endpoint_aliases"]({"unexpected.example": ["1.1.1.1"]})


def test_dns_rotation_changes_plan_and_prevents_cluster_write():
    kube = KubeFixture()
    _, reviewed = review(kube, ["1.1.1.1", "8.8.8.8"])
    assert reviewed == review(kube, ["8.8.8.8", "1.1.1.1"])[1]
    plan, digest = review(kube, ["1.1.1.2", "8.8.8.8"])
    with pytest.raises(ValueError, match="Exact reviewed"):
        EXECUTION["execute"](kube, plan, digest, reviewed, web_fixture())
    assert kube.writes == []


def test_registry_proves_exact_image_using_only_protected_credential(monkeypatch):
    media = EXECUTION["MANIFEST_TYPES"][0]
    manifest = json.dumps(
        {"schemaVersion": 2, "mediaType": media, "config": {}, "layers": []}
    ).encode()
    image_digest = "sha256:" + hashlib.sha256(manifest).hexdigest()
    monkeypatch.setitem(EXECUTION["CANARY"], "PINNED_IMAGE", "example@" + image_digest)
    credential = ("approved-user", "approved-password")
    calls = []
    states = {}

    def exchange(path, headers):
        calls.append(path)
        if path.startswith("/v2/"):
            assert path.endswith("/manifests/" + image_digest)
            assert media in headers["Accept"]
            assert headers["Authorization"] == "Bearer scoped"
            return manifest
        assert path == EXECUTION["TOKEN_PATH"]
        _, auth = headers["Authorization"].split()
        login = base64.b64decode(auth).decode()
        assert login == ":".join(credential)
        return b'{"token":"scoped"}'

    assert EXECUTION["registry_preflight"](credential, get=exchange, diagnostic=states) is None
    assert states == {"phase": "manifest", "status": "manifest-verified", "httpStatus": 200}
    assert len(calls) == 2


def test_registry_wrong_digest_fails_closed():
    states = {}

    def exchange(path, headers):
        if path.startswith("/v2/"):
            return b"fixture wrong manifest"
        assert headers["Authorization"] == "Basic " + base64.b64encode(b"job-user:job-password").decode()
        return b'{"token":"scoped"}'

    with pytest.raises(ValueError, match="pinned image manifest"):
        EXECUTION["registry_preflight"](
            ("job-user", "job-password"), get=exchange, diagnostic=states,
        )
    assert states == {"phase": "manifest", "status": "manifest-digest-mismatch", "httpStatus": None}


def test_cli_registry_failure_prevents_all_cluster_writes(monkeypatch, capsys):
    kube = KubeFixture()
    _, reviewed = review(kube)
    main = EXECUTION["main"]
    monkeypatch.setattr("sys.argv", [
        "canary", "apply", "--run", RUN, "--revision", REV,
        "--kubeconfig", "/fixture/config", "--kubectl", "/fixture/kubectl",
        "--expected-digest", reviewed, "--reviewed-endpoints", json.dumps(ENDPOINTS),
    ])
    monkeypatch.setenv("STUDIO_CANARY_CREDENTIAL_BUNDLE", "{}")
    monkeypatch.setenv("GHCR_READ_TOKEN", "synthetic-protected-value")
    monkeypatch.setitem(main.__globals__, "Kube", lambda *_: kube)
    monkeypatch.setitem(main.__globals__, "tls_health", lambda endpoints: None)
    monkeypatch.setitem(
        main.__globals__, "canary_secret", lambda *_: (web_fixture(), "b" * 64)
    )

    def denied(*_, diagnostic):
        assert "GHCR_READ_TOKEN" not in os.environ
        assert not kube.writes
        diagnostic.update(phase="token", status="http-error", httpStatus=403)
        raise EXECUTION["RegistryPreflightError"]("private synthetic failure", "http-error")

    monkeypatch.setitem(main.__globals__, "registry_preflight", denied)
    assert main() == 1
    assert not kube.writes
    output = capsys.readouterr().out
    assert json.loads(output)["registryPullVerified"] is False
    assert "private synthetic failure" not in output
    assert "synthetic-protected-value" not in output


def test_registry_only_does_not_touch_cluster_or_aws_credentials(monkeypatch, capsys):
    main = EXECUTION["main"]
    monkeypatch.setattr("sys.argv", ["canary", "registry"])
    monkeypatch.setenv("STUDIO_CANARY_CREDENTIAL_BUNDLE", "not-available")
    monkeypatch.setenv("GHCR_READ_TOKEN", "protected-registry-token")
    monkeypatch.setenv("GHCR_READ_USER", "protected-user")

    def no_cluster(*_):
        pytest.fail("registry-only accessed cluster or AWS configuration")

    for name in ("Kube", "canary_secret", "resolve_endpoints", "tls_health"):
        monkeypatch.setitem(main.__globals__, name, no_cluster)

    def registry(credential, *, diagnostic):
        assert credential == ("protected-user", "protected-registry-token")
        diagnostic.update(phase="manifest", status="manifest-verified", httpStatus=200)

    monkeypatch.setitem(main.__globals__, "registry_preflight", registry)
    assert main() == 0
    assert json.loads(capsys.readouterr().out) == {
        "image": FIXTURES["IMAGE"],
        "registryPullVerified": True,
        "registryStatus": {"phase": "manifest", "status": "manifest-verified", "httpStatus": 200},
    }


@pytest.mark.parametrize("tamper", (False, True))
def test_apply_uses_reviewed_dns_snapshot_and_checks_tls_before_writes(
    monkeypatch, capsys, tamper
):
    kube = KubeFixture()
    _, reviewed = review(kube)
    endpoints = dict.fromkeys(ENDPOINTS, ["1.1.1.1"]) if tamper else ENDPOINTS
    monkeypatch.setattr("sys.argv", [
        "canary", "apply", "--run", RUN, "--revision", REV,
        "--kubeconfig", "/fixture/config", "--kubectl", "/fixture/kubectl",
        "--expected-digest", reviewed, "--reviewed-endpoints", json.dumps(endpoints),
    ])
    monkeypatch.setenv("STUDIO_CANARY_CREDENTIAL_BUNDLE", "{}")
    main = EXECUTION["main"]
    monkeypatch.setitem(main.__globals__, "Kube", lambda *_: kube)
    monkeypatch.setitem(main.__globals__, "canary_secret", lambda *_: (web_fixture(), "b" * 64))

    def refuse(*_):
        pytest.fail("apply re-resolved DNS or ran preflight after a TLS failure")

    checks = []

    def tls(snapshot):
        checks.append(snapshot)
        raise OSError("synthetic unreachable approved address")

    monkeypatch.setitem(main.__globals__, "resolve_endpoints", refuse)
    monkeypatch.setitem(main.__globals__, "tls_health", tls)
    monkeypatch.setitem(main.__globals__, "registry_preflight", refuse)
    assert main() == 1
    assert checks == ([] if tamper else [ENDPOINTS])
    assert kube.writes == []
    assert "synthetic unreachable" not in capsys.readouterr().out


def test_tls_checks_each_reviewed_address_with_original_hostname():
    from contextlib import contextmanager
    from types import SimpleNamespace

    calls = []

    @contextmanager
    def connect(target, *, timeout):
        assert target[1] == 443 and timeout == 4
        yield target[0]

    @contextmanager
    def tls(address, *, server_hostname):
        calls.append((server_hostname, address))
        yield

    endpoints = dict.fromkeys(ENDPOINTS, ["1.1.1.1", "8.8.8.8"])
    EXECUTION["tls_health"](
        endpoints, connect=connect, make_context=lambda: SimpleNamespace(wrap_socket=tls),
    )
    assert sorted(calls) == sorted((host, ip) for host in endpoints for ip in endpoints[host])


@pytest.mark.parametrize(
    "fixture, message",
    [
        ({"services": [{"spec": {"selector": {EXECUTION["RUN_LABEL"]: RUN}}}]}, "Service selector"),
        ({"services": [{"spec": {"selector": {"controller-uid": "maybe-generated"}}}]}, "Service selector"),
        ({"policies": [{"metadata": {"name": "default"}, "spec": {"podSelector": {}}}]}, "NetworkPolicy selector"),
        ({"policies": [{"metadata": {"name": "old"}, "spec": {"podSelector": {
            "matchExpressions": [{"key": "app", "operator": "DoesNotExist"}]
        }}}]}, "NetworkPolicy selector"),
        ({"pods": [{}]}, "existing Pod"),
    ],
)
def test_review_refuses_selector_collisions_before_any_write(fixture, message):
    kube = KubeFixture(**fixture)
    with pytest.raises(ValueError, match=message):
        review(kube)
    assert not kube.writes


def test_review_accepts_nonmatching_application_selectors():
    kube = KubeFixture(
        services=[{"spec": {}}, {"spec": {"selector": {"app": "gemini-studio"}}}],
        policies=[{"metadata": {"name": "studio"}, "spec": {
            "podSelector": {"matchExpressions": [
                {"key": "app", "operator": "In", "values": ["gemini-studio"]}
            ]},
        }}],
    )
    plan, _ = review(kube)
    assert all(
        resource["metadata"]["namespace"] == NS for resource in plan["setup"] + plan["jobs"]
    )


def test_new_selector_before_job_refuses_admission_and_removes_only_web_secret():
    class CollidingKube(KubeFixture):
        def create(self, document, dry_run=False):
            result = super().create(document, dry_run)
            if document["kind"] == "Secret" and not dry_run:
                self.services.append({"spec": {"selector": {EXECUTION["RUN_LABEL"]: RUN}}})
            return result

    kube = CollidingKube()
    plan, digest = review(kube)
    with pytest.raises(ValueError, match="Service selector"):
        EXECUTION["execute"](kube, plan, digest, digest, web_fixture())
    assert not any(kind == "Job" for kind, _, _ in kube.writes)
    assert kube.deleted == [(NS, WEB_SECRET, WEB_SECRET + "-uid", "1")]


@pytest.mark.parametrize(
    "error, status",
    [
        (socket.gaierror("fixture secret"), "dns-error"),
        (ssl.SSLError("fixture secret"), "tls-error"),
        (TimeoutError("fixture secret"), "timeout"),
        (OSError("fixture secret"), "transport-error"),
    ],
)
def test_registry_transport_errors_are_classified(monkeypatch, error, status):
    _fake_registry(monkeypatch, [error])
    diagnostic = {}
    with pytest.raises(EXECUTION["RegistryPreflightError"]):
        EXECUTION["registry_preflight"](("synthetic-user", "synthetic-password"), diagnostic=diagnostic)
    assert diagnostic == {"phase": "token", "status": status, "httpStatus": None}


def _fake_registry(monkeypatch, results):
    requests = []

    class Response:
        def __init__(self, status, data):
            self.status, self.data = status, data

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def read(self, _):
            assert self.status == 200, "non-success response body was read"
            return self.data

    class Connection:
        def __init__(self, host, *, timeout):
            assert host == "ghcr.io" and timeout == 8

        def request(self, verb, path, *, headers):
            assert verb == "GET"
            assert headers["User-Agent"] == "gemini-physical-storage-canary/1"
            requests.append(path)

        def getresponse(self):
            entry = results.pop(0)
            if isinstance(entry, Exception):
                raise entry
            return Response(*entry)

        def close(self):
            pass

    monkeypatch.setattr(EXECUTION["http"].client, "HTTPSConnection", Connection)
    return requests


@pytest.mark.parametrize(
    "results, phase, code",
    [
        ([(403, b"fixture secret")], "token", 403),
        ([(200, b'{"token":"fixture"}'), (404, b"fixture secret")], "manifest", 404),
        ([(307, b"fixture secret")], "token", 307),
    ],
)
def test_registry_http_failure_includes_phase_and_status_only(monkeypatch, results, phase, code):
    requests = _fake_registry(monkeypatch, list(results))
    diagnostic = {}
    with pytest.raises(EXECUTION["RegistryPreflightError"]):
        EXECUTION["registry_preflight"](("synthetic-user", "synthetic-password"), diagnostic=diagnostic)
    assert diagnostic == {"phase": phase, "status": "http-error", "httpStatus": code}
    assert len(requests) == len(results)
    assert requests[0] == "/token?service=ghcr.io&scope=repository%3Atusharsariya%2Fgemini-studio%3Apull"


def test_registry_missing_protected_identity_makes_no_request(monkeypatch):
    requests = _fake_registry(monkeypatch, [])
    diagnostic = {}
    with pytest.raises(EXECUTION["RegistryPreflightError"]):
        EXECUTION["registry_preflight"](("", ""), diagnostic=diagnostic)
    assert diagnostic == {"phase": "credential", "status": "identity-missing", "httpStatus": None}
    assert not requests


def test_admission_injected_secret_reference_refuses_job_create():
    class InjectingKube(KubeFixture):
        def create(self, document, dry_run=False):
            result = super().create(document, dry_run)
            if document["kind"] == "Job":
                assert dry_run
                result["spec"]["template"]["spec"]["volumes"][1]["secret"]["secretName"] = "production"
            return result

    kube = InjectingKube()
    plan, digest = review(kube)
    with pytest.raises(ValueError, match="volume source"):
        EXECUTION["execute"](kube, plan, digest, digest, web_fixture())
    assert not any(kind == "Job" and not dry for kind, _, dry in kube.writes)
    assert kube.deleted == [(NS, WEB_SECRET, WEB_SECRET + "-uid", "1")]
