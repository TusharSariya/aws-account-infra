"""Bounded async HTTP/1.1 & WebSocket wake gateway with Kubernetes Lease activity.

No request bodies, headers or URLs are logged. An unavailable backend returns a
retry response before any request bytes are sent upstream. Never replay a request.
"""

import asyncio
import html
import http.client
import json
import math
import os
import re
import select
import signal
import socket
import ssl
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from collections import deque
from datetime import UTC, datetime
from pathlib import Path

# Longest silence a proxied/bridged connection may sit through before it is cut.
# Silent model loads or long prompt evaluations can pause for minutes before the
# first response byte, so this is a dead-peer guard rather than a request budget;
# TCP keepalive catches a vanished peer sooner.
BRIDGE_IDLE_SECONDS = 1800
STARTUP_PREFIX = "startup:"
PARKED_PREFIX = "parked:"
STARTUP_ACK = "homelab.tfdraw.dev/chat-startup-ack"
STUDIO_REQUEST = "homelab.tfdraw.dev/studio-request"
DEFAULT_WAKE_MESSAGE = "Starting the application server. Retry in 10 seconds. Your request has not been replayed."

DEFAULT_MAX_CONNECTIONS = 256
DEFAULT_LISTEN_BACKLOG = 128
DEFAULT_SLOT_WAIT_SECONDS = 2.0
DEFAULT_IDLE_FLUSH_SECONDS = 1.0
DEFAULT_HEARTBEAT_SECONDS = 5.0
DEFAULT_CLIENT_KEEPALIVE_SECONDS = 30.0
DEFAULT_UPSTREAM_POOL_MAX_IDLE = 32
DEFAULT_UPSTREAM_POOL_IDLE_SECONDS = 4.0

HEADER_READ_TIMEOUT_SECONDS = 10.0
MAX_HEADER_BYTES = 65536
MAX_BODY_BYTES = 1024**3
STREAM_CHUNK_BYTES = 16384
STREAM_BUFFER_LIMIT = 65536

BASE_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "upgrade",
    }
)


