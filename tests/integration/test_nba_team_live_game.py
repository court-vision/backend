"""An NBA team's game tonight (GET /v1/teams/{abbrev}/live-game), as the data platform has stored it."""

import asyncio
from datetime import date, datetime, time, timedelta

import pytest

from core.settings import settings
from db.base import db
from cv_core.db.models.nba.game_plays import GamePlay, GamePlayFeed
from cv_core.db.models.nba.games import Game
from cv_core.db.models.nba.live_game_score_snapshots import LiveGameScoreSnapshot
from cv_core.db.models.nba.live_player_stats import LivePlayerStats
from cv_core.db.models.nba.player_injuries import PlayerInjury
from cv_core.db.models.nba.player_season_stats import PlayerSeasonStats
from cv_core.db.models.nba.players import Player
from cv_core.db.models.nba.teams import NBATeam
from schemas.common import ApiStatus
from services.nba import nba_team_live_game_service
from services.nba.nba_team_live_game_service import NBATeamLiveGameService

pytestmark = pytest.mark.integration

TONIGHT = date(2026, 12, 29)
GAME = "0022600466"
WEMBY, MORANT = 1641705, 1629630


@pytest.fixture(autouse=True)
def night(clean_tables, monkeypatch):
    db.execute_sql("TRUNCATE nba.game_play_feeds CASCADE")
    monkeypatch.setattr(settings, "nba_season", "2026-27")
    monkeypatch.setattr(nba_team_live_game_service, "_get_nba_today", lambda: TONIGHT)
    for team in ("SAS", "MEM"):
        NBATeam.get_or_create(id=team, defaults={"name": team, "city": team, "conference": "West", "division": "Southwest"})
    Game.create(game_id=GAME, game_date=TONIGHT, season="2026-27", home_team="MEM", away_team="SAS", status="scheduled",
                start_time_et=time(20, 0))
    for pid, name, team in ((WEMBY, "Victor Wembanyama", "SAS"), (MORANT, "Ja Morant", "MEM")):
        Player.create(id=pid, espn_id=pid + 1, name=name, name_normalized=name.lower(), position="C")
        PlayerSeasonStats.upsert_season_stats(pid, TONIGHT, "2026-27", {"gp": 1, "fpts": 40}, team_id=team)


def snap(minute, home, away, status=2, period=1, clock="PT07M20.00S"):
    LiveGameScoreSnapshot.create(game_id=GAME, game_date=TONIGHT, home_team="MEM", away_team="SAS", home_score=home,
                                 away_score=away, period=period, game_clock=clock, game_status=status,
                                 captured_at=datetime(2026, 12, 30, 1, 10) + timedelta(minutes=minute))


def get(team="SAS"):
    resp = asyncio.run(NBATeamLiveGameService.get_live_game(team))
    assert resp.status == ApiStatus.SUCCESS
    return resp.data


def test_a_game_that_is_on_is_its_last_snapshot_its_plays_and_its_live_lines():
    snap(-20, 0, 0, status=1, period=None, clock=None)
    snap(5, 10, 12)
    snap(40, 40, 51, period=2, clock="PT01M03.00S")
    GamePlayFeed.create(game_id=GAME, game_date=TONIGHT, rev=1, final=False)
    for n, (period, team, points) in enumerate(((1, "SAS", 3), (1, "MEM", 2), (2, "SAS", 2)), 1):
        GamePlay.create(game_id=GAME, play_id=n, position=n, period=period, clock="PT05M00.00S", kind="2pt", team=team,
                        words="", points=points, home_score=0, away_score=0)
    LivePlayerStats.create(player=WEMBY, game_id=GAME, game_date=TONIGHT, game_status=2, period=2, pts=21, min=17)
    PlayerInjury.create(player=MORANT, report_date=TONIGHT, status="Out", injury_type="Calf")

    data = get()

    assert (data.status, data.home_score, data.away_score, data.period, data.game_clock) == (
        "in_progress", 40, 51, 2, "PT01M03.00S")
    assert (data.home_periods, data.away_periods) == ([2, 38], [3, 48])     # they add up to the score
    assert [(p.name, p.pts) for p in data.away_top_performers] == [("Victor Wembanyama", 21)]
    assert [(h.home_score, h.away_score) for h in data.score_history] == [(10, 12), (40, 51)]
    assert (data.is_today, data.is_upcoming, data.start_time_et) == (True, False, "20:00")
    assert data.injured_players == []               # said before the tip only


def test_before_the_tip_it_is_the_stored_game_and_who_may_miss_it():
    snap(-20, 0, 0, status=1, period=None, clock=None)
    PlayerInjury.create(player=MORANT, report_date=TONIGHT, status="Out", injury_type="Calf")

    data = get("MEM")

    assert (data.status, data.is_upcoming, data.home_score, data.period) == ("scheduled", True, None, None)
    assert (data.home_periods, data.score_history, data.home_top_performers) == ([], [], [])
    assert [(p.name, p.status) for p in data.injured_players] == [("Ja Morant", "Out")]


def test_a_final_tonight_keeps_its_score_by_period():
    snap(140, 2, 9, status=3, period=4, clock=None)
    GamePlayFeed.create(game_id=GAME, game_date=TONIGHT, rev=9, final=True)
    for n, (period, team, points) in enumerate(((1, "SAS", 3), (2, "MEM", 2), (4, "SAS", 6)), 1):
        GamePlay.create(game_id=GAME, play_id=n, position=n, period=period, clock="PT05M00.00S", kind="3pt", team=team,
                        words="", points=points, home_score=0, away_score=0)

    data = get()

    assert (data.status, data.home_score, data.away_score) == ("final", 2, 9)
    assert (data.home_periods, data.away_periods) == ([0, 2, 0, 0], [3, 0, 0, 6])
