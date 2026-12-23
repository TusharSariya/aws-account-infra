from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import socket
import pytest
import threading
import time
from homelab_capacity.gateway import Server, Handler


class Activity:
    healthy = True

    def __init__(self):
        self.active = self.begins = 0

    def begin(self):
        self.active += 1
        self.begins += 1

    def finish(self):
        self.active -= 1


def gateway(backend):
    server = Server(("127.0.0.1", 0), Handler)
    server.activity = Activity()
    server.backend = backend
    server.wake_paths = set()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_cold_post_gets_retry_without_replay():
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    address = probe.getsockname()
    server = gateway(address)
    try:
        client = http.client.HTTPConnection(*server.server_address, timeout=8)
        client.request("POST", "/submit", b"private-body")
        response = client.getresponse()
        assert response.status == 503 and response.getheader("Retry-After") == "10"
        assert b"private-body" not in response.read()
        assert server.activity.begins == 1
        client.close()
    finally:
        probe.close()
        server.shutdown()
        server.server_close()


def test_legacy_studio_parked_token_stays_closed_before_tracking():
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    server = gateway(probe.getsockname())
    server.chat_policy = True
    server.studio_login = "owner@example.test"
    server.activity.chat_drain = "parked:gemini-release:123:fixture"
    assert not server.portable_studio
    try:
        client = http.client.HTTPConnection(*server.server_address, timeout=8)
        client.request(
            "POST",
            "/api/images/generate",
            headers={"tailscale-user-login": server.studio_login},
        )
        response = client.getresponse()
        assert response.status == 503 and response.getheader("Retry-After") == "10"
        response.read()
        assert server.activity.begins == 0
        client.close()
    finally:
        probe.close()
        server.shutdown()
        server.server_close()


def test_legacy_studio_acknowledges_a_parked_token_without_rewriting_it(monkeypatch):
    import json
    from pathlib import Path
    from types import SimpleNamespace

    from homelab_capacity.gateway import Activity as RealActivity
    from homelab_capacity.gateway import STARTUP_ACK, STUDIO_REQUEST

    token = "parked:gemini-release:123:fixture"
    lease_annotations = {"homelab.tfdraw.dev/chat-drain": token}
    response = SimpleNamespace(
        status=200,
        read=lambda _: json.dumps(
            {"metadata": {"annotations": lease_annotations}}
        ).encode(),
        will_close=False,
    )
    payloads = []
    activity = RealActivity.__new__(RealActivity)
    activity._conn = SimpleNamespace(
        request=lambda *_, body, **_kwargs: payloads.append(json.loads(body)),
        getresponse=lambda: response,
    )
    activity.uid = "gateway"
    activity.path = "/lease"
    activity.chat_backend = ("studio", 3001)
    activity.chat_drain = token
    monkeypatch.setattr(Path, "read_text", lambda _: "synthetic-token")

    activity._patch_lease(0, 12, 10)
    annotations = payloads[0]["metadata"]["annotations"]
    assert annotations[STARTUP_ACK] == token
    assert annotations["homelab.tfdraw.dev/active"] == "0"
    assert "homelab.tfdraw.dev/chat-drain" not in annotations
    assert STUDIO_REQUEST not in annotations
    assert activity.chat_drain == token


