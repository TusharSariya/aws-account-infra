import base64
from datetime import UTC, datetime
import hashlib
import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer
import shutil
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
    def __init__(self, existing=False, fail_secret=None):
        self.existing = existing
        self.fail_secret = fail_secret
        self.writes = []
        self.deleted = []

    def get(self, kind, name, ignore=False):
        if kind == "namespace":
            return {"metadata": {"name": name}} if self.existing else None
        assert kind == "node"
        return FIXTURES["ready_snapshot"](name)

    def create(self, document, dry_run=False):
        self.writes.append((document["kind"], document["metadata"]["name"], dry_run))
        name = document["metadata"]["name"]
        if name == self.fail_secret and document["kind"] == "Secret":
            raise RuntimeError("synthetic create failure")
        return {
            "metadata": {
                **document["metadata"],
                "uid": name + "-uid",
                "resourceVersion": "1",
            }
        }

    def delete_credential(self, *fields):
        self.deleted.append(fields)

    def evidence(self, plan, worker):
        return FIXTURES["evidence"]()[worker]


def web_fixture():
    return {
        "kind": "Secret",
        "metadata": {"name": "gemini-active-objects", "namespace": NS},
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
        EXECUTION["execute"](bad, plan, digest, "0" * 64, web_fixture(), {})
    assert bad.writes == []


def test_apply_creates_only_reviewed_fixture_and_cleans_exactly_its_credential_uids():
    kube = KubeFixture()
    plan, digest = review(kube)
    pull = EXECUTION["pull_secret"](NS, "github-actions[bot]", "fixture-token")
    assert (
        EXECUTION["execute"](kube, plan, digest, digest, web_fixture(), pull)[
            "verifiedWorkerCount"
        ]
        == 2
    )
    assert kube.deleted == [
        (NS, "gemini-ghcr", "gemini-ghcr-uid", "1"),
        (NS, "gemini-active-objects", "gemini-active-objects-uid", "1"),
    ]
    real = [kind for kind, _, dry_run in kube.writes if not dry_run]
    assert real == [
        "Namespace",
        "NetworkPolicy",
        "NetworkPolicy",
        "ServiceAccount",
        "ConfigMap",
        "Secret",
        "Secret",
        "Job",
        "Job",
    ]
    failure = KubeFixture(fail_secret="gemini-ghcr")
    with pytest.raises(RuntimeError):
        EXECUTION["execute"](failure, plan, digest, digest, web_fixture(), pull)
    assert failure.deleted == [
        (NS, "gemini-active-objects", "gemini-active-objects-uid", "1")
    ]
    assert not any(kind == "Job" for kind, _, _ in failure.writes)


def test_real_transport_sends_uid_and_revision_preconditions():
    kube = EXECUTION["Kube"]("/fixture/kubectl", "/fixture/kubeconfig")
    calls = []
    kube.call = lambda *args, **options: calls.append((args, options))
    kube.delete_credential(NS, "gemini-ghcr", "fixture-uid", "2")
    assert calls == [
        (
            (
                "delete",
                "--raw",
                f"/api/v1/namespaces/{NS}/secrets/gemini-ghcr",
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
        kube.delete_credential("homelab-services", "gemini-ghcr", "fixture-uid", "2")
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
            kube.delete_credential(NS, "gemini-ghcr", "fixture-uid", "2")
            assert server.received == (
                f"/api/v1/namespaces/{NS}/secrets/gemini-ghcr",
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
        EXECUTION["execute"](kube, plan, digest, reviewed, web_fixture(), {})
    assert kube.writes == []


@pytest.mark.parametrize("fallback_needed", (False, True))
def test_registry_only_distributes_scoped_reusable_password(monkeypatch, fallback_needed):
    media = EXECUTION["MANIFEST_TYPES"][0]
    manifest = json.dumps(
        {"schemaVersion": 2, "mediaType": media, "config": {}, "layers": []}
    ).encode()
    image_digest = "sha256:" + hashlib.sha256(manifest).hexdigest()
    monkeypatch.setitem(EXECUTION["CANARY"], "PINNED_IMAGE", "example@" + image_digest)
    primary = ("job-user", "job-password")
    fallback = ("approved-user", "approved-password")
    username = (fallback if fallback_needed else primary)[0]
    calls = []

    def exchange(path, headers):
        calls.append((path, headers))
        if path.startswith("/v2/"):
            assert path.endswith("/manifests/" + image_digest)
            assert media in headers["Accept"]
            assert headers["Authorization"] in ("Bearer scoped", "Bearer kubelet-pull")
            return manifest
        assert path == EXECUTION["TOKEN_PATH"]
        _, auth = headers["Authorization"].split()
        login = base64.b64decode(auth).decode()
        if fallback_needed and login == "job-user:job-password":
            raise EXECUTION["RegistryDenied"]("synthetic denial")
        if login == username + ":scoped":
            return b'{"token":"kubelet-pull"}'
        assert login == (":".join(fallback if fallback_needed else primary))
        return b'{"token":"scoped","expires_in":300}'

    user, password, method = EXECUTION["registry_preflight"](primary, fallback, get=exchange)
    assert method == "repository-scoped"
    secret = EXECUTION["pull_secret"](NS, user, password)
    config = json.loads(base64.b64decode(secret["data"][".dockerconfigjson"]))
    assert base64.b64decode(config["auths"]["ghcr.io"]["auth"]).decode() == username + ":scoped"
    assert len(calls) == (5 if fallback_needed else 4)


@pytest.mark.parametrize(
    "lifetime, reusable, wrong_digest, error",
    [
        (60, True, False, "bounded temporary"),
        (None, True, False, "bounded temporary"),
        (300, False, False, "bounded temporary"),
        (300, True, True, "pinned image manifest"),
    ],
)
def test_registry_fails_closed_for_unusable_scope(
    monkeypatch, lifetime, reusable, wrong_digest, error
):
    manifest = json.dumps(
        {"schemaVersion": 2, "mediaType": EXECUTION["MANIFEST_TYPES"][0],
         "config": {}, "layers": []}
    ).encode()
    image_digest = "sha256:" + hashlib.sha256(manifest).hexdigest()
    monkeypatch.setitem(EXECUTION["CANARY"], "PINNED_IMAGE", "example@" + image_digest)
    calls = []

    def exchange(path, headers):
        calls.append(path)
        if path.startswith("/v2/"):
            return b"bad" if wrong_digest else manifest
        if len(calls) > 1 and not reusable:
            raise EXECUTION["RegistryDenied"]("synthetic denial")
        return json.dumps({"token": "scoped", "expires_in": lifetime}).encode()

    with pytest.raises(ValueError, match=error):
        EXECUTION["registry_preflight"](
            ("job-user", "job-password"), ("approved-user", "approved-password"),
            get=exchange,
        )
    assert len(calls) <= 3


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

    def denied(*_, **_kwargs):
        assert "GHCR_READ_TOKEN" not in os.environ
        assert not kube.writes
        raise EXECUTION["RegistryDenied"]("private synthetic failure")

    monkeypatch.setitem(main.__globals__, "registry_preflight", denied)
    assert main() == 1
    assert not kube.writes
    output = capsys.readouterr().out
    assert "Protected registry preflight" in output
    assert "private synthetic failure" not in output
    assert "synthetic-protected-value" not in output


@pytest.mark.parametrize("fallback_approved", (False, True))
def test_direct_password_permitted_only_for_confirmed_read_only_actions_token(
    monkeypatch, fallback_approved
):
    username, token = ("job-user", "ephemeral-actions-token")
    fallback = ("approved-user", "persistent-approved-token")
    calls = []

    def exchange(_, user, password):
        calls.append((user, password))
        if fallback_approved and password == token or password == "scoped":
            raise EXECUTION["RegistryDenied"]("denied")
        return "scoped", 300

    preflight = EXECUTION["registry_preflight"]
    monkeypatch.setitem(preflight.__globals__, "registry_token", exchange)
    monkeypatch.setitem(preflight.__globals__, "verify_manifest", lambda *_: None)
    if fallback_approved:
        with pytest.raises(EXECUTION["RegistryPreflightError"], match="bounded temporary"):
            preflight((username, token), fallback, actions_package_read=True)
        assert calls[:2] == [(username, token), fallback]
    else:
        with pytest.raises(EXECUTION["RegistryPreflightError"], match="bounded temporary"):
            preflight((username, token), fallback)
        assert preflight((username, token), fallback, actions_package_read=True) == (
            username, token, "actions-job",
        )
        assert fallback not in calls


def test_registry_only_does_not_touch_cluster_or_aws_credentials(monkeypatch, capsys):
    main = EXECUTION["main"]
    monkeypatch.setattr("sys.argv", ["canary", "registry", "--actions-package-read"])
    monkeypatch.setenv("STUDIO_CANARY_CREDENTIAL_BUNDLE", "not-available")
    monkeypatch.setenv("CANARY_PULL_TOKEN", "ephemeral-actions-token")
    monkeypatch.setenv("CANARY_PULL_USER", "actions-user")

    def no_cluster(*_):
        pytest.fail("registry-only accessed cluster or AWS configuration")

    for name in ("Kube", "canary_secret", "resolve_endpoints", "tls_health"):
        monkeypatch.setitem(main.__globals__, name, no_cluster)

    def registry(primary, fallback, *, actions_package_read):
        assert primary == ("actions-user", "ephemeral-actions-token")
        assert actions_package_read
        return *primary, "actions-job"

    monkeypatch.setitem(main.__globals__, "registry_preflight", registry)
    assert main() == 0
    assert json.loads(capsys.readouterr().out) == {
        "image": FIXTURES["IMAGE"],
        "registryPullVerified": True,
        "method": "actions-job",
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
