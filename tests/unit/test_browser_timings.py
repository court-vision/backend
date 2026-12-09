"""
services/browser_timings.py and POST /v1/timings/browser: what the frontend
sends back about each call, and what of it is kept. The endpoint is public, so
every check here is about a sender that can't be trusted.
"""

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.v1.public import timings
from core.rate_limit import limiter
from services import browser_timings

KEY = "00f1a2b3c4d5e6f7"


def _entry(**changes):
    entry = {"key": KEY, "setup_ms": 0, "transit_ms": 61.24, "queued_ms": 1.5, "protocol": "h2"}
    entry.update(changes)
    return entry


def _body(*entries) -> bytes:
    return json.dumps({"timings": list(entries)}).encode()


@pytest.mark.unit
def test_a_well_formed_entry_is_kept_rounded():
    assert browser_timings.parse(_body(_entry())) == [
        {"request_key": KEY, "setup_ms": 0.0, "transit_ms": 61.2, "queued_ms": 1.5, "protocol": "h2"},
    ]


@pytest.mark.unit
@pytest.mark.parametrize("changes", [
    {"key": "00F1A2B3C4D5E6F7"},  # not as the api writes it
    {"key": "00f1a2b3"},
    {"key": 12},
    {"transit_ms": -1},
    {"transit_ms": browser_timings.MAX_MS + 1},
    {"setup_ms": "12"},
    {"queued_ms": True},
    {"queued_ms": None},
    {"setup_ms": 10 ** 400},  # too large for a float: must not raise
])
def test_an_entry_with_a_bad_key_or_number_is_dropped(changes):
    assert browser_timings.parse(_body(_entry(**changes))) == []


@pytest.mark.unit
def test_a_huge_number_drops_only_its_own_entry():
    other = "11f1a2b3c4d5e6f7"
    rows = browser_timings.parse(_body(_entry(setup_ms=10 ** 400), _entry(key=other)))
    assert [row["request_key"] for row in rows] == [other]


@pytest.mark.unit
def test_an_odd_protocol_is_dropped_but_the_timing_kept():
    [row] = browser_timings.parse(_body(_entry(protocol="<script>")))
    assert row["protocol"] is None and row["transit_ms"] == 61.2


@pytest.mark.unit
@pytest.mark.parametrize("body", [
    b"", b"not json", b"[]", b'{"timings": {}}', b'{"timings": [1, "x"]}',
    pytest.param(b"[" * 15_000 + b"]" * 15_000, id="nested-past-the-decoders-depth"),  # under the size cap
])
def test_a_body_that_is_not_a_list_of_timings_keeps_nothing(body):
    assert browser_timings.parse(body) == []


@pytest.mark.unit
def test_a_beacon_keeps_one_timing_per_key_and_at_most_its_cap():
    entries = [_entry(key=f"{i:016x}") for i in range(browser_timings.MAX_ENTRIES + 20)]
    entries.insert(1, _entry(key=f"{0:016x}", transit_ms=999))

    rows = browser_timings.parse(_body(*entries))
    assert len(rows) == browser_timings.MAX_ENTRIES - 1  # the repeat took a place and was dropped
    assert rows[0]["transit_ms"] == 61.2


@pytest.mark.unit
def test_an_oversized_body_keeps_nothing():
    assert browser_timings.parse(b" " * (browser_timings.MAX_BYTES + 1) + _body(_entry())) == []


@pytest.fixture
def beacon(monkeypatch):
    saved = []

    async def store(rows):
        saved.extend(rows)
        return len(rows)

    monkeypatch.setattr(browser_timings, "store", store)
    app = FastAPI()
    app.state.limiter = limiter
    app.include_router(timings.router, prefix="/v1")
    return TestClient(app), saved


@pytest.mark.unit
def test_the_beacon_takes_plain_text_and_answers_no_content(beacon):
    client, saved = beacon
    response = client.post("/v1/timings/browser", content=_body(_entry(), _entry(key="x")),
                           headers={"Content-Type": "text/plain;charset=UTF-8"})

    assert response.status_code == 204
    assert [row["request_key"] for row in saved] == [KEY]


@pytest.mark.unit
def test_the_beacon_refuses_a_body_over_its_size_before_reading_it(beacon):
    client, saved = beacon
    response = client.post("/v1/timings/browser", content=b"x" * (browser_timings.MAX_BYTES + 1),
                           headers={"Content-Type": "text/plain"})

    assert response.status_code == 413 and saved == []


@pytest.mark.unit
def test_the_beacon_stops_reading_a_chunked_body_once_it_passes_the_size(beacon):
    client, saved = beacon

    def chunks():
        for _ in range(100):
            yield b"x" * 4096

    response = client.post("/v1/timings/browser", content=chunks(),
                           headers={"Content-Type": "text/plain"})

    assert response.status_code == 413 and saved == []
    assert "content-length" not in response.request.headers


@pytest.mark.unit
def test_the_beacon_is_left_out_of_the_public_docs(beacon):
    client, _ = beacon
    assert "/v1/timings/browser" not in client.get("/openapi.json").json()["paths"]
