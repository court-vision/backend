"""services/leagues/league_reader.py: a page's league from our own copy, only while it is as ESPN has it now."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from core import guests
from cv_core.db.league_copy import Check, Copy
from services.leagues import league_open, league_reader

pytestmark = [pytest.mark.unit]

JAMES, SOMEBODY_ELSE = 11, 36
TODAY = 70
OURS, THEIRS = 1, 2         # teams of the league


def a_team(league_id: int = 7, provider: str = "espn", season: int = 2027):
    return SimpleNamespace(user_id=JAMES, team_id=21,
                           league=SimpleNamespace(id=league_id, provider=provider, season=season))


def entries(slots: dict[int, int]):
    """A roster as ESPN gives it: {player: slot}."""
    return {"entries": [{"playerId": player, "lineupSlotId": slot, "playerPoolEntry": {"player": {"id": player}}}
                        for player, slot in slots.items()]}


class Flows:
    """The league's flow and the copy it keeps, as the reader meets them: last looked at three seconds ago."""

    def __init__(self):
        self.look(ago=3)
        self.exists = True
        self.readers = frozenset({JAMES})
        self.moved_at = None            # when a move in it last began, or was last heard of
        self.days_at = None             # when its later days were last asked about
        self.opened, self.points, self.days_read = [], [], []

    def look(self, ago: float = 0.0):
        self.checked_at = datetime.now(timezone.utc) - timedelta(seconds=ago)

    def last_check(self, league_id):
        return (Check(self.checked_at, self.readers) if self.exists else None), self.days_at, self.moved_at

    def read(self, league_id, period=TODAY):
        if not self.exists:
            return None
        return Copy(4, self.checked_at, {"id": league_id, "scoringPeriodId": period, "teams": [
            {"id": OURS, "roster": entries({1: 0, 2: 12})}, {"id": THEIRS, "roster": entries({3: 0})}]},
                    [{"id": n} for n in range(100)], self.readers)

    def ahead(self, league_id, periods, team_id):
        self.days_read.append((periods, team_id))
        return {TODAY + 1: [{"id": OURS, "roster": entries({1: 12, 2: 0})}]}


@pytest.fixture
def flows(monkeypatch):
    it = Flows()

    async def direct(_name, fn, *args):
        return fn(*args)

    monkeypatch.setattr(league_reader, "run_db", direct)
    monkeypatch.setattr(league_reader, "_last_check", it.last_check)
    monkeypatch.setattr(league_reader.league_copy, "read", it.read)
    monkeypatch.setattr(league_reader.league_copy, "ahead", it.ahead)
    monkeypatch.setattr(league_open.settings, "espn_year", 2027)
    monkeypatch.setattr(league_open, "opened", lambda league: it.opened.append(league.id))
    for outcome in ("ok", "refused", "failed"):
        monkeypatch.setattr(league_reader.READ, outcome,
                            lambda why=None, outcome=outcome, **labels: it.points.append((outcome, why)))
    return it


def read(team=None):
    return asyncio.run(league_reader.read(team or a_team()))


def read_now() -> league_reader.LeagueNow:
    found = read()
    assert found is not None
    return found


def test_a_page_draws_an_open_league_from_the_copy(flows):
    """Even the first one that this process draws: the beat has looked."""
    found = read_now()

    assert (found.payload["id"], found.payload["scoringPeriodId"], found.mark) == (7, TODAY, "version 4, moved None")
    most_owned = found.most_owned(100)
    assert most_owned is not None and len(most_owned) == 100
    assert flows.opened == [7] and flows.points == [("ok", None)]               # it is still open, and that is said


@pytest.mark.parametrize("ago", [16, 9 * 60])
def test_the_first_page_after_a_while_reads_espn_itself_and_the_next_finds_the_copy(flows, ago):
    flows.look(ago=ago)
    assert read() is None
    assert flows.opened == [7] and flows.points == [("refused", league_reader.NOT_LOOKED)]      # so ESPN is asked meanwhile

    flows.look()
    assert read() is not None


@pytest.mark.parametrize("looked, drawn", [
    (2, True),          # it has been looked at since
    (3.5, False),       # it was by its own clock, which may be ahead of ours, and ESPN can trail a move for a moment
    (9, False),
])
def test_after_a_move_a_look_counts_only_when_it_began_a_moment_later(flows, looked, drawn):
    flows.look(ago=looked)
    flows.moved_at = datetime.now(timezone.utc) - timedelta(seconds=5)

    assert (read() is not None) == drawn and flows.opened == [7]
    assert flows.points == [("ok", None) if drawn else ("refused", league_reader.MOVED)]


def test_a_league_nobody_moved_in_is_drawn_from_the_copy_whatever_happens_in_others(flows):
    flows.look(ago=9)
    assert read() is not None


def test_a_move_that_begins_while_it_is_read_leaves_the_league_marked_as_from_before_it(flows):
    before = datetime.now(timezone.utc) - timedelta(minutes=5)
    flows.moved_at = before
    found = read_now()
    flows.moved_at = datetime.now(timezone.utc)
    assert found.mark == f"version 4, moved {before}"       # so nothing kept of it outlives this page


