import base64
from datetime import UTC, datetime
import json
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
REV = "a" * 40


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
        kube, RUN, ips or ["8.8.8.8"], web_fixture(), "b" * 64, REV
    )


def test_review_is_read_only_and_binds_inputs_without_secret_material():
    kube = KubeFixture()
    plan, digest = review(kube)
    assert review(kube)[1] == digest
    assert review(kube, ["1.1.1.1"])[1] != digest
    assert "fixture private data" not in json.dumps(plan)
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
