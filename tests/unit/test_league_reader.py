"""services/league_reader.py: a page's league from our own copy, only while it is as ESPN has it now."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from core import guests, inflight
from cv_core.db.league_copy import Check, Copy
from schemas.flows import LEAGUE_REFRESH, RefreshLeague, Told
from services import flows_client, league_open, league_reader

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
    """The league's flow and the copy it keeps, as the reader meets them. `answers` = False: no look comes."""

    def __init__(self):
        self.checked_at = datetime.now(timezone.utc) - timedelta(minutes=9)
        self.exists = self.answers = self.espn_answers = self.served = True
        self.under_way = None           # when a look began that is stored while the page waits
        self.read_as = JAMES
        self.asked, self.opened, self.points, self.days_read = [], [], [], []

    def look(self, ago: float = 0.0):
        self.checked_at = datetime.now(timezone.utc) - timedelta(seconds=ago)

    async def ask(self, command, key, message, *, seconds):
        self.asked.append((command, key, message))
        if not self.served:
            raise flows_client.NotServed()
        if self.under_way:
            self.checked_at = self.under_way
        if not self.answers:
            return None
        if self.espn_answers:
            self.exists = True
            self.look()
        return Told(due_at=datetime.now(timezone.utc))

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
    monkeypatch.setattr(league_reader.flows_client, "ask", it.ask)
    monkeypatch.setattr(league_open.settings, "espn_year", 2027)
    monkeypatch.setattr(league_open, "opened", lambda league: it.opened.append(league.id))
    for outcome in ("ok", "refused", "failed"):
        monkeypatch.setattr(league_reader.READ, outcome,
                            lambda why=None, outcome=outcome, **labels: it.points.append((outcome, why or labels["asked_by"])))
    monkeypatch.setattr(inflight, "_learned_at", datetime.now(timezone.utc) - timedelta(hours=1))
    league_reader.clear()
    yield it
    league_reader.clear()


def read(team=None):
    return asyncio.run(league_reader.read(team or a_team()))


def read_now() -> league_reader.LeagueNow:
    found = read()
    assert found is not None
    return found


def test_a_page_has_espn_asked_and_draws_what_the_copy_says_then(flows):
    before = datetime.now(timezone.utc)

    found = read()

    [(command, key, message)] = flows.asked
    assert (command, key) == (LEAGUE_REFRESH, 7) and before <= message.asked_at <= found.checked_at
    assert message.until == message.asked_at + league_open.OPEN_FOR             # and it counts as open
    assert (found.payload["id"], found.payload["scoringPeriodId"]) == (7, TODAY) and found.version == 4 and len(found.most_owned(100)) == 100
    assert found.epoch == inflight.write_epoch() and flows.points == [("ok", "the page")]


def test_while_the_league_is_open_no_page_waits_for_a_look(flows):
    """Not even the first one that this process draws: the beat has looked."""
    flows.look(ago=9)

    assert read() is not None and flows.asked == []
    assert flows.opened == [7] and flows.points == [("ok", "the beat")]         # it is still open, and that is said


def test_a_check_too_long_ago_is_asked_for_again(flows):
    flows.look(ago=16)

    assert read() is not None and len(flows.asked) == 1


@pytest.mark.parametrize("wrote, asked", [
    (5, 0),         # the beat has looked since
    (3.5, 1),       # it did by its own clock, which may be ahead of ours
    (1, 1),
])
def test_a_look_counts_only_when_it_began_after_the_last_write(flows, wrote, asked, monkeypatch):
    flows.look(ago=3)
    monkeypatch.setattr(inflight, "_learned_at", datetime.now(timezone.utc) - timedelta(seconds=wrote))

    found = read()

    assert len(flows.asked) == asked and found.epoch == inflight.write_epoch()


def test_a_write_while_it_is_read_leaves_the_league_marked_as_from_before_it(flows, monkeypatch):
    kept = flows.read

    def a_write_meanwhile(league_id):
        inflight._bump_write_epoch()
        return kept(league_id)

    monkeypatch.setattr(league_reader.league_copy, "read", a_write_meanwhile)

    assert read().epoch != inflight.write_epoch()       # so nothing kept of it outlives this page


def test_with_no_look_the_page_reads_espn_and_the_next_ones_dont_wait_for_one(flows):
    flows.answers = False

    assert read() is None and read() is None

    assert len(flows.asked) == 1 and flows.opened == [7, 7]
    assert flows.points == [("failed", "no look came")] * 2
    flows.answers = True
    assert read(a_team(8)) is not None                  # another league's page still waits for its own


def test_when_espn_gives_no_answer_the_copy_isnt_passed_off_as_new(flows):
    flows.espn_answers = False

    assert read() is None and flows.points == [("refused", league_reader.NO_ANSWER)]


def test_a_look_that_was_under_way_when_the_page_asked_isnt_taken_for_its_own(flows):
    """It may have asked ESPN before the user's own move. Then the page's look gets no answer: the copy is newer than
    the page found it, and still not new enough."""
    inflight._bump_write_epoch()
    flows.under_way, flows.espn_answers = datetime.now(timezone.utc) - timedelta(milliseconds=200), False

    assert read() is None and flows.points == [("failed", "the look was older than the page")]
    assert read() is None and len(flows.asked) == 2         # nor does it stand for the next page

    flows.espn_answers = True
    assert read() is not None


