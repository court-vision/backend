"""services/league_open.py: the word that somebody has a league open, sent to the league's object at most once a minute."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from schemas.flows import LEAGUE_OPEN
from services import league_open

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


def test_a_word_nobody_took_is_not_said_again_for_a_while(flows):
    flows.taken = False
    say(a_league())
    flows.clock += league_open.SAY_EVERY + 1
    say(a_league())
    assert len(flows.sent) == 1
    flows.clock += league_open.NOT_TAKEN
    say(a_league())
    assert len(flows.sent) == 2


def test_only_a_league_that_has_a_copy_is_told_of(flows, monkeypatch):
    say(None, a_league(provider="yahoo"), a_league(season=2026))
    monkeypatch.setattr(league_open.settings, "restate_ingress_url", None)
    say(a_league())
    assert flows.sent == []
