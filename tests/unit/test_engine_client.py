"""
The pricing engine beside the price reads (the "Pricing engine service" plan, steps 2 and 3).

- Step 2: the nights the backend prices, compared with the engine's answer, one read a minute,
  every outcome a row for the Latency tab; the first compared read of a morning sweeps every player.
- Step 3: whenever the engine answers on the stored snapshot's day or a later one, prices read
  its rows in place of the stored snapshot, matched or not (2026-12-11: the engine prices from what
  the tables hold now); behind it, or unreachable, the stored snapshot.

The engine's answers here are written by hand in its wire format (the features repo's
`engine/src/contract.rs` and `engine/src/snapshot.rs`).
"""

import math
from collections import deque
from dataclasses import replace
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


def state(version=4, as_of=MON, stored_run=RUN, basis="morning", matched=True):
    """The engine's state as its answers carry it (`StateRef`), on a morning built beside `stored_run`."""
    return {"version": version, "as_of": as_of.isoformat(), "built_at": "2026-12-07T08:05:00",
            "stored_run": stored_run, "basis": basis,
            "morning": {"version": 4, "as_of": as_of.isoformat(), "stored_run": stored_run, "matched": matched}}


def answer(snap, players, as_of=MON, stored_run=RUN, version=4, basis="morning"):
    """The engine's answer: its nights for each player, here the backend's own unless given."""
    out = []
    for pid, nights in players.items():
        p = snap.players[pid]
        if nights is None:
            nights = ec.python_nights(p, GAME_DAYS[p.team], REACH)
        out.append({"player_id": pid, "team": p.team, "nights": [{**n, "opponent": "OKC", "status": None}
                                                                 for n in nights], "window": {}})
    return {"state": state(version, as_of, stored_run, basis), "players": out}


def engine_row(p: live.LivePlayer, **line) -> dict:
    """His row as the engine serves it (`GET /v1/rows`): the stored row's columns, `raw` beside them."""
    stats_ = {k: line.get(k, float(getattr(p.line, k))) for k in StatLine.ROW_KEYS}
    timeline = [[r.first.isoformat(), r.last.isoformat(), r.games, r.chance, r.minutes, r.usage]
                for r in p.timeline]
    return {"player": p.player_id, "season": "2025-26", "source": "cv_live", "as_of_date": MON.isoformat(),
            **stats_, "projected_gp": round(p.games),
            "raw": {"version": "v", "games": p.games, "team": p.team, "rates": dict(p.rates),
                    "timeline": timeline, "parts": dict(p.parts), "prior": None}}


def rows_answer(*players, **at):
    return {"state": state(**at), "rows": [engine_row(p) if isinstance(p, live.LivePlayer) else p for p in players]}


class Inline:
    """An executor that runs the shadow call at once, on the caller's thread."""

    def submit(self, fn, *args):
        fn(*args)


@pytest.fixture
def shadow(monkeypatch):
    """The engine's address and token set; nothing asked of it until a test says what it answers."""
    monkeypatch.setattr(settings, "features_token", SecretStr("t0ken"))
    monkeypatch.setattr(oc, "FEATURES_SERVER_ENDPOINT", "http://features.test:8080")
    monkeypatch.setattr(ec, "_executor", Inline())
    monkeypatch.setattr(ec, "_busy", False)
    monkeypatch.setattr(ec, "_last", -math.inf)
    monkeypatch.setattr(optimizer_shadows, "_rows", deque())
    monkeypatch.setattr(settings, "engine_prices", True)
    ec.forget()
    yield monkeypatch
    ec.forget()


def shadow_rows():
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
    [row] = shadow_rows()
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
    [row] = shadow_rows()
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
    first, second = shadow_rows()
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
    [row] = shadow_rows()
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
    assert shadow_rows() == []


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
    [row] = shadow_rows()
    assert (row["outcome"], row["fields"]) == ("mismatch", ["chance"])


# ------------------------------- step 3: what prices read ------------------------------- #


def engine_answers(shadow, state_=None, rows_=None):
    """The engine answers its state and its rows with these; returns the count of each asked."""
    asked = {"state": 0, "rows": 0}

    def get_state():
        asked["state"] += 1
        if isinstance(state_, Exception):
            raise state_
        return {"state": state_, "shadow": None, "problem": None}

    def get_rows():
        asked["rows"] += 1
        if isinstance(rows_, Exception):
            raise rows_
        return rows_

    shadow.setattr(ec, "request_state", get_state)
    shadow.setattr(ec, "request_rows", get_rows)
    return asked


