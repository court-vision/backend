"""
Many players' averages over their last N games (services/nba/player_lines_service.py), against a real
table: the window counts games rather than days, each player's own, and gives what his own stats
page gives for the same window.
"""

from datetime import date, datetime, timedelta

import pytest

from core.settings import settings
from cv_core.db.models.leagues import League
from cv_core.db.models.nba.player_game_stats import PlayerGameStats
from cv_core.db.models.nba.players import Player
from cv_core.db.models.nba.teams import NBATeam
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from services.nba.player_lines_service import _team_lines, lines
from services.nba.player_service import PlayerService
from services.scoring.models import StatLine
from services.scoring.points import DEFAULT_POINTS, PointsScoring
from services.sports import basketball_totals
from services.sports.basketball_totals import averages

pytestmark = pytest.mark.integration

OPENING = date(2025, 10, 21)
WEMBY, ROOKIE, HURT = 1641705, 1642843, 1628973

one_player = PlayerService.get_player_stats.__wrapped__


@pytest.fixture(autouse=True)
def season(clean_tables, monkeypatch):
    monkeypatch.setattr(settings, "nba_season", "2025-26")
    NBATeam.get_or_create(id="SAS", defaults={"name": "San Antonio Spurs", "conference": "West", "division": "Southwest"})
    for pid, name in ((WEMBY, "Victor Wembanyama"), (ROOKIE, "Cooper Flagg"), (HURT, "Hurt All Year")):
        Player.create(id=pid, espn_id=pid + 1, name=name, name_normalized=name.lower())


def game(pid, day, *, game_id=None, **stats):
    line = {"pts": 10, "reb": 5, "ast": 3, "stl": 1, "blk": 1, "tov": 2, "min": 30,
            "fgm": 4, "fga": 9, "fg3m": 1, "fg3a": 3, "ftm": 1, "fta": 2} | stats
    line["fpts"] = round(DEFAULT_POINTS.score(StatLine.from_dict(line)))
    PlayerGameStats.upsert_game_stats(pid, day, line, team_id="SAS", game_id=game_id)


def by_player(data):
    return {line.nba_player_id: line for line in data.lines}


def test_the_window_is_each_player_s_own_last_games_however_long_ago():
    for n in range(12):                                      # every other day, 1 to 12 points
        game(WEMBY, OPENING + timedelta(days=2 * n), pts=n + 1)
    for n in range(4):                                       # hurt since: his last game is weeks older
        game(ROOKIE, OPENING + timedelta(days=n), pts=20 + n)

    found = by_player(lines([WEMBY, ROOKIE], "l3", DEFAULT_POINTS))
    assert (found[WEMBY].gp, found[WEMBY].pts) == (3, 11.0)              # 10, 11, 12
    assert (found[ROOKIE].gp, found[ROOKIE].pts) == (3, 22.0)            # 21, 22, 23

    found = by_player(lines([WEMBY, ROOKIE], "l7", DEFAULT_POINTS))
    assert found[WEMBY].gp == 7 and found[ROOKIE].gp == 4                # he has played only four
    assert by_player(lines([WEMBY], "season", DEFAULT_POINTS))[WEMBY].gp == 12


@pytest.mark.parametrize("window", ["season", "l1", "l4", "l7", "l99"])
def test_a_line_is_what_his_own_stats_say_for_that_window(window):
    for n in range(9):
        game(WEMBY, OPENING + timedelta(days=n), pts=15 + 3 * n, reb=n, ast=n % 4, stl=n % 3, blk=5 - n % 5, tov=n % 6,
             min=25 + n, fgm=5 + n % 4, fga=13 + n % 5, fg3m=n % 3, ftm=n % 5, fta=n % 5 + n % 2)
    game(WEMBY, date(2025, 3, 1), pts=60)                                 # last season's
    game(WEMBY, date(2025, 10, 10), pts=70, game_id="0012500010")         # a preseason game

    line = lines([WEMBY], window, DEFAULT_POINTS).lines[0]
    his = one_player(player_id=WEMBY, window=window).data
    a = his.avg_stats
    assert line.gp == his.window_games
    assert (line.fpts, line.min, line.pts, line.reb, line.ast, line.stl, line.blk, line.tov, line.fg3m, line.fg_pct) == (
        a.avg_fpts, a.avg_minutes, a.avg_points, a.avg_rebounds, a.avg_assists, a.avg_steals, a.avg_blocks,
        a.avg_turnovers, a.avg_fg3m, a.avg_fg_pct)
    assert (line.ft_pct or 0) == a.avg_ft_pct