def test_http_post_auth_and_response_stream_are_preserved_once():
    received = []

    class Backend(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(
                (
                    self.headers.get("Authorization"),
                    self.rfile.read(int(self.headers["Content-Length"])),
                )
            )
            self.send_response(200)
            self.send_header("Content-Length", "6")
            self.end_headers()
            self.wfile.write(b"result")

        def log_message(self, *_args):
            pass

    backend = ThreadingHTTPServer(("127.0.0.1", 0), Backend)
    threading.Thread(target=backend.serve_forever, daemon=True).start()
    server = gateway(backend.server_address)
    try:
        client = http.client.HTTPConnection(*server.server_address, timeout=8)
        client.request("POST", "/submit", b"body", {"Authorization": "Bearer fixture"})
        result = client.getresponse()
        assert result.status == 200 and result.read() == b"result"
        assert received == [("Bearer fixture", b"body")]
        client.close()
    finally:
        server.shutdown()
        server.server_close()
        backend.shutdown()
        backend.server_close()


def test_health_checks_do_not_generate_demand():
    server = gateway(("127.0.0.1", 1))
    try:
        client = http.client.HTTPConnection(*server.server_address, timeout=8)
        client.request("GET", "/_power/healthz")
        assert client.getresponse().status == 200
        assert server.activity.begins == 0
        client.close()
    finally:
        server.shutdown()
        server.server_close()


def test_cold_expect_upload_records_demand_without_accepting_body():
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    server = gateway(probe.getsockname())
    try:
        with socket.create_connection(server.server_address, timeout=8) as client:
            client.sendall(
                b"POST /upload HTTP/1.1\r\nHost: fixture\r\nExpect: 100-continue\r\nContent-Length: 100\r\n\r\n"
            )
            response = client.recv(4096)
            assert response.startswith(b"HTTP/1.1 503")
            assert server.activity.begins == 1
    finally:
        probe.close()
        server.shutdown()
        server.server_close()


def test_websocket_upgrade_and_early_frame_are_preserved():
    received = []
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def backend():
        conn, _ = listener.accept()
        with conn:
            data = b""
            while b"\r\n\r\n" not in data:
                data += conn.recv(1)
            received.append(data)
            conn.sendall(
                b"HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n\r\n"
            )
            frame = conn.recv(6)
            received.append(frame)
            conn.sendall(frame)

    thread = threading.Thread(target=backend, daemon=True)
    thread.start()
    server = gateway(listener.getsockname())
    try:
        with socket.create_connection(server.server_address, timeout=8) as client:
            frame = b"\x81\x04test"
            client.sendall(
                b"GET /ws HTTP/1.1\r\nHost: fixture\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nAuthorization: Bearer fixture\r\n\r\n"
                + frame
            )
            response = b""
            while not response.endswith(frame):
                response += client.recv(4096)
            assert response.startswith(b"HTTP/1.1 101")
            assert b"Authorization: Bearer fixture" in received[0]
            assert received[1] == frame
        thread.join(2)
    finally:
        listener.close()
        server.shutdown()
        server.server_close()


def test_bridge_idle_guard_outlives_a_silent_model_load(monkeypatch):
    """A cold Ollama load sends nothing for over a minute; the bridge must wait it out."""
    from homelab_capacity import gateway as module

    assert module.BRIDGE_IDLE_SECONDS >= 600

    class Backend(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            time.sleep(0.6)  # silence longer than the shrunken guard below
            self.send_response(200)
            self.send_header("Content-Length", "5")
            self.end_headers()
            self.wfile.write(b"token")

        def log_message(self, *_args):
            pass

    backend = ThreadingHTTPServer(("127.0.0.1", 0), Backend)
    threading.Thread(target=backend.serve_forever, daemon=True).start()
    server = gateway(backend.server_address)
    try:
        monkeypatch.setattr(module, "BRIDGE_IDLE_SECONDS", 0.2)
        client = http.client.HTTPConnection(*server.server_address, timeout=8)
        client.request("POST", "/api/generate", b"{}")
        with pytest.raises((http.client.RemoteDisconnected, ConnectionError)):
            client.getresponse()
        client.close()
        monkeypatch.setattr(module, "BRIDGE_IDLE_SECONDS", 5)
        client = http.client.HTTPConnection(*server.server_address, timeout=8)
        client.request("POST", "/api/generate", b"{}")
        result = client.getresponse()
        assert result.status == 200 and result.read() == b"token"
        client.close()
    finally:
        server.shutdown()
        server.server_close()
        backend.shutdown()
        backend.server_close()


def test_cold_page_uses_the_configured_wake_message_and_refreshes_browsers():
    server = gateway(("127.0.0.1", 1))  # nothing listens: always cold
    server.wake_message = "Waking the playground server, about 10 minutes."
    try:
        client = http.client.HTTPConnection(*server.server_address, timeout=8)
        client.request("GET", "/", headers={"Accept": "text/html"})
        result = client.getresponse()
        body = result.read().decode()
        assert result.status == 503
        assert result.getheader("Retry-After") == "10" and result.getheader("Refresh") == "10"
        assert body.startswith("Waking the playground server")
        client.close()
    finally:
        server.shutdown()
        server.server_close()


class FakeHold:
    """In-memory stand-in for the Lease-backed Hold: same status/set/release/expire surface."""

    max_seconds = 43200

    def __init__(self):
        self.held, self.until = False, None

    def status(self):
        return {"held": self.held, "until": self.until if self.held else None}

    def set(self, seconds=None):
        self.held, self.until = True, "2026-09-28T04:00:00+00:00"
        return self.status()

    def release(self):
        self.held, self.until = False, None
        return self.status()


def test_power_page_holds_and_releases_without_touching_the_application_or_activity():
    server = gateway(("127.0.0.1", 1))  # cold backend: any proxied request would 503
    server.hold = FakeHold()
    try:
        client = http.client.HTTPConnection(*server.server_address, timeout=8)
        client.request("GET", "/_power/", headers={"Accept": "text/html"})
        page = client.getresponse()
        body = page.read().decode()
        assert page.status == 200 and "Not held" in body and "12 h max" in body
        client.close()
        client = http.client.HTTPConnection(*server.server_address, timeout=8)
        client.request("POST", "/_power/hold", b"", headers={"Sec-Fetch-Site": "same-origin"})
        redirect = client.getresponse()
        redirect.read()
        assert redirect.status == 303 and redirect.getheader("Location") == "/_power/"
        assert server.hold.held
        client.close()
        client = http.client.HTTPConnection(*server.server_address, timeout=8)
        client.request("GET", "/_power/status")
        status = client.getresponse()
        assert status.status == 200 and status.read() == b'{"held": true, "until": "2026-09-28T04:00:00+00:00"}\n'
        client.close()
        client = http.client.HTTPConnection(*server.server_address, timeout=8)
        client.request("POST", "/_power/release", b"")
        client.getresponse().read()
        assert not server.hold.held
        client.close()
        assert server.activity.begins == 0
    finally:
        server.shutdown()
        server.server_close()


def test_cross_site_power_posts_are_refused_and_unconfigured_hold_is_404():
    server = gateway(("127.0.0.1", 1))
    server.hold = FakeHold()
    try:
        client = http.client.HTTPConnection(*server.server_address, timeout=8)
        client.request("POST", "/_power/hold", b"", headers={"Sec-Fetch-Site": "cross-site"})
        assert client.getresponse().status == 403 and not server.hold.held
        client.close()
        server.hold = None
        client = http.client.HTTPConnection(*server.server_address, timeout=8)
        client.request("GET", "/_power/")
        assert client.getresponse().status == 404
        client.close()
    finally:
        server.shutdown()
        server.server_close()


def test_hold_expires_only_after_its_cap(monkeypatch):
    from homelab_capacity.gateway import Hold

    hold = Hold.__new__(Hold)
    hold.max_seconds = 60
    calls = []
    state = {"labels": {"homelab.tfdraw.dev/power-hold": "true"},
             "annotations": {"homelab.tfdraw.dev/hold-until": "2026-09-27T12:00:00+00:00"}}

    def request(method, body=None):
        calls.append((method, body))
        if method == "PATCH":
            state["labels"].update(body["metadata"].get("labels", {}))
        return {"metadata": state}

    hold._request = request
    monkeypatch.setattr(time, "time", lambda: 1790510400 - 30)  # 2026-09-27T11:59:30Z
    assert hold.expire()["held"]
    monkeypatch.setattr(time, "time", lambda: 1790510400 + 1)
    assert not hold.expire()["held"]
    assert any(m == "PATCH" and b["metadata"]["labels"]["homelab.tfdraw.dev/power-hold"] == "false" for m, b in calls)


def test_hold_also_starts_the_ai_runtime_when_configured(monkeypatch):
    server = gateway(("127.0.0.1", 1))
    server.hold = FakeHold()
    server.hold_starts_ai = True
    calls = []
    monkeypatch.setattr(Handler, "start_ai", lambda self, force=False: calls.append(force))
    try:
        client = http.client.HTTPConnection(*server.server_address, timeout=8)
        client.request("POST", "/_power/hold", b"")
        assert client.getresponse().status == 303
        client.close()
        assert server.hold.held and calls == [True]
        client = http.client.HTTPConnection(*server.server_address, timeout=8)
        client.request("POST", "/_power/release", b"")
        client.getresponse().read()
        client.close()
        assert not server.hold.held and calls == [True]  # release never touches the lifecycle
    finally:
        server.shutdown()
        server.server_close()


def test_concurrent_spa_asset_burst_succeeds_without_drops():
    import concurrent.futures

    class AssetBackend(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            payload = ("asset:" + self.path).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args):
            pass

    class AssetServer(ThreadingHTTPServer):
        # The constructor uses this setting when it starts listening.
        request_queue_size = 128

    backend = AssetServer(("127.0.0.1", 0), AssetBackend)
    threading.Thread(target=backend.serve_forever, daemon=True).start()
    server = gateway(backend.server_address)
    try:
        def fetch(i):
            conn = http.client.HTTPConnection(*server.server_address, timeout=10)
            try:
                conn.request("GET", f"/_app/immutable/chunks/chunk-{i}.js")
                resp = conn.getresponse()
                return resp.status, resp.read()
            finally:
                conn.close()

        with concurrent.futures.ThreadPoolExecutor(max_workers=50) as ex:
            results = list(ex.map(fetch, range(100)))
        assert all(
            status == 200 and body == f"asset:/_app/immutable/chunks/chunk-{i}.js".encode()
            for i, (status, body) in enumerate(results)
        )
        assert server.activity.active == 0
        assert server.activity.begins == 100
    finally:
        server.shutdown()
        server.server_close()
        backend.shutdown()
        backend.server_close()


def test_client_keepalive_reuses_connection_and_releases_activity_when_idle():
    class KeepAliveBackend(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            body = self.path.encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    backend = ThreadingHTTPServer(("127.0.0.1", 0), KeepAliveBackend)
    threading.Thread(target=backend.serve_forever, daemon=True).start()
    server = gateway(backend.server_address)
    try:
        conn = http.client.HTTPConnection(*server.server_address, timeout=8)
        conn.request("GET", "/first")
        r1 = conn.getresponse()
        assert r1.status == 200 and r1.read() == b"/first"
        sock1 = conn.sock.fileno()
        # Idle keep-alive connection must NOT hold active > 0 between requests.
        time.sleep(0.05)
        assert server.activity.active == 0

        conn.request("GET", "/second")
        r2 = conn.getresponse()
        assert r2.status == 200 and r2.read() == b"/second"
        assert conn.sock.fileno() == sock1
        time.sleep(0.05)
        assert server.activity.active == 0
        assert server.activity.begins == 2
        conn.close()
    finally:
        server.shutdown()
        server.server_close()
        backend.shutdown()
        backend.server_close()


def test_upstream_pool_reuses_backend_sockets_and_evicts_stale_without_replay():
    accepted_sockets = []
    posts_received = []
    close_after_next = threading.Event()
    active_backend_sockets = []

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(16)
    stop_backend = threading.Event()

    def serve_conn(conn):
        active_backend_sockets.append(conn)
        conn.settimeout(5.0)
        buf = b""
        try:
            while not stop_backend.is_set():
                while b"\r\n\r\n" not in buf:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return
                    buf += chunk
                head, buf = buf.split(b"\r\n\r\n", 1)
                lines = head.decode("iso-8859-1").split("\r\n")
                method, target, _ = lines[0].split(" ", 2)
                cl = 0
                for line in lines[1:]:
                    if line.lower().startswith("content-length:"):
                        cl = int(line.split(":", 1)[1].strip())
                while len(buf) < cl:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return
                    buf += chunk
                body, buf = buf[:cl], buf[cl:]
                if method == "POST":
                    posts_received.append((target, body))
                # Decide before replying: the test may set the event as soon as it reads the reply.
                closing = close_after_next.is_set()
                resp_body = f"ok:{target}".encode()
                conn.sendall(
                    (
                        "HTTP/1.1 200 OK\r\n"
                        f"Content-Length: {len(resp_body)}\r\n"
                        "Connection: keep-alive\r\n\r\n"
                    ).encode()
                    + resp_body
                )
                if closing:
                    close_after_next.clear()
                    # Simulate server closing an idle keep-alive socket after responding.
                    time.sleep(0.05)
                    return
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def accept_loop():
        listener.settimeout(0.2)
        while not stop_backend.is_set():
            try:
                conn, _ = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            accepted_sockets.append(conn)
            threading.Thread(target=serve_conn, args=(conn,), daemon=True).start()

    threading.Thread(target=accept_loop, daemon=True).start()
    server = gateway(listener.getsockname())
    try:
        # 5 sequential requests over distinct client connections should reuse 1 pooled upstream socket.
        for i in range(5):
            conn = http.client.HTTPConnection(*server.server_address, timeout=8)
            conn.request("GET", f"/pool/{i}")
            resp = conn.getresponse()
            assert resp.status == 200 and resp.read() == f"ok:/pool/{i}".encode()
            conn.close()
        assert len(accepted_sockets) == 1

        # Trigger backend to close the idle pooled socket after this request.
        close_after_next.set()
        conn = http.client.HTTPConnection(*server.server_address, timeout=8)
        conn.request("GET", "/trigger-close")
        assert conn.getresponse().read() == b"ok:/trigger-close"
        conn.close()
        time.sleep(0.15)  # Let backend FIN reach the gateway's idle pool.

        # Next POST must evict the stale socket via MSG_PEEK before writing and deliver once.
        conn = http.client.HTTPConnection(*server.server_address, timeout=8)
        conn.request("POST", "/submit", b"once-only")
        resp = conn.getresponse()
        assert resp.status == 200 and resp.read() == b"ok:/submit"
        conn.close()
        assert len(accepted_sockets) == 2
        assert posts_received == [("/submit", b"once-only")]
    finally:
        stop_backend.set()
        for s in active_backend_sockets:
            try:
                s.close()
            except OSError:
                pass
        listener.close()
        server.shutdown()
        server.server_close()


def test_chunked_request_and_incremental_sse_streaming():
    received_bodies = []
    release_second_chunk = threading.Event()

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)

    def backend():
        conn, _ = listener.accept()
        with conn:
            buf = b""
            while b"\r\n\r\n" not in buf:
                buf += conn.recv(4096)
            _, buf = buf.split(b"\r\n\r\n", 1)
            # Read chunked request body
            decoded = b""
            while True:
                while b"\r\n" not in buf:
                    buf += conn.recv(4096)
                size_line, buf = buf.split(b"\r\n", 1)
                size = int(size_line.split(b";", 1)[0].strip(), 16)
                if size == 0:
                    while b"\r\n" not in buf:
                        buf += conn.recv(4096)
                    break
                while len(buf) < size + 2:
                    buf += conn.recv(4096)
                decoded += buf[:size]
                buf = buf[size + 2 :]
            received_bodies.append(decoded)

            # Stream SSE chunks incrementally
            conn.sendall(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/event-stream\r\n"
                b"Transfer-Encoding: chunked\r\n"
                b"Connection: keep-alive\r\n\r\n"
            )
            c1 = b"data: first\n\n"
            conn.sendall(f"{len(c1):x}\r\n".encode() + c1 + b"\r\n")
            assert release_second_chunk.wait(timeout=5.0)
            c2 = b"data: second\n\n"
            conn.sendall(f"{len(c2):x}\r\n".encode() + c2 + b"\r\n0\r\n\r\n")

    t = threading.Thread(target=backend, daemon=True)
    t.start()
    server = gateway(listener.getsockname())
    try:
        with socket.create_connection(server.server_address, timeout=8) as sock:
            sock.sendall(
                b"POST /stream HTTP/1.1\r\n"
                b"Host: fixture\r\n"
                b"Transfer-Encoding: chunked\r\n"
                b"Connection: close\r\n\r\n"
                b"5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n"
            )
            received = b""
            while b"data: first\n\n" not in received:
                received += sock.recv(4096)
            # First chunk arrived BEFORE second chunk was even sent!
            release_second_chunk.set()
            while b"0\r\n\r\n" not in received:
                part = sock.recv(4096)
                if not part:
                    break
                received += part
            assert b"data: second\n\n" in received
        t.join(timeout=5.0)
        assert received_bodies == [b"hello world"]
    finally:
        listener.close()
        server.shutdown()
        server.server_close()


def test_activity_coalesces_concurrent_burst_into_minimal_lease_patches():
    from homelab_capacity.gateway import Activity as RealActivity

    act = RealActivity.__new__(RealActivity)
    act.lock = threading.Lock()
    act._cond = threading.Condition(act.lock)
    act.active = 0
    act.last_activity = 0.0
    act.last_request = 0.0
    act.healthy = False
    act.published_active = 0
    act.published_last_activity = 0.0
    act._publishing = False
    act._publish_gen = 0
    act._publish_error = None
    act._flush_deadline = None
    act._stopped = False
    act._conn = None
    act.idle_flush_seconds = 0.15
    act.heartbeat_seconds = 60.0

    patches = []
    patch_gate = threading.Event()
    first_patch_entered = threading.Event()

    def fake_patch(active, last_activity, last_request):
        patches.append((active, last_activity, last_request))
        if len(patches) == 1:
            first_patch_entered.set()
            patch_gate.wait(timeout=5.0)

    act._patch_lease = fake_patch

    hb = threading.Thread(target=act.heartbeat, daemon=True)
    # Start a concurrent burst of 50 callers from idle (0 -> 50 -> 0)
    errors = []
    barrier = threading.Barrier(50)

    def worker():
        try:
            barrier.wait(timeout=5.0)
            act.begin()
            time.sleep(0.02)
            act.finish()
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(50)]
    for t in threads:
        t.start()
    assert first_patch_entered.wait(timeout=5.0)
    time.sleep(0.05)  # Give all 49 sibling callers time to queue behind the 1 in-flight PATCH
    patch_gate.set()
    for t in threads:
        t.join(timeout=5.0)

    assert not errors
    # All 50 concurrent arrivals coalesced into ONE single active>0 Lease PATCH!
    assert len(patches) == 1
    assert patches[0][0] >= 1
    assert act.active == 0

    # Now start heartbeat loop; after idle_flush_seconds it must emit 1 active=0 flush.
    hb.start()
    try:
        deadline = time.monotonic() + 3.0
        while len(patches) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        idle = next((patch for patch in patches[1:] if patch[0] == 0), None)
        assert idle is not None
        assert 0 < patches[0][2] <= idle[2] < idle[1]
        assert idle[2] == act.last_request
        assert act.published_active == 0
    finally:
        act.stop()
        hb.join(timeout=2.0)


def test_activity_fail_closed_when_initial_publish_fails():
    from homelab_capacity.gateway import Activity as RealActivity

    act = RealActivity.__new__(RealActivity)
    act.lock = threading.Lock()
    act._cond = threading.Condition(act.lock)
    act.active = 0
    act.last_activity = 0.0
    act.last_request = 0.0
    act.healthy = False
    act.published_active = 0
    act.published_last_activity = 0.0
    act._publishing = False
    act._publish_gen = 0
    act._publish_error = None
    act._flush_deadline = None
    act._stopped = False
    act._conn = None
    act.idle_flush_seconds = 1.0
    act.heartbeat_seconds = 5.0

    def failing_patch(_active, _last, _last_request):
        time.sleep(0.05)
        raise OSError("apiserver unreachable")

    act._patch_lease = failing_patch

    barrier = threading.Barrier(10)
    failures = []

    def caller():
        barrier.wait(timeout=5.0)
        try:
            act.begin()
        except OSError as exc:
            failures.append(exc)

    threads = [threading.Thread(target=caller) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert len(failures) == 10
    assert act.active == 0
    assert not act.healthy


def test_overload_returns_503_retry_after_and_healthz_bypasses_cap():
    hold_open = threading.Event()
    backend_entered = threading.Barrier(2)

    class SlowBackend(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            backend_entered.wait(timeout=5.0)
            hold_open.wait(timeout=5.0)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *_args):
            pass

    backend = ThreadingHTTPServer(("127.0.0.1", 0), SlowBackend)
    threading.Thread(target=backend.serve_forever, daemon=True).start()
    server = Server(
        ("127.0.0.1", 0),
        Handler,
        max_connections=2,
        slot_wait_seconds=0.1,
    )
    server.activity = Activity()
    server.backend = backend.server_address
    server.wake_paths = set()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        slow_results = []

        def slow_req():
            c = http.client.HTTPConnection(*server.server_address, timeout=8)
            try:
                c.request("GET", "/slow")
                r = c.getresponse()
                slow_results.append((r.status, r.read()))
            finally:
                c.close()

        t1 = threading.Thread(target=slow_req)
        t2 = threading.Thread(target=slow_req)
        t1.start()
        t2.start()
        time.sleep(0.15)  # Both slots now occupied

        # Health probe must bypass the proxy concurrency cap immediately.
        hc = http.client.HTTPConnection(*server.server_address, timeout=2)
        hc.request("GET", "/_power/healthz")
        hr = hc.getresponse()
        assert hr.status == 200 and hr.read() == b"gateway\n"
        hc.close()

        # Third proxied request must receive graceful 503 with Retry-After: 1 (not TCP drop).
        oc = http.client.HTTPConnection(*server.server_address, timeout=5)
        oc.request("GET", "/overflow")
        orr = oc.getresponse()
        assert orr.status == 503
        assert orr.getheader("Retry-After") == "1"
        orr.read()
        oc.close()

        hold_open.set()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        assert slow_results == [(200, b"ok"), (200, b"ok")]
    finally:
        hold_open.set()
        server.shutdown()
        server.server_close()
        backend.shutdown()
        backend.server_close()


def test_request_smuggling_and_framing_guards():
    server = gateway(("127.0.0.1", 1))
    try:
        cases = [
            (b"GET //evil HTTP/1.1\r\nHost: fixture\r\n\r\n", b"HTTP/1.1 400"),
            (
                b"POST /a HTTP/1.1\r\nHost: fixture\r\nContent-Length: 1\r\nContent-Length: 2\r\n\r\n",
                b"HTTP/1.1 400",
            ),
            (
                b"POST /a HTTP/1.1\r\nHost: fixture\r\nContent-Length: 1\r\nTransfer-Encoding: chunked\r\n\r\n",
                b"HTTP/1.1 400",
            ),
            (
                b"POST /a HTTP/1.1\r\nHost: fixture\r\nTransfer-Encoding: gzip\r\n\r\n",
                b"HTTP/1.1 400",
            ),
            (
                b"POST /a HTTP/1.1\r\nHost: fixture\r\nContent-Length: 2000000000\r\n\r\n",
                b"HTTP/1.1 413",
            ),
        ]
        for raw_req, expected_prefix in cases:
            with socket.create_connection(server.server_address, timeout=5) as s:
                s.sendall(raw_req)
                resp = s.recv(4096)
                assert resp.startswith(expected_prefix), f"Expected {expected_prefix!r}, got {resp!r}"
        assert server.activity.begins == 0
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    "method,path,headers,wakes",
    [
        ("GET", "/c/example", {"Accept": "text/html"}, True),
        ("GET", "/?reload=1", {"Sec-Fetch-Mode": "navigate"}, True),
        ("GET", "/_app/version.json", {}, False),
        ("GET", "/api/v1/notifications/inbox/count", {}, False),
        ("POST", "/api/v1/auths/sessions/refresh/browser?x=1", {}, False),
        ("POST", "/api/v1/auths/update/timezone?x=1", {}, False),
        ("POST", "/api/v1/auths/update/timezone/", {}, False),
        ("POST", "/api/v1/auths/update/password", {}, True),
        ("POST", "/ws/socket.io/?transport=polling", {}, False),
        (
            "GET",
            "/ws/socket.io/?transport=websocket",
            {"Upgrade": "websocket", "Connection": "Upgrade"},
            False,
        ),
        ("POST", "/api/chat/completions", {}, True),
        ("POST", "/api/v1/chat/completions", {}, True),
        ("POST", "/api/v1/files/", {}, True),
        ("POST", "/api/v1/chats/example/runs/resume", {}, True),
    ],
)
def test_cold_chat_requests(method, path, headers, wakes):
    with socket.socket() as unavailable:
        unavailable.bind(("127.0.0.1", 0))
        server = gateway(unavailable.getsockname())
        server.chat_policy = True
        server.activity.chat_drain = ""
        client = http.client.HTTPConnection(*server.server_address, timeout=4)
        try:
            client.request(method, path, headers=headers)
            response = client.getresponse()
            assert response.status == 503 and response.getheader("Retry-After") == "10"
            response.read()
            assert server.activity.begins == int(wakes)
        finally:
            client.close()
            server.shutdown()
            server.server_close()


def test_warm_chat_navigation_does_not_extend_idle_and_drain_rejects_writes():
    received = []

    class Backend(BaseHTTPRequestHandler):
        def do_GET(self):
            received.append(self.path)
            self.send_response(204)
            self.end_headers()

        do_POST = do_GET

        def log_message(self, *_args):
            pass

    backend = ThreadingHTTPServer(("127.0.0.1", 0), Backend)
    threading.Thread(target=backend.serve_forever, daemon=True).start()
    server = gateway(backend.server_address)
    server.chat_policy = True
    server.activity.chat_drain = ""
    try:

        def request(method, path):
            client = http.client.HTTPConnection(*server.server_address, timeout=4)
            try:
                client.request(method, path, headers={"Accept": "text/html"})
                response = client.getresponse()
                response.read()
                return response.status
            finally:
                client.close()

        assert request("GET", "/") == 204
        assert request("POST", "/api/v1/auths/update/timezone") == 204
        assert request("GET", "/_power/chat-activity") == 404
        assert server.activity.begins == 0
        assert request("POST", "/api/chat/completions") == 204
        server.activity.chat_drain = "closing"
        assert request("POST", "/api/chat/completions") == 503
        assert server.activity.begins == 2
        server.activity.chat_drain = "startup:test"
        assert request("POST", "/api/chat/completions") == 503
        assert request("GET", "/") == 503
        assert request("GET", "/_power/healthz") == 200
        assert server.activity.begins == 2
        assert received == ["/", "/api/v1/auths/update/timezone", "/api/chat/completions"]
    finally:
        server.shutdown()
        server.server_close()
        backend.shutdown()
        backend.server_close()


@pytest.mark.parametrize("portable", [False, True])
def test_studio_access_precedes_wake_and_passive_polls_do_not_wake(portable):
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    server = gateway(probe.getsockname())
    server.chat_policy = True
    server.studio_login = "owner@example.com"
    server.portable_studio = portable
    server.activity.chat_drain = ""
    try:
        def request(method, path, **headers):
            client = http.client.HTTPConnection(*server.server_address, timeout=4)
            try:
                client.request(method, path, headers=headers)
                response = client.getresponse()
                response.read()
                return response.status, response.getheader("Refresh")
            finally:
                client.close()

        owner = {"Tailscale-User-Login": server.studio_login}
        assert request("POST", "/api/chat/stream")[0] == 403
        assert request("GET", "/", **{"Tailscale-User-Login": "other"})[0] == 403
        assert request("GET", "/_power/chat-activity", **owner)[0] == 404
        assert request("GET", "/api/images/library/stars", **owner)[0] == 503
        assert request("GET", "/ready", **owner)[0] == 503
        if portable:
            assert request("GET", "/api/images/library/stars", **owner, **{"X-Studio-Action": "1"})[0] == 503
            assert request("POST", "/api/chat/stream", **owner, **{"Tailscale-User-Tags": "tag:non-owner"})[0] == 403
        assert server.activity.begins == 0
        assert request("GET", "/", Accept="text/html", **owner) == (503, "10")
        assert request("GET", "/api/images/library", **owner, **{"X-Studio-Action":"1"}) == (503, None)
        assert request("POST", "/api/images/generate", **owner) == (503, None)
        assert server.activity.begins == 3
    finally:
        server.shutdown()
        server.server_close()
        probe.close()