def test_a_row_the_engine_serves_reads_as_the_stored_player_it_matched():
    stored = snapshot(player(1), player(2, team="OKC"))
    stranger = engine_row(player(99))
    found = ec.snapshot_of(rows_answer(*stored.players.values(), stranger, version=7), stored)
    assert found.players == stored.players                    # names from the stored row; 99 left out
    assert (found.as_of, found.run_id, found.engine_version) == (MON, RUN, 7)
    # the day turned before the next morning was stored: the rows read on the engine's day
    later = ec.snapshot_of(rows_answer(*stored.players.values(), version=8, as_of=MON + timedelta(days=1)), stored)
    assert (later.as_of, later.run_id, later.engine_version) == (MON + timedelta(days=1), RUN, 8)


@pytest.mark.parametrize("state_, why", [
    (None, "engine unreachable"),
    (state(as_of=MON - timedelta(days=1)), "an older day"),
    ({**state(), "as_of": None}, "no day"),
    (state(stored_run="a-rebuild"), None),                    # built beside another stored run
    (state(matched=False), None),                             # its build differed from the stored rows
    (state(as_of=MON + timedelta(days=1), basis="rerun"), None),   # the day turned before the morning was stored
    (state(), None),
    (state(version=9, basis="rerun"), None),
])
def test_prices_read_the_engine_unless_it_is_behind_the_stored_snapshot(state_, why):
    assert ec.why_not(state_, snapshot(player(1))) == why


def test_prices_read_the_engines_rows_reruns_included(shadow, live_prices):
    p = player(1)
    live_prices([p], {"SAS": GAME_DAYS["SAS"]}, as_of=MON)
    shadow.setattr(ec, "request_lines", lambda payload: {"state": {}, "players": []})
    stored = service.snapshot(MON)
    # the rerun moved his line: 20 points a game where the morning stored 15
    asked = engine_answers(shadow, state(version=8, basis="rerun", stored_run=None),
                           rows_answer(engine_row(p, pts=20.0), version=8, basis="rerun", stored_run=None))
    ec.forget()                                                # the look that found no engine
    assert stored.engine_version is None
    served = service.snapshot(MON)
    assert served.engine_version == 8 and served.players[1].line.pts == 20.0
    assert served.players[1].timeline == p.timeline and served.players[1].name == "P1"
    points = ResolvedScoring("points", None, True, {"pts": 1.0, "reb": 1.0})
    assert service.prices(points, [1], today=MON).get(1) is not None
    assert asked == {"state": 1, "rows": 1}                    # one look, the rows fetched once per state


def test_an_engine_behind_the_stored_snapshot_or_down_prices_from_the_stored_snapshot(shadow, live_prices):
    p = player(1)
    live_prices([p], {"SAS": GAME_DAYS["SAS"]}, as_of=MON)
    asked = engine_answers(shadow, state(as_of=MON - timedelta(days=1), stored_run=None), rows_answer(p))
    assert service.snapshot(MON).engine_version is None
    assert asked == {"state": 1, "rows": 0}
    ec.forget()
    asked = engine_answers(shadow, ConnectionError("down"), rows_answer(p))
    assert service.snapshot(MON).engine_version is None
    ec.forget()
    asked = engine_answers(shadow, state(stored_run=None), RuntimeError("500"))
    assert service.snapshot(MON).engine_version is None and asked == {"state": 1, "rows": 1}
    ec.forget()
    shadow.setattr(settings, "engine_prices", False)           # the off switch: the engine not even looked at
    asked = engine_answers(shadow, state(stored_run=None), rows_answer(p))
    assert service.snapshot(MON).engine_version is None and asked == {"state": 0, "rows": 0}


def test_a_new_engine_state_fetches_its_rows_once(shadow):
    stored = snapshot(player(1))
    asked = engine_answers(shadow, state(version=4), rows_answer(player(1), version=4))
    assert ec.served(stored).engine_version == 4
    assert ec.served(stored).engine_version == 4               # within the look: nothing asked
    shadow.setattr(ec, "STATE_SECONDS", 0.0)
    assert ec.served(stored).engine_version == 4               # looked again: the same state, rows kept
    assert asked == {"state": 2, "rows": 1}
    asked = engine_answers(shadow, state(version=5, basis="rerun"),
                           rows_answer(player(1), version=5, basis="rerun"))
    assert ec.served(stored).engine_version == 5 and asked == {"state": 1, "rows": 1}
    # rows answered from a state that may not be read (behind the stored snapshot)
    asked = engine_answers(shadow, state(version=6), rows_answer(player(1), version=6, as_of=MON - timedelta(days=1)))
    assert ec.served(stored) is stored


# ------------------------------- the sweep and what is skipped ------------------------------- #


