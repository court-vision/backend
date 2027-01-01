"""services/leagues/league_open.py: the words that somebody has a league open, at most once a minute, or has made a move in it."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from core import guests
from schemas.flows import LEAGUE_MOVED, LEAGUE_OPEN
from services.leagues import league_open

pytestmark = [pytest.mark.unit]


def a_league(id: int = 7, provider: str = "espn", season: int = 2027):
    return SimpleNamespace(id=id, provider=provider, season=season)


@pytest.fixture
def flows(monkeypatch):
    s = SimpleNamespace(sent=[], taken=True, clock=1000.0)

    async def send(command, key, message, *, idempotency_key):
        s.sent.append((command, key, message, idempotency_key))
        return s.taken

    monkeypatch.setattr(league_open.settings, "restate_ingress_url", "http://restate:8080")
    monkeypatch.setattr(league_open.settings, "espn_year", 2027)
    monkeypatch.setattr(league_open.flows_client, "send", send)
    monkeypatch.setattr(league_open.time, "monotonic", lambda: s.clock)
    monkeypatch.setattr(league_open, "_quiet_until", {})

    async def run_db(name, fn, *args):
        return s.league_of(*args)

    s.league_of = lambda team_id: a_league()
    monkeypatch.setattr(league_open, "run_db", run_db)
    return s


def say(*leagues) -> None:
    async def requests():
        for league in leagues:
            league_open.opened(league)
        await asyncio.gather(*league_open._telling)
    asyncio.run(requests())


def test_the_league_hears_that_it_is_open_and_for_how_long(flows):
    before = datetime.now(timezone.utc)
    say(a_league())
    [(command, key, message, once)] = flows.sent
    assert (command, key) == (LEAGUE_OPEN, 7) and once.startswith("league-open-7-")
    assert timedelta(0) <= message.until - before - league_open.OPEN_FOR < timedelta(seconds=5)


def test_a_page_s_many_requests_are_one_word_a_minute_for_each_league(flows):
    say(a_league(), a_league(), a_league(8))
    flows.clock += league_open.SAY_EVERY - 1
    say(a_league())
    assert [key for _, key, _, _ in flows.sent] == [7, 8]
    flows.clock += 2
    say(a_league())
    assert [key for _, key, _, _ in flows.sent] == [7, 8, 7]


def test_a_word_nobody_took_is_said_again_a_minute_later(flows):
    flows.taken = False
    say(a_league())
    flows.clock += league_open.SAY_EVERY + 1
    say(a_league())
    assert len(flows.sent) == 2


def test_only_a_league_that_has_a_copy_is_told_of(flows, monkeypatch):
    say(None, a_league(provider="yahoo"), a_league(season=2026))
    monkeypatch.setattr(league_open.settings, "restate_ingress_url", None)
    say(a_league())
    assert flows.sent == []


def test_a_guest_s_league_is_not_opened(flows):
    async def requests():
        guests.mark()
        league_open.opened(a_league())
        await asyncio.gather(*league_open._telling)

    asyncio.run(requests())
    assert flows.sent == []
    say(a_league())     # and the word is still there for the first account that opens it
    assert len(flows.sent) == 1


def tell_of_a_move(log_id: int = 40) -> None:
    async def a_move():
        league_open.moved(21, log_id)
        await asyncio.gather(*league_open._telling)
    asyncio.run(a_move())


def test_each_move_is_told_once_with_the_time_its_league_is_to_be_looked_at(flows):
    before = datetime.now(timezone.utc)
    tell_of_a_move(40)
    tell_of_a_move(41)
    assert [(command, key, once) for command, key, _, once in flows.sent] == [
        (LEAGUE_MOVED, 7, "league-moved-40"), (LEAGUE_MOVED, 7, "league-moved-41")]
    # a look that begins then counts as one from after the move (services/leagues/league_reader.py)
    assert league_open.SHOWS_BY < flows.sent[0][2].look_at - before < timedelta(seconds=5)


def test_a_move_is_told_only_of_a_league_that_has_a_copy_and_a_word_that_fails_ends_there(flows, monkeypatch):
    def down(team_id):
        raise RuntimeError("no database")

    for league_of in (lambda team_id: None, lambda team_id: a_league(provider="yahoo"), down):
        flows.league_of = league_of
        tell_of_a_move()
    flows.league_of = lambda team_id: a_league()
    monkeypatch.setattr(league_open.settings, "restate_ingress_url", None)
    tell_of_a_move()
    assert flows.sent == []