def test_a_copy_that_is_switched_off_is_no_failure(flows):
    flows.served = False

    assert read() is None and read() is None

    assert len(flows.asked) == 1 and flows.points == [("refused", league_reader.OFF)] * 2


def test_a_league_without_a_copy_yet_gets_one_from_the_first_look(flows):
    flows.exists = False
    assert read().payload["id"] == 7

    flows.exists = flows.espn_answers = False
    inflight._bump_write_epoch()
    assert read() is None


def test_a_league_read_with_somebody_else_s_sign_in_is_read_from_espn_with_ones_own(flows):
    flows.read_as = SOMEBODY_ELSE

    assert read() is None and flows.asked == [] and flows.opened == [7]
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


def test_a_desk_that_shows_its_own_move_reads_espn_for_a_few_seconds_after_it(flows, monkeypatch):
    flows.look()
    monkeypatch.setattr(inflight, "_learned_at", datetime.now(timezone.utc) - timedelta(seconds=8))

    assert asyncio.run(league_reader.read(a_team(), unless_just_moved=True)) is None
    assert flows.points == [("refused", league_reader.MOVED)] and flows.asked == []
    assert read() is not None                                       # the other pages have their own rule

    monkeypatch.setattr(inflight, "_learned_at", datetime.now(timezone.utc) - timedelta(seconds=11))
    assert asyncio.run(league_reader.read(a_team(), unless_just_moved=True)) is not None


def test_the_look_a_page_waited_for_after_a_write_stands_for_the_next_page_too(flows, monkeypatch):
    """By the clocks alone it wouldn't yet: they may be a second apart."""
    monkeypatch.setattr(inflight, "_learned_at", datetime.now(timezone.utc))

    assert read() is not None and read() is not None and len(flows.asked) == 1

    monkeypatch.setattr(inflight, "_learned_at", datetime.now(timezone.utc))        # another write
    assert read() is not None and len(flows.asked) == 2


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
    assert flows.asked == [] and flows.points == []


def test_the_copy_answers_for_fewer_free_agents_but_not_for_more(flows):
    found = read()
    assert [p["id"] for p in found.most_owned(3)] == [0, 1, 2] and found.most_owned(101) is None


# ------------------------------- flows_client.ask ------------------------------- #


def an_ask(monkeypatch, *answers, url="http://restate:8080"):
    """What `ask` returns with Restate answering so, and the requests it made."""
    left, requests = list(answers), []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        answer = left.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer[0], json=answer[1])

    monkeypatch.setattr(flows_client.settings, "restate_ingress_url", url)
    monkeypatch.setattr(flows_client, "_client", httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    now = datetime.now(timezone.utc)
    got = asyncio.run(flows_client.ask(LEAGUE_REFRESH, 7, RefreshLeague(asked_at=now, until=now), seconds=2.0))
    return got, requests


def test_an_ask_waits_for_the_answer(monkeypatch):
    got, [request] = an_ask(monkeypatch, (200, {"due_at": "2026-12-28T15:00:10Z"}))

    assert got == Told(due_at=datetime(2026, 12, 28, 15, 0, 10, tzinfo=timezone.utc))
    assert str(request.url) == "http://restate:8080/League/7/refresh" and request.headers["x-cv-command"]
    assert request.extensions["timeout"]["read"] == 2.0


@pytest.mark.parametrize("answer", [
    httpx.ReadTimeout("too long"), httpx.ConnectError("refused"), (500, {"message": "gave up"}), (200, {"due_at": "soon"})])
def test_an_ask_without_its_answer_is_none_and_is_sent_once(monkeypatch, answer):
    got, requests = an_ask(monkeypatch, answer)
    assert got is None and len(requests) == 1


def test_an_ask_waits_no_longer_than_it_was_told_to_for_an_answer_that_drips_in(monkeypatch):
    class Dripping(httpx.AsyncByteStream):
        async def __aiter__(self):
            for byte in b'{"due_at": null}':
                await asyncio.sleep(0.02)
                yield bytes([byte])

    async def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=Dripping())

    monkeypatch.setattr(flows_client.settings, "restate_ingress_url", "http://restate:8080")
    monkeypatch.setattr(flows_client, "_client", httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    now = datetime.now(timezone.utc)

    def ask(seconds):
        return asyncio.run(flows_client.ask(LEAGUE_REFRESH, 7, RefreshLeague(asked_at=now, until=now), seconds=seconds))

    assert ask(0.1) is None and ask(5.0) == Told()


def test_an_ask_that_restate_knows_no_handler_for_says_so(monkeypatch):
    with pytest.raises(flows_client.NotServed):
        an_ask(monkeypatch, (404, {"message": "service 'League' not found"}))


def test_an_ask_with_no_restate_is_none(monkeypatch):
    assert an_ask(monkeypatch, url=None) == (None, [])
