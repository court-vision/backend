"""
schemas/timings.py and POST /v1/timings/browser: what the frontend sends back
about each call, and what of it is kept. The endpoint is public, so every check
here is about a sender that can't be trusted.
"""

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from metrics_client import recording

from api.v1.public import timings
from core.beacon import MAX_BYTES
from core.rate_limit import limiter
from core.request_timing import key_of
from schemas.timings import MAX_ENTRIES, MAX_MS, BrowserTimings
from services import browser_timings

KEY = key_of(0x00F1A2B3C4D5E6F7)


def _entry(**changes):
    entry = {"key": KEY, "setup_ms": 0, "transit_ms": 61.24, "queued_ms": 1.5, "protocol": "h2"}
    entry.update(changes)
    return entry


def _body(*entries) -> bytes:
    return json.dumps({"timings": list(entries)}).encode()


def _kept(body: bytes) -> list[dict]:
    return [timing.model_dump() for timing in BrowserTimings.model_validate(body).timings]


@pytest.mark.unit
def test_a_well_formed_entry_is_kept_rounded():
    assert _kept(_body(_entry())) == [
        {"key": KEY, "setup_ms": 0.0, "transit_ms": 61.2, "queued_ms": 1.5, "protocol": "h2"},
    ]


@pytest.mark.unit
@pytest.mark.parametrize("changes", [
    {"key": "00F1A2B3C4D5E6F7"},  # not as the api writes it
    {"key": "00f1a2b3"},
    {"key": 12},
    {"transit_ms": -1},
    {"transit_ms": MAX_MS + 1},
    {"setup_ms": "12"},
    {"queued_ms": True},
    {"queued_ms": None},
    {"setup_ms": 10 ** 400},  # too large for a float: must not raise
])
def test_an_entry_with_a_bad_key_or_number_is_dropped(changes):
    assert _kept(_body(_entry(**changes))) == []


@pytest.mark.unit
def test_a_huge_number_drops_only_its_own_entry():
    other = "11f1a2b3c4d5e6f7"
    rows = _kept(_body(_entry(setup_ms=10 ** 400), _entry(key=other)))
    assert [row["key"] for row in rows] == [other]


@pytest.mark.unit
def test_an_odd_protocol_is_dropped_but_the_timing_kept():
    [row] = _kept(_body(_entry(protocol="<script>")))
    assert row["protocol"] is None and row["transit_ms"] == 61.2


@pytest.mark.unit
@pytest.mark.parametrize("body", [
    b"", b"not json", b"[]", b'{"timings": {}}', b'{"timings": [1, "x"]}',
    pytest.param(b"[" * 15_000 + b"]" * 15_000, id="nested-past-the-decoders-depth"),  # under the size cap
])
def test_a_body_that_is_not_a_list_of_timings_keeps_nothing(body):
    assert _kept(body) == []


@pytest.mark.unit
def test_a_beacon_keeps_at_most_its_cap():
    rows = _kept(_body(*(_entry(key=f"{i:016x}") for i in range(MAX_ENTRIES + 20))))
    assert [row["key"] for row in rows] == [f"{i:016x}" for i in range(MAX_ENTRIES)]


@pytest.fixture
def beacon(monkeypatch):
    saved = []

    async def store(sent):
        saved.extend(timing.key for timing in sent)

    monkeypatch.setattr(browser_timings, "store", store)
    app = FastAPI()
    app.state.limiter = limiter
    app.include_router(timings.router, prefix="/v1")
    return TestClient(app), saved


@pytest.mark.unit
def test_the_beacon_takes_plain_text_and_answers_no_content(beacon):
    client, saved = beacon
    with recording() as points:
        for _ in range(2):
            response = client.post("/v1/timings/browser", content=_body(_entry(), _entry(key="x")),
                                   headers={"Content-Type": "text/plain;charset=UTF-8"})
            assert response.status_code == 204

    assert saved == [KEY, KEY]
    assert (points[0]["metric"], points[0]["value"], points[0]["labels"]) == ("browser.trip", 61.2, {"protocol": "h2"})
    assert points[0]["detail"] == {"key": KEY, "setup": 0.0, "queued": 1.5}
    assert points[0]["id"] == points[1]["id"]   # sent twice, kept once


@pytest.mark.unit
def test_a_key_that_somebody_made_up_is_dropped(beacon):
    client, saved = beacon
    with recording() as points:
        client.post("/v1/timings/browser", content=_body(_entry(key=f"{int(KEY, 16) ^ 1:016x}"), _entry()),
                    headers={"Content-Type": "text/plain;charset=UTF-8"})
    assert saved == [KEY] and [point["detail"]["key"] for point in points] == [KEY]


@pytest.mark.unit
def test_the_beacon_refuses_a_body_over_its_size_before_reading_it(beacon):
    client, saved = beacon
    response = client.post("/v1/timings/browser", content=b"x" * (MAX_BYTES + 1),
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
@pytest.mark.parametrize("label", ["text/plain;charset=UTF-8", "application/json"])
@pytest.mark.parametrize("body", [b"", b"not json", b"\xff", b"\xff\xfe", _body(), _body(_entry(key="x"))])
def test_a_beacon_with_nothing_to_keep_is_answered_like_any_other(beacon, body, label):
    client, saved = beacon
    response = client.post("/v1/timings/browser", content=body, headers={"Content-Type": label})

    assert response.status_code == 204 and saved == []


@pytest.mark.unit
def test_the_page_types_its_beacon_by_the_document(beacon):
    client, _ = beacon
    doc = client.get("/openapi.json").json()
    takes = doc["paths"]["/v1/timings/browser"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    entry = doc["components"]["schemas"]["BrowserTiming"]
    assert takes == {"$ref": "#/components/schemas/BrowserTimings"}
    assert entry["required"] == ["key", "setup_ms", "transit_ms", "queued_ms", "protocol"]
