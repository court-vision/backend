"""
core/http_phases.py end to end: real calls to a local HTTP server, through
httpx (async and blocking) and httpx2 (the Anthropic SDK's client), inside a
request, come out of the writer with their phases on the wire.

Uses the process-wide tracer provider, as test_request_tracing.py does.
"""

import asyncio
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from anthropic import DefaultAsyncHttpxClient
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core import tracing
from core.http_phases import PHASES, phase_hooks, sync_phase_hooks
from core.request_timing import summarize
from core.tracing import RequestSpanMiddleware, timed
from db.base import db
from services import request_timings


class _Answer(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # kept alive, so a second call reuses the connection

    def do_GET(self):
        if self.path == "/moved":
            # Closing this connection makes the next hop open its own.
            self.send_response(302)
            self.send_header("Location", "/")
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            return
        body = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Answer)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}/"
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
def rows():
    """The rows of the requests finished during the test."""
    tracing.init_tracing(request_timings.queue, service_name="api", version="test", database=db)
    request_timings.queue.take(10**6)

    def take():
        return [summarize(server, spans, service="api", version="test", keep_trace_id=False)
                for server, spans in request_timings.queue.take(10**6)]

    yield take
    request_timings.queue.take(10**6)


def _app(url: str) -> FastAPI:
    app = FastAPI()
    app.add_middleware(RequestSpanMiddleware)

    @app.get("/v1/espn-twice")
    async def espn_twice():
        async with httpx.AsyncClient(event_hooks=phase_hooks()) as client:
            for _ in range(2):
                with timed("espn", "GET espn"):
                    (await client.get(url)).raise_for_status()
        return {}

    @app.get("/v1/espn-redirected")
    async def espn_redirected():
        seen: list[str] = []

        async def callers_own(name: str, info: dict) -> None:
            seen.append(name)

        async with httpx.AsyncClient(event_hooks=phase_hooks(), follow_redirects=True) as client:
            with timed("espn", "GET espn"):
                response = await client.get(url + "moved", extensions={"trace": callers_own})
                response.raise_for_status()
        return {"hops": len(response.history) + 1, "connects": seen.count("connection.connect_tcp.started")}

    @app.get("/v1/features-off-the-loop")
    async def features_off_the_loop():
        def call():
            with httpx.Client(event_hooks=sync_phase_hooks()) as client, timed("features", "POST features"):
                client.get(url).raise_for_status()

        await asyncio.to_thread(call)
        return {}

    @app.get("/v1/claude")
    async def claude():
        async with DefaultAsyncHttpxClient(event_hooks=phase_hooks()) as client:
            with timed("claude", "POST claude messages"):
                (await client.get(url)).raise_for_status()
        return {}

    return app


def _phases(row, bucket):
    return {key.split(".", 1)[1]: ms for key, ms in row["network"].items() if key.startswith(f"{bucket}.")}


@pytest.mark.unit
def test_a_new_connection_then_a_kept_alive_one(server, rows):
    assert TestClient(_app(server)).get("/v1/espn-twice").status_code == 200

    [row] = rows()
    assert row["calls"] == {"espn": 2}
    assert row["new_connections"] == {"espn": 1}
    # Plain HTTP: no TLS. Each phase's key is there even when it rounds to 0.0 ms.
    assert {"connect", "send", "reply", "receive"} <= set(_phases(row, "espn")) <= {
        "connect", "send", "reply", "receive", "other"}
    assert sum(_phases(row, "espn").values()) == pytest.approx(row["parts"]["espn"], abs=0.5)
    assert sum(row["parts"].values()) == pytest.approx(row["duration_ms"], abs=0.5)


@pytest.mark.unit
def test_a_redirect_times_each_hop_once(server, rows):
    # httpx runs the request hooks again for the next hop, on a request carrying the first hop's
    # extensions: the hook must wrap the caller's own callback again, not its own wrapper.
    answer = TestClient(_app(server)).get("/v1/espn-redirected").json()
    assert answer == {"hops": 2, "connects": 2}

    [row] = rows()
    assert row["calls"] == {"espn": 1}
    assert row["new_connections"] == {"espn": 2}
    assert sum(_phases(row, "espn").values()) == pytest.approx(row["parts"]["espn"], abs=0.5)


@pytest.mark.unit
def test_a_blocking_call_off_the_loop_keeps_the_requests_phases(server, rows):
    assert TestClient(_app(server)).get("/v1/features-off-the-loop").status_code == 200

    [row] = rows()
    assert row["calls"] == {"features": 1}
    assert row["new_connections"] == {"features": 1}
    assert {"connect", "reply"} <= set(_phases(row, "features"))


@pytest.mark.unit
def test_the_anthropic_sdks_client_reports_its_phases_too(server, rows):
    assert TestClient(_app(server)).get("/v1/claude").status_code == 200

    [row] = rows()
    assert row["new_connections"] == {"claude": 1}
    assert {"connect", "send", "reply", "receive"} <= set(_phases(row, "claude"))


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_call_outside_any_request_is_left_alone():
    request = httpx.Request("GET", "http://example.invalid/")
    [hook] = phase_hooks()["request"]
    await hook(request)
    assert "trace" not in request.extensions


@pytest.mark.unit
def test_every_phase_is_one_the_page_names():
    # The data dashboard's labels (lib/latency.ts PHASES) cover these, plus "shared".
    assert set(PHASES.values()) == {"connect", "tls", "send", "reply", "receive"}
