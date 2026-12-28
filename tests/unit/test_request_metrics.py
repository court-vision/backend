"""services/request_metrics.py: a request through the app's middleware comes out as a point that says how long it took and
where the time went, and whoever asked counts once a day."""

import asyncio
from datetime import date

import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from metrics_client import recording

from core import tracing
from core.tracing import RequestSpanMiddleware, timed
from cv_core.correlation_middleware import RequestContextMiddleware
from db.base import db
from services import request_metrics, request_timings

pytestmark = pytest.mark.unit


def who_asks(request: Request) -> None:
    """Stands in for api/deps.get_db_user: it says who it is by the headers."""
    if user := request.headers.get("x-user"):
        request.state.user_id = int(user)
    if "x-guest" in request.headers:
        request.state.guest = True
    if "x-cv" in request.headers:
        request.state.cv_token_id = 3


def app() -> FastAPI:
    app = FastAPI(dependencies=[Depends(who_asks)])
    app.add_middleware(RequestContextMiddleware)     # as in the app: it ends a stream that broke as if it were whole
    app.add_middleware(RequestSpanMiddleware)

    @app.get("/v1/players/{player_id}")
    async def player(player_id: int):
        with timed("espn", "GET espn"):
            await asyncio.sleep(0.02)
        return {"id": player_id}

    @app.get("/v1/half")
    async def half():
        async def events():
            yield "data: 1\n\n"
            raise RuntimeError("halfway")
        return StreamingResponse(events(), media_type="text/event-stream")

    return app


@pytest.fixture
def ask():
    """Asks the app, and gives back the points that came of it. What was said about today starts empty."""
    tracing.init_tracing(request_timings.queue, service_name="api", version="test", database=db)
    request_timings.queue.take(10**6)
    request_metrics._said_on = None
    client = TestClient(app(), raise_server_exceptions=False)

    def asked(path: str, **headers: str) -> list[dict]:
        client.get(path, headers={name.replace("_", "-"): value for name, value in headers.items()})
        with recording() as points:
            for server, spans in request_timings.queue.take(10**6):
                request_metrics.measure(server, spans)
        return points

    yield asked
    request_timings.queue.take(10**6)


def test_a_request_says_how_long_it_took_and_where_the_time_went(ask):
    [point] = ask("/v1/players/7")
    assert (point["metric"], point["subject"], point["outcome"]) == ("api.request", "GET /v1/players/{player_id}", "ok")
    assert point["labels"] == {"status": "200"} and "why" not in point
    detail = point["detail"]
    assert detail["parts"]["espn"] >= 15 and detail["calls"] == {"espn": 1}
    assert sum(detail["parts"].values()) == pytest.approx(point["value"], abs=0.5)
    assert detail["wire"] == {} and len(detail["key"]) == 16 and "trace_id" not in detail


def test_an_answer_that_breaks_halfway_failed(ask):
    [point] = ask("/v1/half")
    assert (point["outcome"], point["why"], point["labels"]["status"]) == ("failed", "answered 500", "500")


def test_a_person_counts_once_a_day_and_once_for_each_desk(ask):
    first = ask("/v1/players/7", x_user="25", x_desk="week")
    assert [p["metric"] for p in first] == ["api.request", "person.seen", "desk.used"]
    request, person, desk = first
    assert request["labels"] == {"status": "200", "who": "user", "user": "25", "desk": "week"}
    assert (person["subject"], person["labels"]) == ("user", {"user": "25"})
    assert (desk["subject"], desk["labels"]) == ("week", {"user": "25"})

    assert [p["metric"] for p in ask("/v1/players/8", x_user="25", x_desk="week")] == ["api.request"]
    assert [p["subject"] for p in ask("/v1/players/8", x_user="25", x_desk="scout")][1:] == ["scout"]
    assert [p["subject"] for p in ask("/v1/players/8", x_user="26", x_desk="week")][1:] == ["user", "week"]

    # Another process of ours doesn't know, and says the same again: the same ids, which the proxy keeps once
    request_metrics._said_on = None
    again = ask("/v1/players/7", x_user="25", x_desk="week")
    assert [p["id"] for p in again[1:]] == [person["id"], desk["id"]] and again[0]["id"] != request["id"]


def test_the_next_day_counts_them_again(ask):
    assert len(ask("/v1/players/7", x_user="25")) == 2
    request_metrics._said_on = date(2026, 1, 1)
    assert len(ask("/v1/players/7", x_user="25")) == 2


def test_a_guest_and_the_command_line(ask):
    guest = ask("/v1/players/7", x_user="40", x_guest="1", x_desk="home")
    assert [p["subject"] for p in guest[1:]] == ["guest", "home guest"]      # the daily totals hold no label
    terminal = ask("/v1/players/7", x_user="25", x_cv="1", x_desk="week")
    assert [p["subject"] for p in terminal[1:]] == ["user", "cv"]


def test_only_a_desk_s_own_word_is_taken(ask):
    points = ask("/v1/players/7", x_user="25", x_desk="made-up")
    assert [p["metric"] for p in points] == ["api.request", "person.seen"] and "desk" not in points[0]["labels"]
    assert ask("/v1/players/7", x_desk="week")[0]["labels"] == {"status": "200"}    # nobody we know


def test_the_crawl_and_an_unknown_path_say_nothing(ask):
    assert ask("/v1/players/7", x_app_map_crawl="1", x_user="25") == [] and ask("/wp-login.php") == []


def test_it_is_measured_on_a_thread_of_its_own_while_the_service_runs():
    tracing.init_tracing(request_timings.queue, service_name="api", version="test", database=db)
    request_timings.queue.take(10**6)
    TestClient(app()).get("/v1/players/7")
    [(server, spans)] = request_timings.queue.take(10**6)
    with recording() as points:
        request_metrics.finished(server, spans)     # before the start and after the stop, nothing is kept
        assert points == []
        request_metrics.start()
        request_metrics.finished(server, spans)
        request_metrics.finished(server, [object()])    # a slip in here stays in here
        request_metrics.stop()
        assert [p["metric"] for p in points] == ["api.request"]
        request_metrics.finished(server, spans)
        assert len(points) == 1


def test_more_than_may_wait_are_let_go(monkeypatch):
    monkeypatch.setattr(request_metrics, "_room", request_metrics.threading.BoundedSemaphore(1))
    request_metrics._room.acquire()
    measured = []
    monkeypatch.setattr(request_metrics, "measure", lambda *a: measured.append(a))
    request_metrics.start()
    request_metrics.finished(object(), [])      # type: ignore[arg-type]
    request_metrics.stop()
    assert measured == []
