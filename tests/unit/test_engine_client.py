"""
The pricing engine asked in shadow on a price read (the "Pricing engine service" plan, step 2):
the nights the backend prices off the stored snapshot, compared with the engine's answer, one read
a minute, every outcome a row for the Latency tab. The engine's answers here are written by hand
in its wire format (the features repo's `engine/src/contract.rs`).
"""

import math
from collections import deque
from datetime import date, timedelta

import pytest
from pydantic import SecretStr

from core.settings import settings
from services import engine_client as ec
from services import live_price_service as service
from services import live_projection as live
from services import optimizer_client as oc
from services import optimizer_shadows
from services.scoring.models import StatLine
from services.scoring.resolver import ResolvedScoring

pytestmark = pytest.mark.unit

MON = date(2026, 12, 7)
REACH = MON + timedelta(days=service.REACH_DAYS)
RATES = {"pts": 0.5, "reb": 0.2, "ast": 0.1}
RUN = "6f1c0b4e-2a7d-4c55-9a51-0d1f2e3a4b5c"


def player(pid=1, team="SAS", timeline=None) -> live.LivePlayer:
    return live.LivePlayer(
        player_id=pid, name=f"P{pid}", espn_id=None, name_normalized=f"p{pid}", team=team,
        line=StatLine(pts=15.0, reb=6.0, min=30.0, gp=1.0), games=0.0,
        timeline=live.parse_timeline(timeline or [["2026-12-07", "2026-12-09", 2, 0.9, 30.0, 1.1],
                                                  ["2026-12-11", "2027-04-12", 50, 1.0, 32.0, 1.0]]),
        rates=RATES,
    )


def snapshot(*players, run_id=RUN) -> live.LiveSnapshot:
    return live.LiveSnapshot(as_of=MON, version="v", players={p.player_id: p for p in players}, run_id=run_id)


GAME_DAYS = {"SAS": (MON, MON + timedelta(days=2), MON + timedelta(days=4)), "OKC": (MON + timedelta(days=1),)}


def stats(**line):
    return {k: line.get(k, 0.0) for k in ec.STATS}


def answer(snap, players, as_of=MON, stored_run=RUN):
    """The engine's answer: its nights for each player, here the backend's own unless given."""
    out = []
    for pid, nights in players.items():
        p = snap.players[pid]
        if nights is None:
            nights = ec.python_nights(p, GAME_DAYS[p.team], REACH)
        out.append({"player_id": pid, "team": p.team, "nights": [{**n, "opponent": "OKC", "status": None}
                                                                 for n in nights], "window": {}})
    return {"state": {"version": 4, "as_of": as_of.isoformat(), "built_at": "2026-12-07T08:05:00",
                      "stored_run": stored_run}, "players": out}


class Inline:
    """An executor that runs the shadow call at once, on the caller's thread."""

    def submit(self, fn, *args):
        fn(*args)


@pytest.fixture
def shadow(monkeypatch):
    monkeypatch.setattr(settings, "features_token", SecretStr("t0ken"))
    monkeypatch.setattr(oc, "FEATURES_SERVER_ENDPOINT", "http://features.test:8080")
    monkeypatch.setattr(ec, "_executor", Inline())
    monkeypatch.setattr(ec, "_busy", False)
    monkeypatch.setattr(ec, "_last", -math.inf)
    monkeypatch.setattr(optimizer_shadows, "_rows", deque())
    return monkeypatch


def rows():
    return optimizer_shadows._take(100)


def ask(snap, ids=(1,), python_ms=2.0):
    ec.shadow_lines(snap, GAME_DAYS, MON, REACH, ids, python_ms)


def test_a_night_is_the_run_it_falls_in_with_his_rates_over_its_minutes():
    nights = ec.python_nights(player(), GAME_DAYS["SAS"], REACH)
    assert [n["date"] for n in nights] == ["2026-12-07", "2026-12-09", "2026-12-11"]
    first, _, later = nights
    assert (first["chance"], first["minutes"]) == (0.9, 30.0)
    assert first["line"] == stats(pts=0.5 * 30.0 * 1.1, reb=0.2 * 30.0, ast=0.1 * 30.0 * 1.1)
    assert (later["chance"], later["minutes"], later["line"]["pts"]) == (1.0, 32.0, 0.5 * 32.0)
    assert ec.python_nights(player(), GAME_DAYS["SAS"], MON) == [first]          # through the reach only


def test_the_same_nights_are_a_same_row(shadow):
    snap = snapshot(player(1), player(2, team="OKC"))
    sent = []
    shadow.setattr(ec, "request_lines", lambda payload: sent.append(payload) or answer(snap, {1: None, 2: None}))
    ask(snap, ids={2, 1, 77})
    assert sent == [{"players": [1, 2], "start": "2026-12-07", "end": REACH.isoformat()}]
    [row] = rows()
    assert (row["endpoint"], row["outcome"], row["fields"], row["python_ms"]) == ("engine_lines", "same", [], 2.0)
    assert row["detail"]["nights"] == 4 and row["detail"]["mismatched"] == 0 and row["detail"]["max_diff"] == 0.0
    assert row["detail"]["run_id"] == RUN and row["context"] == {"today": "2026-12-07"}


