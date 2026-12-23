"""Exercise the pinned WebUI and activity adapter against a loopback-only model."""

from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
from threading import Thread
from time import monotonic, sleep

from stream_probe import inspect_stream

MODEL = "synthetic-stream"


class SyntheticProvider(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        if self.path != "/v1/models":
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({
            "object": "list", "data": [{"id": MODEL, "object": "model"}],
        }).encode())

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if not request.get("stream") or request.get("model") != MODEL:
            self.send_error(400)
            return
        if activity()["pending"] < 1:
            self.send_error(502, "WebUI did not report active work")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for delta, finish in [({"content": "one"}, None), ({"content": " two"}, None), ({}, "stop")]:
            chunk = {
                "id": "chatcmpl-synthetic", "object": "chat.completion.chunk",
                "model": MODEL, "created": 1,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }
            self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
            self.wfile.flush()
            sleep(0.5)
        self.wfile.write(b"data: [DONE]\n\n")


def request(method, path, body=None):
    connection = HTTPConnection("127.0.0.1", 8080, timeout=15)
    with closing(connection):
        connection.request(method, path, json.dumps(body) if body else None, {
            "Content-Type": "application/json",
        })
        with connection.getresponse() as response:
            return response.status, response.read()


def activity():
    status, body = request("GET", "/_power/chat-activity")
    if status != 200:
        raise RuntimeError(f"activity returned HTTP {status}")
    return json.loads(body)


def exercise():
    for _ in range(120):
        try:
            if request("GET", "/health")[0] == 200:
                break
        except OSError:
            pass
        sleep(0.5)
    else:
        raise RuntimeError("isolated WebUI did not become ready")

    if request("GET", "/api/models")[0] not in (401, 403):
        raise RuntimeError("isolated WebUI did not deny anonymous model access")
    status, body = request("POST", "/api/v1/auths/signup", {
        "name": "Synthetic test", "email": "stream@example.invalid",
        "password": secrets.token_urlsafe(32),
    })
    if status != 200:
        raise RuntimeError(f"synthetic signup returned HTTP {status}")
    token = json.loads(body)["token"]

    before = activity()["completed"]
    with closing(HTTPConnection("127.0.0.1", 8080, timeout=15)) as connection:
        start = monotonic()
        connection.request("POST", "/api/chat/completions", json.dumps({
            "model": MODEL, "messages": [{"role": "user", "content": "Count to two."}],
            "stream": True, "max_tokens": 16,
        }), {"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
        with connection.getresponse() as response:
            result = inspect_stream(response, start)
    if result["complete_ms"] - result["first_text_ms"] < 500:
        raise RuntimeError("isolated WebUI buffered the synthetic stream")
    for _ in range(20):
        after = activity()
        if after["pending"] == after["runs"] == 0 and after["completed"] > before:
            print(json.dumps(result | {"activity_returned_to_idle": True}, sort_keys=True))
            return
        sleep(0.1)
    raise RuntimeError("isolated WebUI did not record completion and return to idle")


def main():
    if {name for _, name in socket.if_nameindex()} != {"lo"}:
        raise RuntimeError("run this rehearsal in a container with --network none")
    with (
        ThreadingHTTPServer(("127.0.0.1", 0), SyntheticProvider) as provider,
        tempfile.TemporaryFile(dir="/tmp") as output,
    ):
        Thread(target=provider.serve_forever, daemon=True).start()
        webui = subprocess.Popen([
            sys.executable, "-m", "uvicorn", "chat_activity:app",
            "--app-dir", "/opt/chat-activity", "--host", "127.0.0.1", "--port", "8080",
        ], stdout=output, stderr=subprocess.STDOUT, env=dict(
            os.environ,
            OPENAI_API_BASE_URL=f"http://127.0.0.1:{provider.server_port}/v1",
            OPENAI_API_KEY="synthetic",
            WEBUI_SECRET_KEY=secrets.token_urlsafe(32),
        ))
        try:
            exercise()
        finally:
            webui.terminate()
            webui.wait(timeout=10)
            provider.shutdown()


if __name__ == "__main__":
    main()