HOLD_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Playground power</title>
<style>body{font:18px system-ui,sans-serif;margin:2rem auto;max-width:28rem;padding:0 1rem;color:#eee;background:#111}
button{font:inherit;padding:.8rem 1.4rem;border-radius:.6rem;border:0;margin:.5rem .5rem .5rem 0}
.hold{background:#2d6;color:#031} .release{background:#666;color:#fff} p{line-height:1.5}</style></head>
<body><h1>Playground power</h1>
<p>{status}</p>
<form method="post" action="/_power/hold"><button class="hold">Hold awake ({hours} h max)</button></form>
<form method="post" action="/_power/release"><button class="release">Release</button></form>
<p><a href="/" style="color:#9cf">Back to the playground</a></p>
</body></html>
"""


def _warn(message):
    """Emit a sanitized operational warning without any request metadata."""
    try:
        sys.stderr.write(f"gateway: {message}\n")
        sys.stderr.flush()
    except OSError:
        pass


def chat_work(method, target):
    """Match writes, including uploads and generation, without tracking presence."""
    path = urllib.parse.unquote(target.split("?", 1)[0]).rstrip("/")
    # WebUI syncs the browser timezone when opening an existing conversation.
    return method in {"POST", "PUT", "PATCH", "DELETE"} and not (
        (path + "/").startswith(("/ws/", "/api/v1/auths/sessions/refresh/"))
        or (method == "POST" and path == "/api/v1/auths/update/timezone")
    )


def chat_sample(backend, drain=None, *, portable_studio=False):
    """No credentials, chat contents, browser traffic or activity side effects."""
    connection = http.client.HTTPConnection(*backend, timeout=2)
    try:
        if drain is None:
            connection.request("GET", "/_power/chat-activity")
        else:
            connection.request("GET", "/activity", headers={"X-Drain": drain})
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError("Missing activity endpoint")
        data = json.loads(response.read(1024))
        for field in ("runs", "pending"):
            if type(data[field]) is not int or data[field] < 0:
                raise ValueError("Invalid activity count")
        completed = data["completed"]
        if (
            type(completed) not in (float, int)
            or not math.isfinite(completed)
            or not 0 <= completed <= time.time() + 10
        ):
            raise ValueError("Invalid activity timestamp")
        if drain is not None:
            if type(data["background"]) is not int or data["background"] < 0:
                raise ValueError("Invalid Studio activity")
            # Studio starts a catalog backup before checkpointing and echoing
            # the token. Report that work so the coordinator keeps waiting.
            pending_backup = drain and data["drained"] == "" and data["background"] > 0
            if data["drained"] != drain and not pending_backup:
                raise ValueError("Invalid Studio drain acknowledgement")
            sample = {
                key: data[key] for key in ("runs", "pending", "completed", "background")
            }
            if portable_studio:
                sample["generation"] = data["generation"]
                for key in ("foregroundGeneration", "foregroundSync"):
                    role = data.get(key)
                    if role is not None:
                        if (
                            type(role["pending"]) is not int
                            or role["pending"] < 0
                            or not isinstance(role["drained"], str)
                        ):
                            raise ValueError("Invalid Studio role activity")
                        sample[key] = {
                            "pending": role["pending"],
                            "drained": role["drained"],
                        }
            return sample
        return {key: data[key] for key in ("runs", "pending", "completed")}
    finally:
        connection.close()


class Activity:
    """Coalesced Kubernetes Lease publisher with fail-closed 0->1 wake gating."""

    studio = False
    portable_studio = False
    chat_backend = None
    chat_drain = ""
    chat_status = ""

    def sample_chat(self):
        # Acknowledge a drain only after admission has closed, all forwarded
        # writes finished and a subsequent sample confirms background work ended.
        with self._cond:
            drain = self.chat_drain if self.active == 0 else ""
        try:
            sample = (
                chat_sample(self.chat_backend, drain, portable_studio=True)
                if self.portable_studio
                else chat_sample(self.chat_backend, drain)
                if self.studio
                else chat_sample(self.chat_backend)
            )
            sample["at"] = time.time()
            sample["drained"] = (
                drain
                if not (sample["runs"] or sample["pending"] or sample.get("background"))
                else ""
            )
            with self._cond:
                self.last_activity = max(self.last_activity, sample["completed"])
                self.chat_status = json.dumps(sample)
        except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
            # Offline is normal when asleep. The coordinator checks replica intent.
            self.chat_status = ""

    def __init__(
        self,
        *,
        idle_flush_seconds=DEFAULT_IDLE_FLUSH_SECONDS,
        heartbeat_seconds=DEFAULT_HEARTBEAT_SECONDS,
    ):
        self.lock = threading.Lock()
        self._cond = threading.Condition(self.lock)
        self.active = 0
        self.last_activity = 0.0
        self.last_request = 0.0
        self.healthy = False
        self.published_active = 0
        self.published_last_activity = 0.0
        self._publishing = False
        self._publish_gen = 0
        self._publish_error = None
        self._flush_deadline = None
        self._stopped = False
        self._conn = None
        self.idle_flush_seconds = float(idle_flush_seconds)
        self.heartbeat_seconds = float(heartbeat_seconds)
        self.namespace = os.environ["POD_NAMESPACE"]
        self.name = os.environ["GATEWAY_NAME"]
        self.uid = os.environ["POD_UID"]
        self.context = ssl.create_default_context(
            cafile="/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
        )
        self.path = (
            "/apis/coordination.k8s.io/v1/namespaces/"
            + self.namespace
            + "/leases/"
            + self.name
        )

    def _close_conn(self):
        conn = self._conn
        self._conn = None
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass

    def _patch_lease(self, active, last_activity, last_request):
        payload = json.dumps(
            {
                "metadata": {
                    "annotations": {
                        **(
                            {
                                "homelab.tfdraw.dev/chat-status": self.chat_status,
                                STARTUP_ACK: self.chat_drain
                                if self.chat_drain.startswith((STARTUP_PREFIX, PARKED_PREFIX)) and active == 0
                                else "",
                            }
                            if self.chat_backend
                            else {}
                        ),
                        **(
                            {STUDIO_REQUEST: str(last_request)}
                            if self.portable_studio
                            else {}
                        ),
                        "homelab.tfdraw.dev/active": str(active),
                        "homelab.tfdraw.dev/last-activity": str(last_activity),
                    }
                },
                "spec": {
                    "holderIdentity": self.uid,
                    "leaseDurationSeconds": 30,
                    "renewTime": datetime.now(UTC).isoformat(),
                },
            }
        ).encode()
        token = (
            Path("/var/run/secrets/kubernetes.io/serviceaccount/token")
            .read_text()
            .strip()
        )
        headers = {
            "Authorization": "Bearer " + token,
            "Content-Type": "application/merge-patch+json",
            "Content-Length": str(len(payload)),
            "Connection": "keep-alive",
        }
        last_exc = None
        for attempt in range(2):
            conn = self._conn
            reused = conn is not None
            if conn is None:
                conn = http.client.HTTPSConnection(
                    "kubernetes.default.svc",
                    443,
                    context=self.context,
                    timeout=3,
                )
                self._conn = conn
            try:
                conn.request("PATCH", self.path, body=payload, headers=headers)
                response = conn.getresponse()
                result = response.read(65536)
                if response.status >= 400:
                    raise RuntimeError(f"Lease patch failed with HTTP {response.status}")
                if self.chat_backend:
                    self.chat_drain = json.loads(result)["metadata"]["annotations"].get(
                        "homelab.tfdraw.dev/chat-drain", ""
                    )
                if response.will_close:
                    self._close_conn()
                return
            except (http.client.HTTPException, OSError) as exc:
                last_exc = exc
                self._close_conn()
                if not reused or attempt == 1:
                    raise
        raise last_exc

    def _run_publish_once(self):
        """Execute one Lease PATCH outside self.lock; caller holds _publishing=True."""
        with self._cond:
            snapshot_active = self.active
            snapshot_last = self.last_activity
            snapshot_request = self.last_request
        try:
            self._patch_lease(snapshot_active, snapshot_last, snapshot_request)
        except Exception as exc:
            with self._cond:
                self.healthy = False
                self._publish_error = exc
                self._publishing = False
                self._publish_gen += 1
                self._cond.notify_all()
            raise
        with self._cond:
            self.healthy = True
            self.published_active = snapshot_active
            self.published_last_activity = max(
                self.published_last_activity, snapshot_last
            )
            if self.active == 0 and snapshot_active == 0:
                if self.last_activity <= snapshot_last:
                    self._flush_deadline = None
            elif self.active == 0 and snapshot_active > 0 and self._flush_deadline is None:
                self._flush_deadline = time.monotonic() + self.idle_flush_seconds
            self._publishing = False
            self._publish_gen += 1
            self._cond.notify_all()

    def publish(self):
        """Publish current Lease state, coalescing onto any in-flight PATCH."""
        with self._cond:
            if self._publishing:
                gen = self._publish_gen
                while self._publishing and self._publish_gen == gen:
                    self._cond.wait()
                if self._publish_error is not None:
                    raise self._publish_error
                return
            self._publishing = True
            self._publish_error = None
        self._run_publish_once()

    def try_fast_begin(self):
        """Atomically record activity with zero I/O if Lease already shows active > 0."""
        with self._cond:
            if self.healthy and self.published_active > 0:
                self.active += 1
                self.last_activity = self.last_request = time.time()
                self._flush_deadline = None
                return True
            return False

    def begin(self):
        with self._cond:
            self.active += 1
            self.last_activity = self.last_request = time.time()
            self._flush_deadline = None
            if self.healthy and self.published_active > 0:
                return
        try:
            while True:
                with self._cond:
                    if self.healthy and self.published_active > 0:
                        return
                    if self._publishing:
                        gen = self._publish_gen
                        while self._publishing and self._publish_gen == gen:
                            self._cond.wait()
                        if self._publish_error is not None:
                            raise self._publish_error
                        # If the in-flight publish was a heartbeat with snapshot_active == 0,
                        # loop to publish our active > 0 transition before returning.
                        continue
                    self._publishing = True
                    self._publish_error = None
                self._run_publish_once()
                return
        except Exception:
            with self._cond:
                self.active -= 1
                if self.active == 0 and self.published_active > 0:
                    self._flush_deadline = time.monotonic() + self.idle_flush_seconds
                    self._cond.notify_all()
            raise

    def finish(self):
        with self._cond:
            self.active -= 1
            self.last_activity = max(self.last_request, time.time())
            if self.active == 0:
                self._flush_deadline = time.monotonic() + self.idle_flush_seconds
                self._cond.notify_all()

    def note_cold(self):
        """Promptly advance published last-activity when a cold backend is hit."""
        with self._cond:
            if self.last_activity > self.published_last_activity:
                self._flush_deadline = time.monotonic()
                self._cond.notify_all()

    def stop(self):
        with self._cond:
            self._stopped = True
            self._cond.notify_all()

    def heartbeat(self, hold=None):
        next_beat = 0.0
        while True:
            now = time.monotonic()
            should_beat = now >= next_beat
            should_flush = False
            with self._cond:
                if self._stopped:
                    break
                if (
                    self._flush_deadline is not None
                    and now >= self._flush_deadline
                ):
                    should_flush = True
            if should_beat and self.chat_backend:
                self.sample_chat()
            if should_beat or should_flush:
                try:
                    self.publish()
                except Exception as exc:
                    _warn(f"lease publish failed ({type(exc).__name__})")
                if should_beat:
                    next_beat = time.monotonic() + self.heartbeat_seconds
                    if hold is not None:
                        try:
                            hold.expire()
                        except Exception:
                            pass  # The label stays on; the next beat retries.
                continue
            with self._cond:
                if self._stopped:
                    break
                wait_until = next_beat
                if self._flush_deadline is not None:
                    wait_until = min(wait_until, self._flush_deadline)
                timeout = max(0.01, wait_until - time.monotonic())
                self._cond.wait(timeout=timeout)
        self._close_conn()


class Hold:
    """Owner hold on the durable power-hold Lease the chart renders; expires here, not in the coordinator."""

    def __init__(self, namespace, name, max_seconds):
        self.name = name
        self.max_seconds = max_seconds
        self.context = ssl.create_default_context(
            cafile="/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
        )
        self.url = (
            "https://kubernetes.default.svc/apis/coordination.k8s.io/v1/namespaces/"
            + namespace
            + "/leases/"
            + name
        )

    def _request(self, method, body=None):
        token = (
            Path("/var/run/secrets/kubernetes.io/serviceaccount/token")
            .read_text()
            .strip()
        )
        headers = {"Authorization": "Bearer " + token}
        if body is not None:
            headers["Content-Type"] = "application/merge-patch+json"
        request = urllib.request.Request(
            self.url,
            data=None if body is None else json.dumps(body).encode(),
            method=method,
            headers=headers,
        )
        with urllib.request.urlopen(request, context=self.context, timeout=3) as r:
            return json.load(r)

    def status(self):
        """{'held': bool, 'until': iso or None}; the label is the truth the coordinator reads."""
        meta = self._request("GET")["metadata"]
        held = meta.get("labels", {}).get("homelab.tfdraw.dev/power-hold") == "true"
        until = meta.get("annotations", {}).get("homelab.tfdraw.dev/hold-until")
        return {"held": held, "until": until if held else None}

    def set(self, seconds=None):
        seconds = (
            self.max_seconds
            if seconds is None
            else min(int(seconds), self.max_seconds)
        )
        until = datetime.fromtimestamp(time.time() + seconds, UTC)
        self._request(
            "PATCH",
            {
                "metadata": {
                    "labels": {"homelab.tfdraw.dev/power-hold": "true"},
                    "annotations": {
                        "homelab.tfdraw.dev/hold-until": until.isoformat(
                            timespec="seconds"
                        ),
                        "homelab.tfdraw.dev/hold-set-by": "playground-owner",
                    },
                }
            },
        )
        return self.status()

    def release(self):
        self._request(
            "PATCH",
            {
                "metadata": {
                    "labels": {"homelab.tfdraw.dev/power-hold": "false"},
                    "annotations": {"homelab.tfdraw.dev/hold-until": None},
                }
            },
        )
        return self.status()

    def expire(self):
        """Turn the label off once the cap has passed. Called from the heartbeat; errors are the caller's."""
        current = self.status()
        if not current["held"]:
            return current
        until = current["until"]
        if until is None or datetime.fromisoformat(until).timestamp() <= time.time():
            return self.release()
        return current


def _enable_keepalive(writer):
    sock = writer.get_extra_info("socket")
    if sock is not None:
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        except OSError:
            pass


def _close_writer_nowait(writer):
    if writer is None:
        return
    try:
        if not writer.is_closing():
            writer.close()
    except OSError:
        pass


async def _close_writer(writer):
    if writer is None:
        return
    try:
        if not writer.is_closing():
            writer.close()
        await writer.wait_closed()
    except OSError:
        pass


class UpstreamPool:
    """LIFO idle upstream connection pool with pre-checkout MSG_PEEK liveness checks."""

    def __init__(
        self,
        *,
        max_idle=DEFAULT_UPSTREAM_POOL_MAX_IDLE,
        idle_ttl=DEFAULT_UPSTREAM_POOL_IDLE_SECONDS,
    ):
        self.max_idle = max(0, int(max_idle))
        self.idle_ttl = float(idle_ttl)
        self._idle = deque()  # entries: (backend, reader, writer, last_used)
        self._closed = False

    def _is_socket_clean_and_alive(self, reader, writer):
        if writer.is_closing() or reader.at_eof():
            return False
        if getattr(reader, "_buffer", None):
            return False
        sock = writer.get_extra_info("socket")
        if sock is None:
            return False
        try:
            fd = sock.fileno()
            if fd < 0:
                return False
            if sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) != 0:
                return False
            poller = select.poll()
            poller.register(fd, select.POLLIN | select.POLLERR | select.POLLHUP)
            # Any ready event on an idle keep-alive socket means FIN, RST, error, or stray bytes.
            return not poller.poll(0)
        except OSError:
            return False

    def _evict_expired(self, now):
        while self._idle and now - self._idle[0][3] > self.idle_ttl:
            _, _, writer, _ = self._idle.popleft()
            _close_writer_nowait(writer)

    async def acquire(self, backend, *, connect_timeout=3.0, use_pool=True):
        now = time.monotonic()
        self._evict_expired(now)
        if use_pool and not self._closed:
            while self._idle:
                entry_backend, reader, writer, last_used = self._idle.pop()
                if (
                    entry_backend == backend
                    and now - last_used <= self.idle_ttl
                    and self._is_socket_clean_and_alive(reader, writer)
                ):
                    return reader, writer
                _close_writer_nowait(writer)
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(
                    backend[0], backend[1], limit=STREAM_BUFFER_LIMIT
                ),
                timeout=connect_timeout,
            )
        except (TimeoutError, OSError) as exc:
            self.clear()
            if isinstance(exc, asyncio.TimeoutError):
                raise OSError("Upstream connect timed out") from exc
            raise
        _enable_keepalive(writer)
        return reader, writer

    def release(self, backend, reader, writer):
        if (
            self._closed
            or self.max_idle <= 0
            or not self._is_socket_clean_and_alive(reader, writer)
        ):
            _close_writer_nowait(writer)
            return
        now = time.monotonic()
        self._evict_expired(now)
        while len(self._idle) >= self.max_idle:
            _, _, evicted, _ = self._idle.popleft()
            _close_writer_nowait(evicted)
        self._idle.append((backend, reader, writer, now))

    def clear(self):
        while self._idle:
            _, _, writer, _ = self._idle.pop()
            _close_writer_nowait(writer)

    def close(self):
        self._closed = True
        self.clear()


