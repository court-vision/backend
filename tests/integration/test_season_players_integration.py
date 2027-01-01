"""Every player's season in one read (services/nba/season_players_service.py), over a real database."""

import asyncio
from datetime import date, timedelta

import pytest

from core.settings import settings
from cv_core.db.models.nba.player_injuries import PlayerInjury
from cv_core.db.models.nba.player_season_stats import PlayerSeasonStats
from cv_core.db.models.nba.players import Player
from cv_core.db.models.nba.teams import NBATeam
from cv_core.nba_calendar import nba_date_et
from services.nba.nba_team_roster_service import NBATeamRosterService
from services.nba.season_players_service import SeasonPlayersService

pytestmark = pytest.mark.integration

SEASON = "2026-27"
STAR, TRADED, HURT, NEVER = 932_001, 932_002, 932_003, 932_004


@pytest.fixture(autouse=True)
def players(clean_tables, monkeypatch):
    monkeypatch.setattr(settings, "nba_season", SEASON, raising=False)
    for team in ("SAS", "DEN"):
        NBATeam.get_or_create(id=team, defaults={"name": team, "conference": "West", "division": "Any"})
    for pid in (STAR, TRADED, HURT, NEVER):
        Player.create(id=pid, espn_id=pid - 900_000, name=f"P{pid}", name_normalized=f"p{pid}", position="C")


def played(pid, team, day, gp=10, **changed):
    totals = dict(fpts=300, pts=205, reb=50, ast=50, stl=10, blk=10, tov=20, min=300, fgm=80, fga=160, fg3m=20, fg3a=60, ftm=0, fta=0)
    PlayerSeasonStats.create(player=pid, team=team, season=SEASON, as_of_date=day, gp=gp, **(totals | changed))


def everyone():
    return asyncio.run(SeasonPlayersService.everyone()).data


def test_each_player_is_there_once_with_his_newest_line_and_team():
    played(STAR, "SAS", date(2026, 12, 28), gp=9)
    played(STAR, "SAS", date(2026, 12, 30), fpts=669, pts=317)
    played(TRADED, "DEN", date(2026, 12, 1))
    played(TRADED, "SAS", date(2026, 12, 20))
    played(NEVER, "DEN", date(2026, 12, 20), gp=0)

    data = everyone()

    assert (data.season, data.as_of_date) == (SEASON, date(2026, 12, 30))
    assert [(p.nba_player_id, p.team) for p in data.players] == [(STAR, "SAS"), (TRADED, "SAS")]
    star = data.players[0]
    assert (star.gp, star.fpts, star.pts, star.min, star.fg3m) == (10, 66.9, 31.7, 30.0, 2.0)
    assert (star.fg_pct, star.ft_pct) == (50.0, None)  # no free throw taken is no rate, not 0


def test_a_hurt_player_says_so_and_his_line_is_the_one_on_his_teams_roster():
    played(HURT, "DEN", date(2026, 12, 20), fpts=333, reb=77)
    back = nba_date_et() + timedelta(days=60)
    PlayerInjury.upsert_injury(HURT, nba_date_et(), "Out", injury_type="Ankle", expected_return=back)

    [hurt] = everyone().players
    [listed] = asyncio.run(NBATeamRosterService.get_team_roster("DEN")).data.players

    assert (hurt.injury_status, hurt.expected_return) == ("Out", back)
    for stat in ("fpts", "pts", "reb", "ast", "stl", "blk", "tov"):
        assert getattr(hurt, stat) == getattr(listed, stat)


def test_before_the_first_game_it_is_an_empty_list():
    data = everyone()

    assert (data.season, data.as_of_date, data.players) == ("2025-26", None, [])
