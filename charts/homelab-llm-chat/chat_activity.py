"""Single-worker ASGI adapter for the pinned Open WebUI image.

The gateway owns /_power/* externally. Never expose run IDs or message content.
"""

import json
import time

from open_webui.main import app as webui
from open_webui.runs import runs

ACTIVITY = "/_power/chat-activity"
pending = 0
last_completed = 0.0
watched = set()


def finished(task):
    global last_completed
    watched.discard(task)
    last_completed = time.time()


def watch_runs():
    # Browser completions return before their tasks finish. Attach once, even
    # when a task is shared by multiple requests, and cover cancellations.
    for task in runs.values():
        if task not in watched:
            watched.add(task)
            task.add_done_callback(finished)


async def app(scope, receive, send):
    global pending, last_completed
    if scope["type"] != "http":
        return await webui(scope, receive, send)
    path = scope["path"]
    if path == ACTIVITY:
        if scope.get("raw_path") != ACTIVITY.encode() or scope["method"] != "GET":
            await send({"type": "http.response.start", "status": 404, "headers": []})
            return await send({"type": "http.response.body", "body": b""})
        watch_runs()
        body = json.dumps(
            {
                "runs": len(runs),
                "pending": pending,
                "completed": last_completed,
            }
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"cache-control", b"no-store"),
                ],
            }
        )
        return await send({"type": "http.response.body", "body": body})

    # Track through ASGI background tasks (including file processing), even
    # after the last HTTP response byte. Mirror gateway.chat_work for browser sync.
    work = scope["method"] in {"POST", "PUT", "PATCH", "DELETE"} and not (
        path.startswith("/ws/")
        or (path + "/").startswith("/api/v1/auths/sessions/refresh/")
        or (scope["method"] == "POST" and path.rstrip("/") == "/api/v1/auths/update/timezone")
    )
    if not work:
        return await webui(scope, receive, send)
    pending += 1
    try:
        return await webui(scope, receive, send)
    finally:
        pending -= 1
        last_completed = time.time()
        watch_runs()
