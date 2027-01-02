"""Every line of a team's players this season (services/nba/team_lines_service.py), over a real database."""

import asyncio
from datetime import date

import pytest

from core.settings import settings
from cv_core.db.models.nba.games import Game, season_for
from cv_core.db.models.nba.player_game_stats import PlayerGameStats
from cv_core.db.models.nba.players import Player
from cv_core.db.models.nba.teams import NBATeam
from services.nba import team_lines_service
from services.nba.team_lines_service import TeamLinesService

pytestmark = pytest.mark.integration

WEMBY, TRADED = 1_641_705, 933_002
LINE = dict(fpts=40, pts=25, reb=10, ast=4, stl=1, blk=3, tov=2, min=30, fgm=9, fga=18, fg3m=2, fg3a=6, ftm=5, fta=6)


@pytest.fixture(autouse=True)
def season(clean_tables, monkeypatch):
    monkeypatch.setattr(settings, "nba_season", "2026-27", raising=False)
    monkeypatch.setattr(team_lines_service, "season_opening_night", lambda: date(2026, 10, 20))
    for team in ("SAS", "DEN"):
        NBATeam.get_or_create(id=team, defaults={"name": team, "conference": "West", "division": "Any"})
    for pid, name in ((WEMBY, "Victor Wembanyama"), (TRADED, "Traded")):
        Player.create(id=pid, name=name, name_normalized=name.lower(), position="F-C")


def played(pid, team, day, game_id=None, **changed):
    if game_id:
        Game.get_or_create(game_id=game_id, defaults=dict(game_date=day, home_team="SAS", away_team="DEN", season=season_for(game_id), status="final"))
    PlayerGameStats.create(player=pid, team=team, game_date=day, game=game_id, **(LINE | changed))


def of(team):
    return asyncio.run(TeamLinesService.of_team(team))


def test_a_player_has_his_games_for_the_team_oldest_first():
    played(WEMBY, "SAS", date(2026, 12, 2), pts=31)
    played(WEMBY, "SAS", date(2026, 11, 30), pts=18)
    played(TRADED, "DEN", date(2026, 11, 20))
    played(TRADED, "SAS", date(2026, 12, 2), min=12)

    data = of("sas").data

    assert (data.team, data.season) == ("SAS", "2026-27")
    assert [(p.nba_player_id, p.name, p.position) for p in data.players] == [(WEMBY, "Victor Wembanyama", "F-C"), (TRADED, "Traded", "F-C")]
    assert [(g.date, g.pts) for g in data.players[0].games] == [(date(2026, 11, 30), 18), (date(2026, 12, 2), 31)]
    assert [g.date for g in data.players[1].games] == [date(2026, 12, 2)]
    assert data.players[1].games[0].model_dump(exclude={"date"}) == {k: v for k, v in (LINE | {"min": 12}).items() if k != "fg3a"}


def test_only_this_season_counts_and_no_playoff_game():
    played(WEMBY, "SAS", date(2026, 4, 2), "0022501100")
    played(WEMBY, "SAS", date(2027, 4, 20), "0042600101")
    played(WEMBY, "SAS", date(2026, 10, 21), "0022600010")

    [wemby] = of("SAS").data.players

    assert [g.date for g in wemby.games] == [date(2026, 10, 21)]


def test_before_its_first_game_the_team_has_nobody_and_an_unknown_team_is_not_found():
    assert (of("SAS").status, of("SAS").data.players) == ("success", [])
    assert (of("XXX").status, of("XXX").data) == ("not_found", None)
