"""
What the Team desk works out and what Dime looks up are drawn from our own copy of the league
(services/leagues/league_reader.py) when the caller has read one: every one of Dime's lookups that is about a
whole league reads it once and hands it on, and with it nothing below asks ESPN for the league or its
free agents. What goes on to check or send a move never gets one, so it reads ESPN.
"""

import asyncio
from datetime import date, datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from schemas.common import FantasyProvider, LeagueInfo
from services.numbers import league_moves_service, league_projection_service as lps, league_values_service as lvs
from services.leagues import league_overview, league_reader
from services.desks import streaming_line_service
from services.dime import league_engine, tools
from services.leagues.espn_service import EspnService
from services.leagues.league_reader import LeagueNow

pytestmark = pytest.mark.unit

ESPN = LeagueInfo(provider=FantasyProvider.ESPN, league_id=123, team_name="Atlas", year=2027)
OURS: Any = LeagueNow(1, {}, None, checked_at=datetime(2026, 11, 24, 15, tzinfo=timezone.utc), mark="version 7, moved None")


class Seen(Exception):
    """Raised by what stands in for the reads, once it has noted what it was given."""


# Each lookup: its input beside the team, and what reads the league for it
LOOKUPS = {
    "get_matchup": ({}, tools.MatchupService, "get_matchup_by_team_id"),
    "get_free_agents": ({}, tools.StreamerService, "find_streamers"),
    "project_matchup": ({"moves": [{"add": 1641705, "day": 2}]}, tools, "project_matchup"),
    "get_lineup": ({}, tools, "get_lineup"),
    "plan_streams": ({}, tools, "plan_streams"),
    "get_league": ({}, league_overview, "read_league"),
    "get_league_outlook": ({}, lps, "league_projection"),
    "test_move": ({"add": [1641705]}, league_moves_service, "move_test"),
    "find_trades": ({}, league_moves_service, "find_trades"),
}


@pytest.fixture
def lookup(monkeypatch):
    """Run one of Dime's tools with what reads the league for it stood in for: the league it was handed."""
    team = SimpleNamespace(team_id=7, user_id=42, league=None, league_info_json=ESPN.model_dump_json(), league_id=None)

    async def owned(*args):
        return team, ESPN

    async def owned_team(*args):
        return team

    async def league_info(_team):
        return ESPN

    async def espn_ids(ids):
        return {pid: 5104157 for pid in ids}

    async def ours(asked):
        assert asked is team
        return OURS
    monkeypatch.setattr(tools, "_owned", owned)
    monkeypatch.setattr(tools, "_owned_team", owned_team)
    monkeypatch.setattr(tools, "load_owned_league_info", league_info)
    monkeypatch.setattr(league_reader, "read", ours)
    monkeypatch.setattr(league_engine, "to_espn", espn_ids)

    def run(name):
        args, owner, reader = LOOKUPS[name]
        given = []

        async def read(*args, **kwargs):
            given.extend(a for a in [*args, *kwargs.values()] if isinstance(a, LeagueNow))
            raise Seen
        monkeypatch.setattr(owner, reader, read)
        asyncio.run(tools.run_tool(name, {"team_id": 7, **args}, ctx=tools.ToolContext(user_id=42)))
        return given
    return run


@pytest.mark.parametrize("name", LOOKUPS)
def test_a_lookup_about_the_league_hands_on_our_copy_of_it(lookup, name):
    assert lookup(name) == [OURS]


@pytest.mark.parametrize("work", [
    lambda: lvs.league_values(ESPN, today=date(2026, 11, 24), league_now=OURS),
    lambda: league_moves_service.move_test(ESPN, SimpleNamespace(), today=date(2026, 11, 24), league_now=OURS),
    lambda: league_moves_service.find_trades(7, ESPN, today=date(2026, 11, 24), league_now=OURS),
    lambda: streaming_line_service.streaming_line(7, ESPN, today=date(2026, 11, 24), league_now=OURS),
], ids=["values", "a move", "trades", "the streaming line"])
def test_the_team_desk_s_league_and_free_agents_are_one_copy(monkeypatch, work):
    given = {}

    async def league(league_info, *, league_now=None):
        given["league"] = league_now
        raise Seen

    async def free(league_info, count=lvs.FREE_AGENTS_READ, *, league_now=None):
        given["free agents"] = league_now
        return []

    async def protected(team_id):
        return frozenset()
    monkeypatch.setattr(lps, "read_points_league", league)
    monkeypatch.setattr(lvs, "read_free_agents", free)
    monkeypatch.setattr(league_moves_service, "_protected", protected)
    with pytest.raises(Seen):
        asyncio.run(work())
    assert given == {"league": OURS, "free agents": OURS}


@pytest.fixture
def no_espn(monkeypatch):
    async def fetch(*args, **kwargs):
        raise AssertionError("ESPN was read")
    monkeypatch.setattr(EspnService, "fetch_league", fetch)


def of(payload) -> Any:
    return SimpleNamespace(payload=payload)


def test_a_points_league_s_numbers_start_from_the_copy(no_espn):
    payload = {"settings": {"scoringSettings": {"scoringType": "H2H_POINTS"}}, "teams": []}
    assert asyncio.run(lps.read_points_league(ESPN, league_now=of(payload))) is payload


def test_a_category_league_in_the_copy_is_refused_as_espn_s_answer_is(no_espn):
    payload = {"settings": {"scoringSettings": {"scoringType": "H2H_CATEGORY"}}, "teams": []}
    with pytest.raises(lps.LeagueProjectionUnavailable):
        asyncio.run(lps.read_points_league(ESPN, league_now=of(payload)))
