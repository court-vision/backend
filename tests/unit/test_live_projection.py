"""
Reading the live projection: a stored timeline as dated runs, a player's stored rates, and his
line on a night.

The data platform writes the rows (its `live_projection` pipeline); these are
the same shapes, built by hand. Valuing a draft pool on a morning's snapshot is the features
service's (Rust plan steps 5a and 5d: an in-season board prices from the pricing engine's state).
"""

from datetime import date, timedelta

import pytest

from services import live_projection as live
from services.scoring.models import StatLine

pytestmark = pytest.mark.unit

# `live_projection.kept` as the module defines it, before the suite's stub (conftest) replaces it
_KEPT = live.kept

MON = date(2026, 11, 16)


# ---- the timeline ---------------------------------------------------------------------


def test_a_timeline_is_read_as_dated_runs_and_a_bad_entry_is_left_out():
    runs = live.parse_timeline([
        ["2026-11-20", "2026-12-04", 7, 0.9, 33.1, 1.0],
        ["2026-11-16", "2026-11-18", 2, 0.0, 30.0, 1.0],
        ["not a day", "2026-12-10", 3, 0.5, 30.0, 1.0],
        ["2026-12-06", "2026-12-05", 1, 0.5, 30.0, 1.0],       # ends before it starts
        ["2026-12-06"],
    ])
    assert [(r.first, r.last, r.games, r.chance) for r in runs] == [
        (date(2026, 11, 16), date(2026, 11, 18), 2, 0.0),
        (date(2026, 11, 20), date(2026, 12, 4), 7, 0.9),
    ]
    assert live.parse_timeline(None) == () and live.parse_timeline({"not": "a list"}) == ()
    # A chance is a chance
    assert live.parse_timeline([["2026-11-16", "2026-11-16", 1, 1.4, 30, 1]])[0].chance == 1.0


def test_stored_rates_are_the_finite_numbers():
    """A rate that is not a number is left out, and so is one that reads as NaN or infinity:
    it would carry through every price built on it and fail the response that prints it."""
    assert live._rates({"pts": 0.61, "reb": "0.2", "ast": "NaN", "stl": float("inf"), "blk": "-inf",
                        "tov": None, "fg3m": "x"}) == {"pts": 0.61, "reb": 0.2}
    assert live._rates(None) == {} and live._rates([1, 2]) == {}


# ---- his line on a night (moved from the Python price reader's tests, step 7d) -----------------

RATES = {"pts": 0.5, "reb": 0.2, "ast": 0.1, "min": 99.0, "unknown": 3.0}


def player(timeline, *, pid=1, team="DEN", rates=RATES, line=None, espn_id=9001) -> live.LivePlayer:
    return live.LivePlayer(
        player_id=pid, name=f"P{pid}", espn_id=espn_id, name_normalized=f"p{pid}", team=team,
        line=line or StatLine(pts=15.0, reb=6.0, min=30.0, gp=1.0), games=0.0,
        timeline=live.parse_timeline(timeline), rates=rates,
    )


def test_a_run_carries_its_minutes_and_usage_and_an_old_timeline_reads_without_them():
    full, short, odd = live.parse_timeline([
        ["2026-11-16", "2026-11-18", 2, 0.9, 33.1, 1.08],
        ["2026-11-20", "2026-11-22", 2, 0.5],                       # stored before either was read
        ["2026-11-24", "2026-11-26", 2, 0.5, "many", -1],
    ])
    assert (full.minutes, full.usage) == (33.1, 1.08)
    assert (short.minutes, short.usage) == (None, 1.0)
    assert (odd.minutes, odd.usage) == (None, 1.0)


def test_his_line_in_a_run_is_his_rates_over_its_minutes_with_the_ball_stats_scaled_by_usage():
    p = player([["2026-11-16", "2026-11-18", 2, 1.0, 30.0, 1.2]])
    line = live.run_line(p, p.timeline[0])
    assert line.pts == pytest.approx(0.5 * 30.0 * 1.2)             # follows his share of the offense
    assert line.ast == pytest.approx(0.1 * 30.0 * 1.2)
    assert line.reb == pytest.approx(0.2 * 30.0)                   # follows his minutes alone
    assert (line.min, line.gp) == (30.0, 1.0)                      # the run's minutes, never a stored rate


def test_without_rates_or_minutes_his_season_line_stands_in():
    no_rates = player([["2026-11-16", "2026-11-18", 2, 1.0, 30.0, 1.2]], rates={})
    no_minutes = player([["2026-11-16", "2026-11-18", 2, 1.0]])
    assert live.run_line(no_rates, no_rates.timeline[0]) is no_rates.line
    assert live.run_line(no_minutes, no_minutes.timeline[0]) is no_minutes.line
    assert live.run_line(no_rates, None) is no_rates.line


def test_a_day_takes_the_run_it_falls_in_and_the_nearest_earlier_one_when_none_covers_it():
    p = player([["2026-11-16", "2026-11-18", 2, 1.0, 36.0, 1.0], ["2026-11-22", "2026-11-30", 4, 1.0, 24.0, 1.0]])
    assert live.line_on(p, MON).min == 36.0
    assert live.line_on(p, MON + timedelta(days=4)).min == 36.0    # between the runs: the earlier one
    assert live.line_on(p, MON + timedelta(days=6)).min == 24.0
    assert live.line_on(p, MON - timedelta(days=3)).min == 36.0    # before any: the first
    assert live.run_on((), MON) is None


def test_a_kept_snapshot_is_read_once(monkeypatch):
    reads = []
    monkeypatch.setattr(live, "kept", _KEPT)      # the suite stubs it (conftest); this test reads it
    monkeypatch.setattr(live, "load", lambda season, day: reads.append(day) or "snapshot")
    live.forget()
    assert live.kept("2026-27", MON) == "snapshot" and live.kept("2026-27", MON) == "snapshot"
    assert live.kept("2026-27", MON + timedelta(days=1)) == "snapshot"
    assert reads == [MON, MON + timedelta(days=1)]
    live.forget()