def test_a_league_without_a_copy_yet_is_read_from_espn(flows):
    flows.exists = False
    assert read() is None and flows.opened == [7] and flows.points == [("refused", league_reader.NOT_LOOKED)]


def test_everybody_in_a_league_whose_sign_in_reads_it_gets_the_copy(flows):
    flows.readers = frozenset({SOMEBODY_ELSE, JAMES})
    assert read() is not None


def test_a_league_that_ones_own_sign_in_does_not_read_is_asked_of_espn(flows):
    flows.readers = frozenset({SOMEBODY_ELSE})

    assert read() is None and flows.opened == [7]
    assert flows.points == [("refused", league_reader.NOT_THEIRS)]


def test_a_sign_in_that_stops_reading_the_league_while_the_page_does_is_not_shown_it(flows, monkeypatch):
    def another_look_meanwhile(name, fn, *args):
        if fn == flows.read:
            flows.readers = frozenset({SOMEBODY_ELSE})
        return run_db(name, fn, *args)

    run_db = league_reader.run_db
    monkeypatch.setattr(league_reader, "run_db", another_look_meanwhile)

    assert read() is None and flows.points == [("refused", league_reader.NOT_THEIRS)]


def slots(answer, team_id):
    """{player: slot} of a team in an answer about the league; None when it has no roster there."""
    roster = next(t for t in answer["teams"] if t["id"] == team_id).get("roster")
    return roster and {e["playerId"]: e["lineupSlotId"] for e in roster["entries"]}


def test_the_days_ahead_are_read_together_and_drawn_one_by_one(flows):
    found = read_now()

    async def days():
        league = await found.with_days([TODAY + 1, TODAY + 2], OURS)
        return [await league.day(TODAY + n, OURS) for n in range(3)]

    today, tomorrow, later = asyncio.run(days())

    assert flows.days_read == [([TODAY + 1, TODAY + 2], OURS)]
    assert today["scoringPeriodId"] == TODAY and slots(today, OURS) == {1: 0, 2: 12} and slots(today, THEIRS) == {3: 0}
    assert tomorrow["scoringPeriodId"] == TODAY + 1 and slots(tomorrow, OURS) == {1: 12, 2: 0}
    assert slots(tomorrow, THEIRS) is None          # nobody asked for theirs, and today's isn't passed off as it
    assert later is None                            # the copy can't tell it


def test_a_day_nobody_read_before_is_read_when_it_is_asked_for(flows):
    assert slots(asyncio.run(read_now().day(TODAY + 1, OURS)), OURS) == {1: 12, 2: 0}
    assert flows.days_read == [([TODAY + 1], OURS)]


@pytest.mark.parametrize("asked_ago, drawn", [
    (1, True),
    (300, False),       # from before the move, which the look at the league hasn't seen or hasn't told of
    (None, True),       # it has: tomorrow was read with it, and the copy says which days are still owed (league_copy.ahead)
])
def test_after_a_move_the_later_days_are_drawn_once_they_were_asked_about_too(flows, asked_ago, drawn):
    now = datetime.now(timezone.utc)
    flows.look(ago=2)
    flows.moved_at = now - timedelta(seconds=5)
    flows.days_at = asked_ago and now - timedelta(seconds=asked_ago)
    tomorrow = asyncio.run(read_now().day(TODAY + 1, OURS))
    assert (tomorrow is not None) == drawn


def test_days_that_cant_be_read_are_read_from_espn(flows, monkeypatch):
    def down(league_id, periods, team_id):
        raise ConnectionError("no database")

    monkeypatch.setattr(league_reader.league_copy, "ahead", down)
    assert asyncio.run(read_now().day(TODAY + 1, OURS)) is None


def test_a_league_without_the_day_s_rosters_is_read_from_espn(flows, monkeypatch):
    monkeypatch.setattr(league_reader.league_copy, "read", lambda league_id: None)

    assert read() is None and flows.points == [("failed", "no roster for the day")]


def test_nothing_the_copy_meets_reaches_the_page(flows, monkeypatch):
    def down(league_id):
        raise ConnectionError("no database")

    monkeypatch.setattr(league_reader, "_last_check", down)

    assert read() is None and flows.points == [("failed", "ConnectionError")]


def test_a_yahoo_league_last_season_s_and_a_guest_s_have_no_copy(flows, monkeypatch):
    nobody = SimpleNamespace(user_id=JAMES, team_id=21, league=None)
    assert [read(t) for t in (a_team(provider="yahoo"), a_team(season=2026), nobody)] == [None] * 3
    monkeypatch.setattr(guests, "asking", lambda: True)
    assert read() is None
    assert flows.opened == [] and flows.points == []


def test_the_copy_answers_for_fewer_free_agents_but_not_for_more(flows):
    found = read()
    assert [p["id"] for p in found.most_owned(3)] == [0, 1, 2] and found.most_owned(101) is None