class _ProtocolError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def _parse_connection_tokens(headers):
    tokens = set()
    for k, v in headers:
        if k.lower() == "connection":
            for part in v.split(","):
                tok = part.strip().lower()
                if tok:
                    tokens.add(tok)
    return tokens


def _filter_headers(headers, *, keep_upgrade=False, extra_strip=frozenset()):
    conn_tokens = _parse_connection_tokens(headers)
    strip = set(BASE_HOP_BY_HOP) | conn_tokens | set(extra_strip)
    if keep_upgrade:
        strip.discard("upgrade")
    return [(k, v) for k, v in headers if k.lower() not in strip]


async def _read_head(reader, *, timeout, max_bytes=MAX_HEADER_BYTES):
    """Read raw HTTP head ending in CRLFCRLF without consuming body/upgrade bytes."""
    try:
        raw = await asyncio.wait_for(
            reader.readuntil(b"\r\n\r\n"), timeout=timeout
        )
    except asyncio.IncompleteReadError as exc:
        if not exc.partial:
            return None
        raise _ProtocolError(400, "Incomplete HTTP header.\n") from exc
    except asyncio.LimitOverrunError as exc:
        raise _ProtocolError(431, "HTTP headers exceed limit.\n") from exc
    if len(raw) > max_bytes:
        raise _ProtocolError(431, "HTTP headers exceed limit.\n")
    return raw