def test_a_written_engine_night_reads_the_same():
    """The wire format, by hand: 0.5 a minute over 30 minutes at 1.1 of his usual usage."""
    night = {"date": "2026-12-07", "opponent": "OKC", "status": None, "chance": 0.9, "minutes": 30.0,
             "line": stats(pts=16.5, reb=6.0, ast=3.3000000000000003), "expected_line": stats()}
    ours = ec.python_nights(player(), GAME_DAYS["SAS"][:1], REACH)
    assert ec.compare_player(ours, "SAS", {"player_id": 1, "team": "SAS", "nights": [night]}) == ([], 0.0)


def test_a_different_chance_or_line_is_a_mismatch_named(shadow):
    snap = snapshot(player(1), player(2, team="OKC"))
    theirs = ec.python_nights(snap.players[1], GAME_DAYS["SAS"], REACH)
    theirs[1] = {**theirs[1], "chance": 0.5, "line": {**theirs[1]["line"], "reb": 99.0}}
    shadow.setattr(ec, "request_lines", lambda payload: answer(snap, {1: theirs, 2: None}))
    ask(snap, ids=[1, 2])
    [row] = rows()
    assert (row["outcome"], row["fields"]) == ("mismatch", ["chance", "line"])
    assert row["detail"]["mismatched"] == 1 and row["detail"]["examples"] == ["1: chance, line"]


def test_missing_nights_a_moved_team_or_a_player_left_out_differ():
    ours = ec.python_nights(player(), GAME_DAYS["SAS"], REACH)
    assert ec.compare_player(ours, "SAS", {"team": "SAS", "nights": ours[:2]})[0] == ["nights"]
    assert ec.compare_player(ours, "SAS", {"team": "OKC", "nights": ours}) == (["team"], 0.0)
    assert ec.compare_player(ours, "SAS", {"player_id": 1, "absent": "no projection"})[0] == ["absent"]
    nan = [{**n, "chance": float("nan")} for n in ours]
    assert ec.compare_player(ours, "SAS", {"team": "SAS", "nights": nan}) == (["chance"], math.inf)
    within = [{**n, "chance": n["chance"] + 1e-12} for n in ours]
    assert ec.compare_player(ours, "SAS", {"team": "SAS", "nights": within})[0] == []


def test_an_answer_from_another_morning_is_skipped(shadow):
    snap = snapshot(player(1))
    shadow.setattr(ec, "request_lines", lambda payload: answer(snap, {1: None}, stored_run="another-run"))
    ask(snap)
    shadow.setattr(ec, "_last", -math.inf)
    shadow.setattr(ec, "request_lines", lambda payload: answer(snap, {1: None}, as_of=MON - timedelta(days=1)))
    ask(snap)
    first, second = rows()
    assert (first["outcome"], first["detail"]["reason"], first["detail"]["engine_run"]) == \
        ("skipped", "another morning", "another-run")
    assert (second["outcome"], second["detail"]["engine_as_of"]) == ("skipped", "2026-12-06")


def test_one_read_a_minute_is_asked_and_a_failure_frees_the_next(shadow):
    snap = snapshot(player(1))
    sent = []

    def down(payload):
        sent.append(payload)
        raise RuntimeError("503 the engine is off")

    shadow.setattr(ec, "request_lines", down)
    ask(snap)
    ask(snap)                                              # within the minute: not asked
    assert len(sent) == 1
    [row] = rows()
    assert (row["outcome"], row["error"]) == ("failed", "RuntimeError")
    assert ec._busy is False
    shadow.setattr(ec, "_last", -math.inf)
    ask(snap)
    assert len(sent) == 2


def test_without_the_token_or_anyone_priced_nothing_is_asked(shadow):
    snap = snapshot(player(1))
    shadow.setattr(ec, "request_lines", lambda payload: pytest.fail("the engine was asked"))
    ask(snap, ids=[77])
    shadow.setattr(settings, "features_token", None)
    ask(snap)
    assert rows() == []


def test_a_price_read_asks_the_engine_and_its_answer_changes_nothing(shadow, live_prices):
    p = player(1)
    live_prices([p], {"SAS": GAME_DAYS["SAS"]}, as_of=MON)
    asked = []

    def engine(payload):
        asked.append(payload)
        snap = snapshot(p, run_id=None)
        return answer(snap, {1: [{**n, "chance": 0.0} for n in ec.python_nights(p, GAME_DAYS["SAS"], REACH)]})

    shadow.setattr(ec, "request_lines", engine)
    points = ResolvedScoring("points", None, True, {"pts": 1.0, "reb": 1.0})
    found = service.prices(points, [1], today=MON)
    assert asked and asked[0]["players"] == [1]
    assert found.get(1).on(MON) == round(0.9 * (0.5 * 30.0 * 1.1 + 0.2 * 30.0), 2)   # the backend's own
    [row] = rows()
    assert (row["outcome"], row["fields"]) == ("mismatch", ["chance"])