def test_the_first_compared_read_of_a_morning_sweeps_every_player(shadow):
    snap = snapshot(player(1), player(2, team="OKC"), player(3, team=None))
    sent = []
    shadow.setattr(ec, "request_lines", lambda payload: sent.append(payload["players"])
                   or answer(snap, {1: None, 2: None}))
    ask(snap, ids=[1])
    shadow.setattr(ec, "_last", -math.inf)
    ask(snap, ids=[1])
    assert sent == [[1, 2], [1]]                                # every player with a team, then the read's own
    first, second = shadow_rows()
    assert (first["detail"]["sweep"], second["detail"]["sweep"]) == (True, False)


def test_a_rerun_beside_the_stored_snapshot_or_another_engine_state_is_skipped(shadow):
    stored = snapshot(player(1))
    shadow.setattr(ec, "request_lines", lambda payload: answer(stored, {1: None}, version=5, basis="rerun"))
    ask(stored)
    served = live.LiveSnapshot(as_of=MON, version="v", players=stored.players, run_id=RUN, engine_version=4)
    shadow.setattr(ec, "_last", -math.inf)
    ask(served)
    shadow.setattr(ec, "_last", -math.inf)
    shadow.setattr(ec, "request_lines", lambda payload: answer(stored, {1: None}, version=4, basis="rerun"))
    ask(served)
    first, second, third = shadow_rows()
    assert (first["outcome"], first["detail"]["reason"]) == ("skipped", "a rerun beside the stored snapshot")
    assert (second["outcome"], second["detail"]["reason"]) == ("skipped", "another engine state")
    assert (third["outcome"], third["detail"]["served"]) == ("same", 4)


def test_rows_served_from_the_engine_are_compared_whatever_morning_it_was_built_beside(shadow):
    stored = snapshot(player(1))
    served = live.LiveSnapshot(as_of=MON, version="v", players=stored.players, run_id=RUN, engine_version=4)
    shadow.setattr(ec, "request_lines", lambda payload: answer(stored, {1: None}, version=4, basis="rerun",
                                                               stored_run="a-newer-run"))
    ask(served)
    [row] = shadow_rows()
    assert (row["outcome"], row["detail"]["engine_run"]) == ("same", "a-newer-run")


def test_a_failed_rows_read_is_not_tried_again_for_a_while(shadow):
    stored = snapshot(player(1))
    asked = engine_answers(shadow, state(), TimeoutError("rows took too long"))
    assert ec.served(stored) is stored
    assert ec.served(stored) is stored                         # within the wait: straight to the stored
    assert asked == {"state": 1, "rows": 1}
    shadow.setattr(ec, "ROWS_RETRY_SECONDS", 0.0)
    ec.forget()
    asked = engine_answers(shadow, state(), TimeoutError("rows took too long"))
    ec.served(stored)
    asked_after = engine_answers(shadow, state(), rows_answer(player(1)))
    assert ec.served(stored).engine_version == 4               # tried again once the wait is over
    assert asked == {"state": 1, "rows": 1} and asked_after == {"state": 0, "rows": 1}


def test_while_one_read_asks_the_engine_the_others_answer_from_what_is_kept(shadow):
    stored = snapshot(player(1))
    asked = engine_answers(shadow, state(), rows_answer(player(1)))
    with ec._refresh_lock:                                     # another read is asking
        assert ec.served(stored) is stored
    assert asked == {"state": 0, "rows": 0}
    assert ec.served(stored).engine_version == 4
    shadow.setattr(ec, "STATE_SECONDS", 0.0)                   # the look has run out ...
    with ec._refresh_lock:                                     # ... and another read is renewing it
        assert ec.served(stored).engine_version == 4
    assert asked == {"state": 1, "rows": 1}


def test_rows_from_a_newer_state_than_the_look_are_kept_once(shadow):
    stored = snapshot(player(1))
    # a rerun lands between the look (version 4) and the rows (version 5)
    asked = engine_answers(shadow, state(version=4), rows_answer(player(1), version=5, basis="rerun"))
    assert ec.served(stored).engine_version == 5
    assert ec.served(stored).engine_version == 5
    assert asked == {"state": 1, "rows": 1}


def test_rows_kept_beside_one_stored_morning_are_not_served_beside_the_next(shadow):
    # Neither stored morning has a run id, and the engine's state does not move between them.
    tue = MON + timedelta(days=1)
    monday = snapshot(player(1), run_id=None)
    tuesday = replace(monday, as_of=tue, players={1: player(1), 2: player(2, team="OKC")})
    asked = engine_answers(shadow, state(version=8, as_of=tue, stored_run=None),
                           rows_answer(player(1), player(2, team="OKC"), version=8, as_of=tue, stored_run=None))
    ec.forget()
    first = ec.served(monday)
    assert first.engine_version == 8 and set(first.players) == {1}
    # Tuesday's morning lands: the rows kept beside Monday's (its players only) are read again
    second = ec.served(tuesday)
    assert second.engine_version == 8 and set(second.players) == {1, 2}
    assert asked["rows"] == 2
    ec.forget()