def _parse_request_head(raw):
    try:
        text = raw[:-4].decode("iso-8859-1")
    except UnicodeDecodeError as exc:
        raise _ProtocolError(400, "Invalid header encoding.\n") from exc
    lines = text.split("\r\n")
    if not lines or not lines[0]:
        raise _ProtocolError(400, "Missing request line.\n")
    parts = lines[0].split(" ")
    if len(parts) != 3:
        raise _ProtocolError(400, "Malformed request line.\n")
    method, target, version = parts
    if not method or any(c <= " " for c in method):
        raise _ProtocolError(400, "Invalid HTTP method.\n")
    if version not in ("HTTP/1.1", "HTTP/1.0"):
        raise _ProtocolError(505, "Unsupported HTTP version.\n")
    headers = []
    for line in lines[1:]:
        if ":" not in line:
            raise _ProtocolError(400, "Malformed header line.\n")
        name, value = line.split(":", 1)
        name = name.strip()
        if not name or any(c <= " " for c in name):
            raise _ProtocolError(400, "Malformed header name.\n")
        headers.append((name, value.strip()))
    return method, target, version, headers


def _parse_response_head(raw):
    text = raw[:-4].decode("iso-8859-1")
    lines = text.split("\r\n")
    if not lines:
        raise OSError("Empty upstream status line")
    parts = lines[0].split(" ", 2)
    if len(parts) < 2 or not parts[0].startswith("HTTP/"):
        raise OSError("Malformed upstream status line")
    version = parts[0]
    status = int(parts[1])
    reason = parts[2] if len(parts) == 3 else ""
    headers = []
    for line in lines[1:]:
        if ":" not in line:
            raise OSError("Malformed upstream header")
        name, value = line.split(":", 1)
        headers.append((name.strip(), value.strip()))
    return version, status, reason, headers


def _header_values(headers, name_lower):
    return [v for k, v in headers if k.lower() == name_lower]


def _classify_request_framing(version, headers):
    lengths = _header_values(headers, "content-length")
    tes = _header_values(headers, "transfer-encoding")
    if len(lengths) > 1 or (lengths and tes):
        raise _ProtocolError(400, "Ambiguous request framing.\n")
    req_mode = "none"
    req_length = 0
    if lengths:
        cl = lengths[0]
        if not cl or not cl.isascii() or not cl.isdigit():
            raise _ProtocolError(413, "Request body exceeds the 1 GiB streaming limit.\n")
        req_length = int(cl)
        if req_length > MAX_BODY_BYTES:
            raise _ProtocolError(413, "Request body exceeds the 1 GiB streaming limit.\n")
        req_mode = "fixed" if req_length > 0 else "none"
    elif tes:
        tokens = [
            tok.strip().lower()
            for v in tes
            for tok in v.split(",")
            if tok.strip()
        ]
        if tokens != ["chunked"]:
            raise _ProtocolError(400, "Unsupported Transfer-Encoding.\n")
        req_mode = "chunked"

    conn_tokens = _parse_connection_tokens(headers)
    is_upgrade = bool(_header_values(headers, "upgrade")) or ("upgrade" in conn_tokens)
    is_expect_100 = any(
        "100-continue" in v.lower() for v in _header_values(headers, "expect")
    )
    client_wants_close = (
        (version == "HTTP/1.0" and "keep-alive" not in conn_tokens)
        or ("close" in conn_tokens)
        or is_upgrade
        or is_expect_100
    )
    return req_mode, req_length, is_upgrade, is_expect_100, client_wants_close


def _classify_response_framing(method, version, status, headers):
    conn_tokens = _parse_connection_tokens(headers)
    if method == "HEAD" or status in (204, 304) or (100 <= status < 200):
        resp_mode, resp_length = "none", 0
    else:
        tes = _header_values(headers, "transfer-encoding")
        lengths = _header_values(headers, "content-length")
        if tes:
            tokens = [
                tok.strip().lower()
                for v in tes
                for tok in v.split(",")
                if tok.strip()
            ]
            if tokens and tokens[-1] == "chunked":
                resp_mode, resp_length = "chunked", 0
            else:
                resp_mode, resp_length = "eof", 0
        elif lengths:
            unique = {v.strip() for v in lengths}
            if len(unique) == 1:
                cl = next(iter(unique))
                if cl.isascii() and cl.isdigit():
                    resp_length = int(cl)
                    resp_mode = "fixed" if resp_length > 0 else "none"
                else:
                    resp_mode, resp_length = "eof", 0
            else:
                resp_mode, resp_length = "eof", 0
        else:
            resp_mode, resp_length = "eof", 0

    upstream_wants_close = (
        (version == "HTTP/1.0" and "keep-alive" not in conn_tokens)
        or ("close" in conn_tokens)
        or (resp_mode == "eof")
    )
    return resp_mode, resp_length, upstream_wants_close


async def _relay_fixed_body(reader, writer, length, *, idle_timeout):
    remaining = length
    while remaining > 0:
        chunk = await asyncio.wait_for(
            reader.read(min(STREAM_CHUNK_BYTES, remaining)),
            timeout=idle_timeout(),
        )
        if not chunk:
            raise OSError("Unexpected EOF during fixed-length body")
        writer.write(chunk)
        await writer.drain()
        remaining -= len(chunk)


async def _relay_chunked_body(reader, writer, *, idle_timeout, max_bytes=None):
    total = 0
    while True:
        size_line = await asyncio.wait_for(
            reader.readuntil(b"\r\n"), timeout=idle_timeout()
        )
        size_token = size_line[:-2].split(b";", 1)[0].strip()
        if not size_token:
            raise _ProtocolError(400, "Malformed chunk size.\n")
        try:
            chunk_size = int(size_token, 16)
        except ValueError as exc:
            raise _ProtocolError(400, "Invalid chunk size.\n") from exc
        if chunk_size < 0:
            raise _ProtocolError(400, "Negative chunk size.\n")
        if max_bytes is not None and total + chunk_size > max_bytes:
            raise _ProtocolError(413, "Chunked request body exceeds limit.\n")
        total += chunk_size
        writer.write(size_line)
        if chunk_size == 0:
            # Forward optional trailer headers through the terminating CRLF.
            while True:
                trailer = await asyncio.wait_for(
                    reader.readuntil(b"\r\n"), timeout=idle_timeout()
                )
                writer.write(trailer)
                if trailer == b"\r\n":
                    break
            await writer.drain()
            return
        remaining = chunk_size + 2  # payload + trailing CRLF
        while remaining > 0:
            data = await asyncio.wait_for(
                reader.read(min(STREAM_CHUNK_BYTES, remaining)),
                timeout=idle_timeout(),
            )
            if not data:
                raise OSError("Unexpected EOF during chunked body")
            writer.write(data)
            remaining -= len(data)
        await writer.drain()


async def _relay_eof_body(reader, writer, *, idle_timeout):
    while True:
        chunk = await asyncio.wait_for(
            reader.read(STREAM_CHUNK_BYTES), timeout=idle_timeout()
        )
        if not chunk:
            return
        writer.write(chunk)
        await writer.drain()