def test_a_league_s_own_weights_score_the_games():
    game(WEMBY, OPENING, pts=30, reb=12, ast=10, blk=4)                   # a triple-double
    game(WEMBY, OPENING + timedelta(days=2), pts=20, reb=11, ast=2, blk=1)
    game(WEMBY, OPENING + timedelta(days=4), pts=9, reb=9, ast=9, blk=9)

    scored = PointsScoring({"pts": 1, "blk": 3, "dd": 5, "td": 10})
    assert lines([WEMBY], "l3", scored).lines[0].fpts == round((59 + 3 * 14 + 2 * 5 + 10) / 3, 1)
    assert lines([WEMBY], "l1", scored).lines[0].fpts == 36.0


def test_a_rate_without_an_attempt_is_nothing_rather_than_zero():
    game(WEMBY, OPENING, fga=0, fgm=0, fg3m=0, ftm=0, fta=0)
    line = lines([WEMBY], "l5", None).lines[0]
    assert (line.fpts, line.fg_pct, line.ft_pct) == (None, None, None)


def test_last_season_stands_in_only_until_the_first_game():
    for n in range(3):
        game(WEMBY, date(2025, 3, 1 + n), pts=30)
        game(HURT, date(2025, 3, 1 + n), pts=12)
    before = lines([WEMBY, HURT], "l2", DEFAULT_POINTS)
    assert before.season == "2024-25" and {pid: x.pts for pid, x in by_player(before).items()} == {WEMBY: 30.0, HURT: 12.0}

    game(ROOKIE, OPENING, pts=19)                                         # the season is on
    after = lines([WEMBY, HURT, ROOKIE], "l2", DEFAULT_POINTS)
    assert after.season == "2025-26" and list(by_player(after)) == [ROOKIE]
    assert lines([HURT], "l2", DEFAULT_POINTS).lines == []                # asked alone, still nothing of last season


def test_a_team_s_league_decides_the_fantasy_points():
    game(WEMBY, OPENING, pts=30, reb=10)
    user = User.create(email="lines@courtvision.dev", clerk_user_id="user_lines", created_at=datetime.utcnow())

    def team_in(key, scoring_type, weights, categories=()):
        league = League.create(
            provider="espn", provider_league_id=key, season=2026, name=key, scoring_type=scoring_type,
            category_win_mode="each_category" if categories else None, categories=list(categories),
            point_weights=weights, matchup_periods={}, roster_slots={}, raw_settings={}, settings_synced_at=datetime.utcnow())
        return Team.create(user_id=user.user_id, team_identifier=key, league_info="{}", league=league).team_id

    points = team_in("p", "points", {"pts": 1, "reb": 2})
    cats = team_in("c", "categories", {}, [{"key": "pts", "label": "PTS", "higher_is_better": True, "is_rate": False}])
    assert _team_lines(points, [WEMBY], "l5").lines[0].fpts == 50.0
    line = _team_lines(cats, [WEMBY], "l5").lines[0]
    assert line.fpts is None and line.pts == 30.0


def test_a_projection_s_averages_are_whole_lines_over_the_season_or_its_last_days(monkeypatch):
    today = OPENING + timedelta(days=20)
    monkeypatch.setattr(basketball_totals, "get_nba_today", lambda: today)
    game(WEMBY, date(2025, 3, 1), pts=99)                                 # last season's
    game(WEMBY, OPENING, pts=10, reb=4, ast=2, oreb=1, dreb=3, pf=2)
    game(WEMBY, today - timedelta(days=3), pts=30, reb=14, ast=11, oreb=4, dreb=10, pf=4)

    season = averages([WEMBY, HURT])
    assert set(season) == {WEMBY}
    line = season[WEMBY]
    assert (line.pts, line.reb, line.ast, line.fgm, line.fga, line.min) == (20.0, 9.0, 6.5, 4.0, 9.0, 30.0)
    assert (line.dd, line.td, line.gp) == (0.5, 0.5, 1.0)                 # a double-double in one of the two games
    assert (line.oreb, line.dreb, line.pf) == (2.5, 6.5, 3.0)
    assert averages([WEMBY], 7)[WEMBY].pts == 30.0 and averages([]) == {}
