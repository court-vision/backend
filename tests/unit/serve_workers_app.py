"""A tiny ASGI app for test_serve.py's worker processes: answers with its process id, and
the id of the process that loaded it (when the launcher noted one), after holding its worker's
event loop for a moment, as a CPU-bound request does."""

import os
import time

loaded_by = None   # set by the launcher, in its own memory only


async def app(scope, receive, send):
    if scope["type"] != "http":
        return
    time.sleep(0.3)
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
    await send({"type": "http.response.body", "body": f"{os.getpid()} {loaded_by}".encode()})
