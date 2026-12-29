"""services/league_reader.py: a page's league from our own copy, only while it is as ESPN has it now."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from core import guests, inflight, shared_state
from cv_core.db.league_copy import Check, Copy
from services import league_open, league_reader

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
        self.read_as = JAMES
        self.held_for = timedelta(0)
        self.opened, self.points, self.days_read = [], [], []

    def look(self, ago: float = 0.0):
        self.checked_at = datetime.now(timezone.utc) - timedelta(seconds=ago)

    def last_check(self, league_id):
        return Check(self.checked_at, self.read_as) if self.exists else None

    def read(self, league_id, period=TODAY):
        if not self.exists:
            return None
        return Copy(4, self.checked_at, {"id": league_id, "scoringPeriodId": period, "teams": [
            {"id": OURS, "roster": entries({1: 0, 2: 12})}, {"id": THEIRS, "roster": entries({3: 0})}]},
                    [{"id": n} for n in range(100)], self.read_as)

    def ahead(self, league_id, periods, team_id):
        self.days_read.append((periods, team_id))
        return {TODAY + 1: [{"id": OURS, "roster": entries({1: 12, 2: 0})}]}


@pytest.fixture
def flows(monkeypatch):
    it = Flows()

    async def direct(_name, fn, *args):
        return fn(*args)

    monkeypatch.setattr(league_reader, "run_db", direct)
    monkeypatch.setattr(league_reader.league_copy, "last_check", it.last_check)
    monkeypatch.setattr(league_reader.league_copy, "read", it.read)
    monkeypatch.setattr(league_reader.league_copy, "ahead", it.ahead)
    monkeypatch.setattr(league_open.settings, "espn_year", 2027)
    monkeypatch.setattr(league_open, "opened", lambda league: it.opened.append(league.id))
    monkeypatch.setattr(league_open, "held_for", lambda league_id: it.held_for)
    for outcome in ("ok", "refused", "failed"):
        monkeypatch.setattr(league_reader.READ, outcome,
                            lambda why=None, outcome=outcome, **labels: it.points.append((outcome, why)))
    monkeypatch.setattr(inflight, "_learned_at", datetime.now(timezone.utc) - timedelta(hours=1))
    return it


def a_write(monkeypatch, ago: float):
    """The last write to a provider that this process knows of."""
    monkeypatch.setattr(inflight, "_learned_at", datetime.now(timezone.utc) - timedelta(seconds=ago))


def read(team=None):
    return asyncio.run(league_reader.read(team or a_team()))


def read_now() -> league_reader.LeagueNow:
    found = read()
    assert found is not None
    return found


def test_a_page_draws_an_open_league_from_the_copy(flows):
    """Even the first one that this process draws: the beat has looked."""
    found = read_now()

    assert (found.payload["id"], found.payload["scoringPeriodId"], found.version) == (7, TODAY, 4)
    most_owned = found.most_owned(100)
    assert most_owned is not None and len(most_owned) == 100 and found.epoch == inflight.write_epoch()
    assert flows.opened == [7] and flows.points == [("ok", None)]               # it is still open, and that is said


@pytest.mark.parametrize("ago", [16, 9 * 60])
def test_the_first_page_after_a_while_reads_espn_itself_and_the_next_finds_the_copy(flows, ago):
    flows.look(ago=ago)
    assert read() is None
    assert flows.opened == [7] and flows.points == [("refused", league_reader.NOT_LOOKED)]      # so ESPN is asked meanwhile

    flows.look()
    assert read() is not None


@pytest.mark.parametrize("looked, drawn", [
    (3, True),          # the beat has looked since
    (10.5, False),      # it did by its own clock, which may be ahead of ours
    (12, False),
])
def test_a_look_counts_only_when_it_began_after_the_last_write(flows, looked, drawn, monkeypatch):
    flows.look(ago=looked)
    a_write(monkeypatch, ago=11)

    assert (read() is not None) == drawn


def test_for_a_few_seconds_after_a_write_every_page_reads_espn_itself(flows, monkeypatch):
    """ESPN's answers can trail it, and a look that did would be kept for the pages after this one."""
    flows.look()
    a_write(monkeypatch, ago=9)

    assert read() is None
    assert flows.points == [("refused", league_reader.MOVED)] and flows.opened == [7]      # so the beat looks meanwhile


def test_a_move_sent_by_another_process_since_the_request_began_counts(flows, shared_redis, monkeypatch):
    """An answer of Dime's goes on for minutes, and it learned of the writes when it began."""
    asyncio.run(inflight.observe_shared_writes())
    a_write(monkeypatch, ago=300)
    flows.look(ago=5)
    assert read() is not None

    asyncio.run(shared_state.bump_counter(inflight.SHARED_WRITES))              # what the other one's write leaves
    assert read() is None and flows.points[-1] == ("refused", league_reader.MOVED)


def test_a_write_while_it_is_read_leaves_the_league_marked_as_from_before_it(flows, monkeypatch):
    kept = flows.read

    def a_write_meanwhile(league_id):
        inflight._bump_write_epoch()
        return kept(league_id)

    monkeypatch.setattr(league_reader.league_copy, "read", a_write_meanwhile)

    assert read().epoch != inflight.write_epoch()       # so nothing kept of it outlives this page


@pytest.mark.parametrize("held_for, looked, outcome", [
    (0, 9 * 60, "refused"),         # nobody had it open; or the copy is switched off, and no word of it is taken
    (10 * 60, 70, "refused"),       # ESPN didn't answer once: it is asked again after a minute
    (10 * 60, 4 * 60, "failed"),
    (60, 4 * 60, "refused"),        # it was opened a minute ago
])
def test_a_page_without_the_copy_is_its_fault_only_when_the_looks_at_an_open_league_have_stopped(
        flows, held_for, looked, outcome):
    flows.held_for = timedelta(seconds=held_for)
    flows.look(ago=looked)

    assert read() is None and [found for found, _ in flows.points] == [outcome]


def test_a_league_without_a_copy_yet_is_read_from_espn(flows):
    flows.exists = False
    assert read() is None and flows.opened == [7] and flows.points == [("refused", league_reader.NOT_LOOKED)]

    flows.held_for = timedelta(minutes=10)
    assert read() is None and flows.points[-1][0] == "failed"


def test_a_league_read_with_somebody_else_s_sign_in_is_read_from_espn_with_ones_own(flows):
    flows.read_as = SOMEBODY_ELSE

    assert read() is None and flows.opened == [7]
    assert flows.points == [("refused", league_reader.OTHERS)]


def test_a_copy_read_with_somebody_else_s_sign_in_while_the_page_reads_it_is_not_drawn(flows, monkeypatch):
    def another_look_meanwhile(name, fn, *args):
        if fn == flows.read:
            flows.read_as = SOMEBODY_ELSE
        return run_db(name, fn, *args)

    run_db = league_reader.run_db
    monkeypatch.setattr(league_reader, "run_db", another_look_meanwhile)

    assert read() is None and flows.points == [("refused", league_reader.OTHERS)]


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

    monkeypatch.setattr(league_reader.league_copy, "last_check", down)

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
