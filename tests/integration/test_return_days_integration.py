"""The day a hurt player is expected back (services/nba/return_days.py), over a real database."""

import asyncio
from datetime import date, timedelta

import pytest

from core.settings import settings
from cv_core.db.models.nba.player_injuries import PlayerInjury
from cv_core.db.models.nba.player_projections import PlayerProjection
from cv_core.db.models.nba.player_season_stats import PlayerSeasonStats
from cv_core.db.models.nba.players import Player
from cv_core.db.models.nba.teams import NBATeam
from services.nba import nba_team_live_game_service, player_service, return_days
from services.nba.nba_team_roster_service import NBATeamRosterService
from services.nba.player_service import PlayerService
from services.nba.season_players_service import SeasonPlayersService
from services.numbers.league_values_service import expected_returns

pytestmark = pytest.mark.integration

SEASON = "2026-27"
TODAY = date(2027, 1, 1)
ESPN, NOTE = date(2027, 3, 2), date(2027, 4, 4)
HURT, OTHER = 933_001, 933_002


@pytest.fixture(autouse=True)
def players(clean_tables, monkeypatch):
    monkeypatch.setattr(settings, "nba_season", SEASON, raising=False)
    monkeypatch.setattr(return_days, "nba_date_et", lambda: TODAY)
    NBATeam.get_or_create(id="SAS", defaults={"name": "SAS", "conference": "West", "division": "Any"})
    for pid in (HURT, OTHER):
        Player.create(id=pid, espn_id=pid - 900_000, name=f"P{pid}", name_normalized=f"p{pid}", position="C")


def known(pid=HURT, day=TODAY, **said):
    raw = {"parts": {"known": {"out_next": True, "return_date": None, "out_for_season": False, **said}}}
    PlayerProjection.create(player=pid, season=SEASON, source="cv_live", as_of_date=day, raw=raw)


def report(pid=HURT, back=ESPN, status="Out"):
    return PlayerInjury.upsert_injury(pid, TODAY, status, injury_type="Ankle", expected_return=back)


def back(*reports):
    return return_days.expected_back(reports, TODAY)


def test_a_note_s_day_is_shown_over_espn_s_and_espn_s_stands_for_everybody_else():
    known(note=257, return_date=NOTE.isoformat())
    known(OTHER, return_date=date(2027, 2, 1).isoformat())      # ESPN's own day, as of this morning

    assert back(report(), report(OTHER)) == {HURT: NOTE, OTHER: ESPN}


def test_a_note_gives_a_day_where_espn_gives_none():
    known(note=257, return_date=NOTE.isoformat())

    assert back(report(back=None), report(OTHER, back=None)) == {HURT: NOTE}


@pytest.mark.parametrize("espn, shown", [(ESPN, date(2027, 4, 12)), (None, date(2027, 4, 12)), (date(2027, 10, 1), date(2027, 10, 1))])
def test_a_note_that_ends_his_season_gives_a_day_after_it(espn, shown):
    known(note=213, out_for_season=True)

    assert back(report(back=espn)) == {HURT: shown}


@pytest.mark.parametrize("said", [
    {"note": 257, "return_date": TODAY.isoformat()},        # his day has come and he is still out
    {"note": 257},                                          # a note on something else
])
def test_a_note_without_a_day_ahead_leaves_espn_s(said):
    known(**said)

    assert back(report()) == {HURT: ESPN}


def test_a_player_cleared_since_this_morning_has_no_day():
    known(note=257, return_date=NOTE.isoformat())

    assert back(report(back=None, status="Available")) == {}


def test_the_notes_are_the_newest_morning_s_and_none_older_than_a_board_may_read():
    known(day=TODAY - timedelta(days=1), note=250, return_date=date(2027, 2, 1).isoformat())
    assert back(report()) == {HURT: date(2027, 2, 1)}

    known(note=257, return_date=NOTE.isoformat())
    assert back(report()) == {HURT: NOTE}

    PlayerProjection.update(as_of_date=TODAY - timedelta(days=3)).where(PlayerProjection.as_of_date == TODAY).execute()
    PlayerProjection.delete().where(PlayerProjection.as_of_date == TODAY - timedelta(days=1)).execute()
    assert back(report()) == {HURT: ESPN}


def test_scout_and_the_team_desk_say_the_same_day(monkeypatch):
    monkeypatch.setattr(player_service, "nba_date_et", lambda: TODAY)
    monkeypatch.setattr(PlayerInjury, "get_injured_players", lambda *_: [report()])
    known(note=257, return_date=NOTE.isoformat())
    PlayerSeasonStats.create(player=HURT, team="SAS", season=SEASON, as_of_date=TODAY, gp=3, fpts=90, pts=60, reb=15, ast=15,
                             stl=3, blk=3, tov=6, min=90, fgm=24, fga=48, fg3m=6, fg3a=18, ftm=6, fta=8)

    [listed] = asyncio.run(NBATeamRosterService.get_team_roster("SAS")).data.players
    [row] = asyncio.run(SeasonPlayersService.everyone()).data.players
    [beside] = nba_team_live_game_service._get_injured_players({HURT})
    own = asyncio.run(PlayerService.get_player_status(HURT)).data

    assert (listed.expected_return, row.expected_return) == (NOTE, NOTE)
    assert beside.expected_return == own.expected_return == NOTE.isoformat()
    assert expected_returns({HURT}) == {HURT: NOTE.isoformat()}


def test_dime_is_given_the_report_s_own_day(monkeypatch):
    monkeypatch.setattr(player_service, "nba_date_et", lambda: TODAY)
    report()
    known(note=257, return_date=NOTE.isoformat())

    assert asyncio.run(PlayerService.get_player_status(HURT, as_reported=True)).data.expected_return == ESPN.isoformat()
