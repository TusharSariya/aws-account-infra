"""Verify authenticated Open WebUI HTTP streaming through the private ingress."""

import argparse
import getpass
from http.client import HTTPException, HTTPSConnection
import json
from time import monotonic
from urllib.parse import urlsplit
import warnings


class ProbeError(Exception):
    """A failure that can be reported without exposing response data."""


def sse_events(response):
    """Read complete data frames without accumulating the full reply."""
    data = []
    remaining = 1024 * 1024
    deadline = monotonic() + 120
    while monotonic() < deadline:
        line = response.readline(min(remaining + 1, 65537))
        if not line:
            return
        remaining -= len(line)
        if remaining < 0 or len(line) > 65536:
            raise ProbeError("SSE response exceeded the probe limit")
        line = line.rstrip(b"\r\n")
        if not line and data:
            yield b"\n".join(data)
            data.clear()
        elif line.startswith(b"data:"):
            data.append(line.removeprefix(b"data:").removeprefix(b" "))
    raise ProbeError("SSE response exceeded the probe deadline")


def inspect_stream(response, started):
    if response.status != 200:
        raise ProbeError(f"completion returned HTTP {response.status}")
    media_type = response.getheader("Content-Type", "").split(";", 1)[0]
    if media_type.strip().lower() != "text/event-stream":
        raise ProbeError("completion was not an SSE response")
    first_delta_ms = None
    text_frames = 0
    finished = False
    for event in sse_events(response):
        if event == b"[DONE]":
            if text_frames < 2 or not finished:
                raise ProbeError("SSE completion lacked multiple text frames or a finish reason")
            return {
                "text_frames": text_frames,
                "first_text_ms": first_delta_ms,
                "complete_ms": round((monotonic() - started) * 1000),
            }
        try:
            chunk = json.loads(event)
            if chunk.get("error"):
                raise ProbeError("SSE returned a provider error")
            choices = chunk["choices"]
            if any(isinstance(choice["delta"].get("content"), str)
                   and choice["delta"]["content"] for choice in choices):
                text_frames += 1
                if first_delta_ms is None:
                    first_delta_ms = round((monotonic() - started) * 1000)
            finished |= any(choice.get("finish_reason") in {"stop", "length"} for choice in choices)
        except (UnicodeError, ValueError, TypeError, AttributeError, KeyError):
            raise ProbeError("SSE returned an invalid completion frame") from None
    raise ProbeError("SSE ended without a completion marker")


def probe(host, port, model, token):
    connection = HTTPSConnection(host, port=port, timeout=20)
    try:
        connection.request("GET", "/api/models")
        with connection.getresponse() as response:
            if response.status not in (401, 403):
                raise ProbeError(f"anonymous model request returned HTTP {response.status}")
    finally:
        connection.close()

    # This request has no saved-chat ID, browser session ID or attachments.
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": "Count from one to twenty in words."}],
        "stream": True,
        "max_tokens": 96,
    })
    connection = HTTPSConnection(host, port=port, timeout=20)
    try:
        started = monotonic()
        connection.request("POST", "/api/chat/completions", body=body, headers={
            "Accept": "text/event-stream",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        })
        with connection.getresponse() as response:
            return inspect_stream(response, started)
    finally:
        connection.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("origin", help="private Open WebUI HTTPS origin")
    parser.add_argument("--model", required=True, help="existing no-charge streaming model")
    arguments = parser.parse_args()
    try:
        origin = urlsplit(arguments.origin)
        port = origin.port
    except ValueError:
        parser.error("invalid origin")
    if (origin.scheme != "https" or not origin.hostname or origin.username is not None
            or origin.path not in ("", "/") or origin.query or origin.fragment):
        parser.error("provide an HTTPS origin with no user info, query, fragment or route")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            token = getpass.getpass("Open WebUI bearer credential: ").strip()
        if not token or any(not 33 <= ord(character) <= 126 for character in token):
            raise ProbeError("invalid bearer credential")
        print(json.dumps(probe(origin.hostname, port, arguments.model, token), sort_keys=True))
    except ProbeError as error:
        parser.exit(1, f"{error}\n")
    except (getpass.GetPassWarning, EOFError):
        parser.exit(1, "a private terminal is required for hidden credential input\n")
    except (OSError, HTTPException, ValueError):
        parser.exit(1, "HTTPS request failed\n")


if __name__ == "__main__":
    main()