async def bridge_streams(
    client_reader, client_writer, upstream_reader, upstream_writer, *, idle_timeout
):
    """Bi-directional bounded byte pipe preserving WebSockets, upgrades, and streaming."""
    loop = asyncio.get_running_loop()
    last_io = loop.time()

    async def pipe(src, dst, *, is_upstream_to_client):
        nonlocal last_io
        try:
            while True:
                data = await src.read(STREAM_CHUNK_BYTES)
                if not data:
                    return
                last_io = loop.time()
                dst.write(data)
                await dst.drain()
        except (OSError, asyncio.CancelledError):
            if is_upstream_to_client:
                raise

    c2u = asyncio.create_task(
        pipe(client_reader, upstream_writer, is_upstream_to_client=False)
    )
    u2c = asyncio.create_task(
        pipe(upstream_reader, client_writer, is_upstream_to_client=True)
    )
    tasks = {c2u, u2c}
    try:
        while u2c in tasks:
            budget = idle_timeout()
            remaining = budget - (loop.time() - last_io)
            if remaining <= 0:
                break
            done, pending = await asyncio.wait(
                tasks,
                timeout=min(remaining, 0.25 if budget < 1.0 else 1.0),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if u2c in done:
                # Upstream EOF ends an HTTP response; discard any unread pipelined bytes.
                break
            tasks = pending
    finally:
        for task in (c2u, u2c):
            if not task.done():
                task.cancel()
        await asyncio.gather(c2u, u2c, return_exceptions=True)


class Handler:
    """Per-request helper preserving the start_ai hook surface for tests and callers."""

    def __init__(self, server):
        self.server = server

    def start_ai(self, force=False):
        if not (force or getattr(self.server, "start_ai", False)):
            return
        token = Path("/wake-credentials/token").read_text().strip()
        base = "http://ai-lifecycle.homelab-platform.svc.cluster.local:8080"
        headers = {
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
        }
        request = urllib.request.Request(base + "/wake-status", headers=headers)
        with urllib.request.urlopen(request, timeout=3) as response:
            status = json.load(response)
        if status["desired"] != "on":
            payload = {
                "command_id": str(uuid.uuid4()),
                "revision": status["revision"],
            }
            request = urllib.request.Request(
                base + "/wake",
                headers=headers,
                method="POST",
                data=json.dumps(payload).encode(),
            )
            with urllib.request.urlopen(request, timeout=3) as response:
                response.read(65536)


class Server:
    """Async HTTP/1.1 + WebSocket wake gateway with a synchronous serve/shutdown facade."""

    def __init__(
        self,
        server_address,
        handler_cls=Handler,
        *,
        max_connections=DEFAULT_MAX_CONNECTIONS,
        listen_backlog=DEFAULT_LISTEN_BACKLOG,
        slot_wait_seconds=DEFAULT_SLOT_WAIT_SECONDS,
        client_keepalive_seconds=DEFAULT_CLIENT_KEEPALIVE_SECONDS,
        upstream_pool_max_idle=DEFAULT_UPSTREAM_POOL_MAX_IDLE,
        upstream_pool_idle_seconds=DEFAULT_UPSTREAM_POOL_IDLE_SECONDS,
        bridge_idle_seconds=None,
    ):
        self.handler_cls = handler_cls or Handler
        self.max_connections = max(1, int(max_connections))
        self.listen_backlog = max(16, int(listen_backlog))
        self.slot_wait_seconds = float(slot_wait_seconds)
        self.client_keepalive_seconds = float(client_keepalive_seconds)
        self.upstream_pool_max_idle = max(0, int(upstream_pool_max_idle))
        self.upstream_pool_idle_seconds = float(upstream_pool_idle_seconds)
        self.bridge_idle_seconds = (
            None if bridge_idle_seconds is None else float(bridge_idle_seconds)
        )

        # Public attributes configured by main() or tests before serve_forever()
        self.activity = None
        self.backend = None
        self.wake_paths = set()
        self.chat_policy = False
        self.studio_login = None
        self.portable_studio = False
        self.wake_message = DEFAULT_WAKE_MESSAGE
        self.start_ai = False
        self.hold = None
        self.hold_starts_ai = False

        # Pre-bind the listening socket synchronously so server_address is valid
        # immediately after __init__, matching ThreadingHTTPServer semantics.
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(server_address)
        sock.listen(self.listen_backlog)
        sock.setblocking(False)
        self._sock = sock
        self.server_address = sock.getsockname()

        self._loop = None
        self._stop_event = None
        self._ready = threading.Event()
        self._done = threading.Event()
        self._shutdown_requested = False
        self._closed = False

    def _idle_timeout(self):
        if self.bridge_idle_seconds is not None:
            return self.bridge_idle_seconds
        return float(BRIDGE_IDLE_SECONDS)

    async def _send_reply(
        self,
        writer,
        method,
        status,
        text,
        *,
        content_type="text/plain; charset=utf-8",
        extra_headers=(),
        keep_alive=False,
    ):
        reason = http.client.responses.get(status, "Status")
        payload = text.encode("utf-8") if isinstance(text, str) else text
        lines = [
            f"HTTP/1.1 {status} {reason}",
            f"Content-Type: {content_type}",
            f"Content-Length: {len(payload)}",
            "Cache-Control: no-store",
            f"Connection: {'keep-alive' if keep_alive else 'close'}",
        ]
        for k, v in extra_headers:
            lines.append(f"{k}: {v}")
        head = ("\r\n".join(lines) + "\r\n\r\n").encode("iso-8859-1")
        writer.write(head)
        if method != "HEAD" and payload:
            writer.write(payload)
        await writer.drain()

    async def _handle_power(self, method, target, headers, reader, writer):
        """Owner hold page & healthz. Never reaches the application or counts as activity."""
        path = target.split("?", 1)[0]
        if path == "/_power/healthz":
            healthy = bool(self.activity and self.activity.healthy)
            await self._send_reply(
                writer, method, 200 if healthy else 503, "gateway\n"
            )
            return
        hold = getattr(self, "hold", None)
        if hold is None:
            await self._send_reply(
                writer, method, 404, "No hold is configured for this gateway.\n"
            )
            return
        if method == "GET" and path == "/_power/status":
            state = await asyncio.to_thread(hold.status)
            await self._send_reply(
                writer,
                method,
                200,
                json.dumps(state) + "\n",
                content_type="application/json",
            )
            return
        if method == "POST" and path in ("/_power/hold", "/_power/release"):
            sfs = _header_values(headers, "sec-fetch-site")
            site = sfs[0] if sfs else "same-origin"
            if site not in ("same-origin", "none"):
                await self._send_reply(
                    writer, method, 403, "Cross-site power requests are refused.\n"
                )
                return
            lengths = _header_values(headers, "content-length")
            length = int(lengths[0]) if lengths and lengths[0].isdigit() else 0
            if length > 4096:
                await self._send_reply(writer, method, 413, "Body too large.\n")
                return
            if length > 0:
                await asyncio.wait_for(
                    reader.readexactly(length), timeout=HEADER_READ_TIMEOUT_SECONDS
                )
            if path == "/_power/hold":
                await asyncio.to_thread(hold.set)
                if getattr(self, "hold_starts_ai", False):
                    try:
                        handler = self.handler_cls(self)
                        await asyncio.to_thread(handler.start_ai, True)
                    except Exception:
                        pass  # The lease is set; the next chat starts the runtime through the gateway path.
            else:
                await asyncio.to_thread(hold.release)
            head = (
                "HTTP/1.1 303 See Other\r\n"
                "Location: /_power/\r\n"
                "Content-Length: 0\r\n"
                "Cache-Control: no-store\r\n"
                "Connection: close\r\n\r\n"
            ).encode("iso-8859-1")
            writer.write(head)
            await writer.drain()
            return
        if method in ("GET", "HEAD") and path == "/_power/":
            state = await asyncio.to_thread(hold.status)
            if state["held"]:
                status_text = (
                    "Held awake until "
                    + state["until"].replace("T", " ").replace("+00:00", " UTC")
                    + ". The server and the AI runtime stay up until then, or until you release."
                )
            else:
                status_text = (
                    "Not held. The model stops after 5 minutes without a chat and "
                    "the server powers off 5 minutes after that. The next tap wakes it, about 10 minutes."
                )
            page = HOLD_PAGE.replace("{status}", status_text).replace(
                "{hours}", str(hold.max_seconds // 3600)
            )
            await self._send_reply(
                writer, method, 200, page, content_type="text/html; charset=utf-8"
            )
            return
        await self._send_reply(writer, method, 404, "Unknown power operation.\n")

    async def _relay_response(
        self,
        method,
        client_reader,
        client_writer,
        upstream_reader,
        upstream_writer,
        *,
        client_wants_close,
    ):
        """Relay response head(s) and body; return (client_reusable, upstream_reusable)."""
        while True:
            raw_resp = await _read_head(
                upstream_reader, timeout=self._idle_timeout()
            )
            if raw_resp is None:
                raise OSError("Upstream closed before sending response headers")
            resp_ver, status, reason, resp_headers = _parse_response_head(raw_resp)
            if 100 <= status < 200 and status != 101:
                client_writer.write(raw_resp)
                await client_writer.drain()
                continue
            if status == 101:
                client_writer.write(raw_resp)
                await client_writer.drain()
                await bridge_streams(
                    client_reader,
                    client_writer,
                    upstream_reader,
                    upstream_writer,
                    idle_timeout=self._idle_timeout,
                )
                return False, False

            resp_mode, resp_length, upstream_wants_close = _classify_response_framing(
                method, resp_ver, status, resp_headers
            )
            client_reusable = (
                not client_wants_close
                and resp_mode != "eof"
                and not self._shutdown_requested
            )
            upstream_reusable = not upstream_wants_close and not self._shutdown_requested

            out_headers = _filter_headers(resp_headers, keep_upgrade=False)
            out_headers.append(
                ("Connection", "keep-alive" if client_reusable else "close")
            )
            status_line = (
                f"{resp_ver} {status} {reason}".rstrip()
                if reason
                else f"{resp_ver} {status}"
            )
            head_bytes = (
                status_line
                + "\r\n"
                + "".join(f"{k}: {v}\r\n" for k, v in out_headers)
                + "\r\n"
            ).encode("iso-8859-1")
            client_writer.write(head_bytes)
            await client_writer.drain()

            if resp_mode == "none":
                return client_reusable, upstream_reusable
            if resp_mode == "fixed":
                await _relay_fixed_body(
                    upstream_reader,
                    client_writer,
                    resp_length,
                    idle_timeout=self._idle_timeout,
                )
                return client_reusable, upstream_reusable
            if resp_mode == "chunked":
                await _relay_chunked_body(
                    upstream_reader,
                    client_writer,
                    idle_timeout=self._idle_timeout,
                )
                return client_reusable, upstream_reusable
            await _relay_eof_body(
                upstream_reader, client_writer, idle_timeout=self._idle_timeout
            )
            return False, False

    @staticmethod
    def portable_studio_work(method, target, headers):
        path, _, query = target.partition("?")
        if method == "POST":
            return path in {
                "/api/chat/stream",
                "/api/images/generate",
                "/api/images/save",
                "/api/images/inspect",
                "/api/images/library/delete",
                "/api/images/library/stars",
                "/api/chats",
            }
        if method == "DELETE":
            return bool(re.fullmatch(r"/api/chats/[a-zA-Z0-9_-]+", path))
        if method != "GET":
            return False
        explicitly_opened = _header_values(headers, "x-studio-action") == ["1"]
        if explicitly_opened and (
            path == "/api/images/library"
            or re.fullmatch(r"/api/images/library/[^/]+/metadata", path)
        ):
            return True
        return bool(
            re.fullmatch(r"/api/images/library/[^/]+", path)
        ) and "download" in query.split("&")

    async def _proxy_request(
        self,
        method,
        target,
        version,
        headers,
        client_reader,
        client_writer,
        pool,
    ):
        """Proxy one validated HTTP request; return True if client socket can stay open."""
        acquired = False
        tracked = False
        try:
            req_mode, req_length, is_upgrade, is_expect_100, client_wants_close = (
                _classify_request_framing(version, headers)
            )
            if self.studio_login is not None:
                logins = _header_values(headers, "tailscale-user-login")
                if (
                    not self.studio_login
                    or logins != [self.studio_login]
                    or (
                        self.portable_studio
                        and _header_values(headers, "tailscale-user-tags")
                    )
                ):
                    await self._send_reply(client_writer, method, 403, "Forbidden")
                    return False
            if self.chat_policy and self.activity.chat_drain.startswith((STARTUP_PREFIX, PARKED_PREFIX)):
                await self._send_reply(
                    client_writer,
                    method,
                    503,
                    DEFAULT_WAKE_MESSAGE + "\n",
                    extra_headers=[("Retry-After", "10")],
                    keep_alive=False,
                )
                return False
            navigation = (
                self.chat_policy
                and method == "GET"
                and not is_upgrade
                and (
                    "navigate" in _header_values(headers, "sec-fetch-mode")
                    or (
                        not _header_values(headers, "sec-fetch-mode")
                        and any(
                            "text/html" in v for v in _header_values(headers, "accept")
                        )
                    )
                )
                and not target.startswith(
                    ("/_app/", "/static/", "/ws/", "/api/", "/health")
                )
            )
            tracked = (
                (
                    method not in {"GET", "HEAD", "OPTIONS"}
                    or "1" in _header_values(headers, "x-studio-action")
                )
                if self.studio_login is not None
                else chat_work(method, target)
                if self.chat_policy
                else not self.wake_paths or target.split("?", 1)[0] in self.wake_paths
            )
            if self.portable_studio:
                tracked = self.portable_studio_work(method, target, headers)
            if tracked and self.activity is not None:
                fast = getattr(self.activity, "try_fast_begin", None)
                if callable(fast):
                    if not fast():
                        await asyncio.to_thread(self.activity.begin)
                else:
                    self.activity.begin()
                acquired = True

            use_pool = not (is_upgrade or is_expect_100)
            try:
                if self.chat_policy and self.activity.chat_drain:
                    raise OSError("Chat is draining")
                upstream_reader, upstream_writer = await pool.acquire(
                    self.backend, connect_timeout=3.0, use_pool=use_pool
                )
            except OSError:
                if navigation and not acquired:
                    tracked = True
                    await asyncio.to_thread(self.activity.begin)
                    acquired = True
                note_cold = getattr(self.activity, "note_cold", None)
                if callable(note_cold) and (acquired or not self.chat_policy):
                    note_cold()
                try:
                    handler = self.handler_cls(self)
                    if not self.chat_policy:
                        await asyncio.to_thread(handler.start_ai)
                except Exception:
                    pass  # Never bypass lifecycle/storage checks.
                extra = [("Retry-After", "10")]
                accept_vals = _header_values(headers, "accept")
                if navigation or (
                    not self.chat_policy
                    and method == "GET"
                    and any("text/html" in v for v in accept_vals)
                ):
                    extra.append(("Refresh", "10"))
                wake_msg = (
                    getattr(self, "wake_message", DEFAULT_WAKE_MESSAGE)
                    or DEFAULT_WAKE_MESSAGE
                )
                page = self.studio_login is not None and navigation
                if page:
                    wake_msg = (
                        '<!doctype html><html lang="en"><meta charset="utf-8">'
                        '<meta name="viewport" content="width=device-width, initial-scale=1">'
                        "<title>Starting Gemini Studio</title>"
                        "<style>body{font:1.1rem system-ui;color-scheme:light dark;"
                        "max-width:34rem;margin:20vh auto;padding:1rem}progress{width:100%}</style>"
                        '<main><h1>Gemini Studio</h1><progress aria-label="Starting"></progress>'
                        f"<p>{html.escape(wake_msg)}</p></main></html>"
                    )
                if (
                    self.portable_studio
                    and tracked
                    and method not in {"GET", "HEAD", "OPTIONS"}
                ):
                    wake_msg += " Submit this request again once Studio is ready."
                await self._send_reply(
                    client_writer,
                    method,
                    503,
                    wake_msg + "\n",
                    content_type="text/html; charset=utf-8"
                    if page
                    else "text/plain; charset=utf-8",
                    extra_headers=extra,
                    keep_alive=False,
                )
                return False
            upstream_reusable = False
            client_reusable = False
            try:
                # Fixed destination: preserve end-to-end auth and upgrades,
                # strip hop-by-hop headers, never allow alternate proxy targets.
                out_headers = _filter_headers(headers, keep_upgrade=is_upgrade)
                if is_upgrade:
                    out_headers.append(("Connection", "Upgrade"))
                elif is_expect_100:
                    out_headers.append(("Connection", "close"))
                else:
                    out_headers.append(("Connection", "keep-alive"))
                req_head = (
                    f"{method} {target} HTTP/1.1\r\n"
                    + "".join(f"{k}: {v}\r\n" for k, v in out_headers)
                    + "\r\n"
                ).encode("iso-8859-1")
                upstream_writer.write(req_head)
                await upstream_writer.drain()

                # From here bytes have reached the application: never replay.
                if is_upgrade or is_expect_100:
                    await bridge_streams(
                        client_reader,
                        client_writer,
                        upstream_reader,
                        upstream_writer,
                        idle_timeout=self._idle_timeout,
                    )
                    return False

                if req_mode == "none":
                    client_reusable, upstream_reusable = await self._relay_response(
                        method,
                        client_reader,
                        client_writer,
                        upstream_reader,
                        upstream_writer,
                        client_wants_close=client_wants_close,
                    )
                else:

                    async def send_body():
                        if req_mode == "fixed":
                            await _relay_fixed_body(
                                client_reader,
                                upstream_writer,
                                req_length,
                                idle_timeout=self._idle_timeout,
                            )
                        else:
                            await _relay_chunked_body(
                                client_reader,
                                upstream_writer,
                                idle_timeout=self._idle_timeout,
                                max_bytes=MAX_BODY_BYTES,
                            )

                    req_task = asyncio.create_task(send_body())
                    resp_task = asyncio.create_task(
                        self._relay_response(
                            method,
                            client_reader,
                            client_writer,
                            upstream_reader,
                            upstream_writer,
                            client_wants_close=client_wants_close,
                        )
                    )
                    try:
                        done, pending = await asyncio.wait(
                            {req_task, resp_task},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if resp_task in done:
                            c_ok, u_ok = resp_task.result()
                            if req_task in done:
                                req_task.result()
                                client_reusable, upstream_reusable = c_ok, u_ok
                            else:
                                # Early response (e.g. 401/413) while client still uploading.
                                req_task.cancel()
                                await asyncio.gather(req_task, return_exceptions=True)
                                client_reusable, upstream_reusable = False, False
                        else:
                            # Request body finished first (or failed); propagate any error.
                            req_task.result()
                            client_reusable, upstream_reusable = await resp_task
                    except Exception:
                        for task in (req_task, resp_task):
                            if not task.done():
                                task.cancel()
                        await asyncio.gather(
                            req_task, resp_task, return_exceptions=True
                        )
                        raise
            finally:
                if upstream_reusable:
                    pool.release(self.backend, upstream_reader, upstream_writer)
                else:
                    await _close_writer(upstream_writer)
            return client_reusable
        except _ProtocolError as exc:
            await self._send_reply(
                client_writer, method, exc.status, exc.message, keep_alive=False
            )
            return False
        except Exception:
            if not acquired and tracked and self.activity is not None:
                try:
                    await self._send_reply(
                        client_writer,
                        method,
                        503,
                        "Activity tracking is unavailable. Retry later.\n",
                        keep_alive=False,
                    )
                except OSError:
                    pass
            return False
        finally:
            if acquired and self.activity is not None:
                self.activity.finish()

    async def _run_loop(self):
        self._loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()
        pool = UpstreamPool(
            max_idle=self.upstream_pool_max_idle,
            idle_ttl=self.upstream_pool_idle_seconds,
        )
        proxy_sem = asyncio.Semaphore(self.max_connections)
        max_open_conns = self.max_connections * 2
        open_conns = 0
        waiting_slots = 0
        active_tasks = set()

        async def handle_client(reader, writer):
            nonlocal open_conns, waiting_slots
            if open_conns >= max_open_conns:
                try:
                    await self._send_reply(
                        writer,
                        "GET",
                        503,
                        "Gateway is saturated. Retry shortly.\n",
                        extra_headers=[("Retry-After", "1")],
                        keep_alive=False,
                    )
                except OSError:
                    pass
                await _close_writer(writer)
                return

            open_conns += 1
            _enable_keepalive(writer)
            first_request = True
            try:
                while not self._shutdown_requested:
                    read_timeout = (
                        HEADER_READ_TIMEOUT_SECONDS
                        if first_request
                        else self.client_keepalive_seconds
                    )
                    try:
                        raw_head = await _read_head(reader, timeout=read_timeout)
                    except TimeoutError:
                        return
                    except _ProtocolError as exc:
                        await self._send_reply(
                            writer, "GET", exc.status, exc.message, keep_alive=False
                        )
                        return
                    except OSError:
                        return
                    if raw_head is None:
                        return
                    first_request = False

                    try:
                        method, target, version, headers = _parse_request_head(raw_head)
                    except _ProtocolError as exc:
                        await self._send_reply(
                            writer, "GET", exc.status, exc.message, keep_alive=False
                        )
                        return

                    # Control/probe endpoints bypass proxy concurrency limits.
                    path_only = target.split("?", 1)[0]
                    if path_only == "/_power/healthz" or path_only.startswith("/_power/"):
                        await self._handle_power(method, target, headers, reader, writer)
                        return

                    if not target.startswith("/") or target.startswith("//"):
                        await self._send_reply(
                            writer,
                            method,
                            400,
                            "Origin-form request target required.\n",
                            keep_alive=False,
                        )
                        return

                    # Bounded active-request semaphore with short queue wait and graceful 503.
                    if waiting_slots >= self.max_connections:
                        _warn("overload waiter cap reached; shedding request with 503")
                        await self._send_reply(
                            writer,
                            method,
                            503,
                            "Gateway is busy. Retry shortly.\n",
                            extra_headers=[("Retry-After", "1")],
                            keep_alive=False,
                        )
                        return

                    waiting_slots += 1
                    got_slot = False
                    try:
                        await asyncio.wait_for(
                            proxy_sem.acquire(), timeout=self.slot_wait_seconds
                        )
                        got_slot = True
                    except TimeoutError:
                        _warn("proxy concurrency limit reached; returning 503")
                        await self._send_reply(
                            writer,
                            method,
                            503,
                            "Gateway is busy. Retry shortly.\n",
                            extra_headers=[("Retry-After", "1")],
                            keep_alive=False,
                        )
                        return
                    finally:
                        waiting_slots -= 1

                    try:
                        keep_open = await self._proxy_request(
                            method, target, version, headers, reader, writer, pool
                        )
                    finally:
                        if got_slot:
                            proxy_sem.release()

                    if not keep_open:
                        return
            except (OSError, asyncio.CancelledError):
                return
            finally:
                open_conns -= 1
                await _close_writer(writer)

        def on_connect(reader, writer):
            task = self._loop.create_task(handle_client(reader, writer))
            active_tasks.add(task)
            task.add_done_callback(active_tasks.discard)

        server = await asyncio.start_server(
            on_connect,
            sock=self._sock,
            backlog=self.listen_backlog,
            limit=STREAM_BUFFER_LIMIT,
        )
        self._ready.set()
        if self._shutdown_requested:
            self._stop_event.set()
        try:
            await self._stop_event.wait()
        finally:
            server.close()
            pool.close()
            for task in list(active_tasks):
                task.cancel()
            if active_tasks:
                await asyncio.gather(*active_tasks, return_exceptions=True)
            await server.wait_closed()

    def serve_forever(self):
        self._done.clear()
        try:
            asyncio.run(self._run_loop())
        finally:
            self._ready.set()
            self._done.set()

    def shutdown(self):
        self._shutdown_requested = True
        self._ready.wait(timeout=2.0)
        loop = self._loop
        stop_event = self._stop_event
        if loop is not None and stop_event is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(stop_event.set)
            except RuntimeError:
                pass
        self._done.wait(timeout=5.0)

    def server_close(self):
        if self._closed:
            return
        self._closed = True
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass


def main():
    idle_flush = float(
        os.environ.get("IDLE_FLUSH_SECONDS", str(DEFAULT_IDLE_FLUSH_SECONDS))
    )
    activity = Activity(idle_flush_seconds=idle_flush)
    bridge_idle_env = os.environ.get("BRIDGE_IDLE_SECONDS")
    server = Server(
        ("0.0.0.0", 8080),
        Handler,
        max_connections=int(
            os.environ.get("MAX_CONCURRENT_CONNECTIONS", str(DEFAULT_MAX_CONNECTIONS))
        ),
        listen_backlog=int(
            os.environ.get("LISTEN_BACKLOG", str(DEFAULT_LISTEN_BACKLOG))
        ),
        slot_wait_seconds=float(
            os.environ.get("SLOT_WAIT_SECONDS", str(DEFAULT_SLOT_WAIT_SECONDS))
        ),
        client_keepalive_seconds=float(
            os.environ.get(
                "CLIENT_KEEPALIVE_SECONDS", str(DEFAULT_CLIENT_KEEPALIVE_SECONDS)
            )
        ),
        upstream_pool_max_idle=int(
            os.environ.get(
                "UPSTREAM_POOL_MAX_IDLE", str(DEFAULT_UPSTREAM_POOL_MAX_IDLE)
            )
        ),
        upstream_pool_idle_seconds=float(
            os.environ.get(
                "UPSTREAM_POOL_IDLE_SECONDS", str(DEFAULT_UPSTREAM_POOL_IDLE_SECONDS)
            )
        ),
        bridge_idle_seconds=None if not bridge_idle_env else float(bridge_idle_env),
    )
    server.activity = activity
    server.backend = (os.environ["UPSTREAM_HOST"], int(os.environ["UPSTREAM_PORT"]))
    policy = os.environ.get("ACTIVITY_POLICY", "")
    if policy not in ("", "open-webui", "gemini-studio", "gemini-studio-portable"):
        raise ValueError("Unknown activity policy")
    server.chat_policy = bool(policy)
    if server.chat_policy:
        # A restarted gateway closes proxy admission until it reads its Lease.
        if policy in {"open-webui", "gemini-studio-portable"}:
            activity.chat_drain = STARTUP_PREFIX
        activity.chat_backend = server.backend
        if policy in {"gemini-studio", "gemini-studio-portable"}:
            server.portable_studio = activity.portable_studio = (
                policy == "gemini-studio-portable"
            )
            server.studio_login = os.environ["STUDIO_LOGIN"]
            activity.studio = True
            activity.chat_backend = (server.backend[0], 3001)
    server.start_ai = os.environ.get("START_AI") == "true"
    server.wake_paths = set(filter(None, os.environ.get("WAKE_PATHS", "").split(",")))
    server.wake_message = os.environ.get("WAKE_MESSAGE") or DEFAULT_WAKE_MESSAGE
    server.hold = None
    if os.environ.get("HOLD_LEASE"):
        server.hold = Hold(
            os.environ["HOLD_NAMESPACE"],
            os.environ["HOLD_LEASE"],
            int(os.environ.get("HOLD_MAX_SECONDS", "43200")),
        )
        server.hold_starts_ai = os.environ.get("HOLD_STARTS_AI") == "true"

    def handle_signal(_signum, _frame):
        activity.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    threading.Thread(
        target=activity.heartbeat, args=(server.hold,), daemon=True
    ).start()
    try:
        server.serve_forever()
    finally:
        activity.stop()
        server.server_close()


if __name__ == "__main__":
    main()
