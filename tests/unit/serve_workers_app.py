"""A tiny ASGI app for test_serve.py's worker processes: answers with its process id
after holding its worker's event loop for a moment, as a CPU-bound request does."""

import os
import time


async def app(scope, receive, send):
    if scope["type"] != "http":
        return
    time.sleep(0.3)
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
    await send({"type": "http.response.body", "body": str(os.getpid()).encode()})
