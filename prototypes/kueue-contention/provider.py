"""Run synthetic providers and bounded compute inside fixture containers."""

import hashlib
import http.server
import json
from pathlib import Path
import sys
import time
import urllib.request


def batch(role):
    payload = (role.encode() * (2**21 // len(role) + 1))[: 2**21]
    scratch = Path("/tmp/result")
    scratch.write_bytes(payload)
    expected = hashlib.sha256(payload).hexdigest()
    print("waiting", flush=True)
    deadline = time.monotonic() + 240
    while not Path("/tmp/finish").exists():
        if time.monotonic() >= deadline:
            raise SystemExit("fixture deadline")
        time.sleep(0.2)
    if hashlib.sha256(scratch.read_bytes()).hexdigest() != expected:
        raise SystemExit("scratch output lost")
    scratch.unlink()
    print("complete " + expected, flush=True)


def serve(role, port, dependency):
    cache = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if not (self.path == "/ready" or self.path.startswith("/fixture/")):
                self.send_error(404)
                return
            try:
                if dependency:
                    with urllib.request.urlopen(
                        dependency + self.path, timeout=1
                    ) as upstream:
                        data = json.load(upstream)
                elif self.path == "/ready":
                    data = {"ready": role}
                else:
                    request = self.path.rsplit("/", 1)[1]
                    if request not in cache:
                        cache[request] = hashlib.sha256(request.encode()).hexdigest()
                    data = {"result": cache[request], "executions": len(cache)}
            except OSError:
                self.send_error(503)
                return
            output = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", len(output))
            self.end_headers()
            self.wfile.write(output)

        def log_message(self, *_):
            pass

    http.server.ThreadingHTTPServer(("", int(port)), Handler).serve_forever()


if __name__ == "__main__":
    if len(sys.argv) == 2:
        batch(sys.argv[1])
    else:
        serve(*sys.argv[1:])
