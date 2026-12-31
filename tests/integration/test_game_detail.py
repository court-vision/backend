"""One game's sheet after the fact (GET /v1/games/{date}/{game_id}), against the real migrations."""

import asyncio
from datetime import date, datetime, timedelta

import pytest

from core.settings import settings
from db.base import db
from cv_core.db.models.nba.game_plays import GamePlay, GamePlayFeed
from cv_core.db.models.nba.games import Game
from cv_core.db.models.nba.live_game_score_snapshots import LiveGameScoreSnapshot
from cv_core.db.models.nba.live_player_stats import LivePlayerStats
from cv_core.db.models.nba.player_game_stats import PlayerGameStats
from cv_core.db.models.nba.player_season_stats import PlayerSeasonStats
from cv_core.db.models.nba.players import Player
from cv_core.db.models.nba.teams import NBATeam
from schemas.common import ApiStatus
from services.nba.game_detail_service import GameDetailService

pytestmark = pytest.mark.integration

NIGHT = date(2026, 10, 20)
GAME = "0022600001"
TIP = datetime(2026, 10, 20, 19, 10)
STATS = dict(pts=0, reb=0, ast=0, stl=0, blk=0, tov=0, fgm=0, fga=0, fg3m=0, fg3a=0, ftm=0, fta=0)

@pytest.fixture(autouse=True)
def night(clean_tables, monkeypatch):
    db.execute_sql("TRUNCATE nba.game_play_feeds CASCADE")
    monkeypatch.setattr(settings, "nba_season", "2026-27")
    for team in ("DET", "BOS"):
        NBATeam.get_or_create(id=team, defaults={"name": team, "city": team, "conference": "East", "division": "Central"})
    # nba.games before the post-game run: still scheduled, no score.
    Game.create(game_id=GAME, game_date=NIGHT, season="2026-27", home_team="DET", away_team="BOS", status="scheduled")
    for pid, name in ((1, "Paul George"), (2, "Jaylen Brown"), (3, "A Rookie")):
        Player.create(id=pid, espn_id=9000 + pid, name=name, name_normalized=name.lower(), position="F")


def plays(*scored, over=0):
    """The game's plays, in the league's order: (period, team, player, points) each. `over`: a period whose end is in too."""
    GamePlayFeed.create(game_id=GAME, game_date=NIGHT, rev=1, final=True)
    if over:
        GamePlay.create(game_id=GAME, play_id=900, position=90_000, period=over, clock="PT00M00.00S", kind="period",
                        words="", points=0, home_score=0, away_score=0)
    for n, (period, team, player, points) in enumerate(scored, 1):
        GamePlay.create(game_id=GAME, play_id=n, position=n * 100, period=period, clock="PT05M00.00S", kind="2pt",
                        team=team, player_id=player, words="", points=points, home_score=0, away_score=0)


def get(day=NIGHT, game_id=GAME):
    return asyncio.run(GameDetailService.get_game(day, game_id))


def settled_line(pid, team, fpts, pts, **extra):
    return PlayerGameStats.create(player=pid, team=team, game=GAME, game_date=NIGHT,
                                  **{**STATS, "pts": pts, **extra}, fpts=fpts, min=30)


def live_line(pid, fpts, pts):
    return LivePlayerStats.create(player=pid, game_id=GAME, game_date=NIGHT, game_status=3, period=4,
                                  **{**STATS, "pts": pts}, fpts=fpts, min=0)


def snap(minute, home, away, status=2, period=1, clock="PT07M20.00S"):
    LiveGameScoreSnapshot.create(game_id=GAME, game_date=NIGHT, home_team="DET", away_team="BOS",
                                 home_score=home, away_score=away, period=period, game_clock=clock,
                                 game_status=status, captured_at=TIP + timedelta(minutes=minute))


def test_a_past_game_is_the_settled_game_log_with_the_score_by_period_from_its_plays():
    snap(130, 5, 6, status=3, period=4, clock="PT00M00.00S")
    plays((1, "DET", 3, 2), (1, "BOS", 1, 3), (2, "BOS", 1, 2), (4, "DET", 3, 3), (4, "BOS", 2, 1))
    settled_line(1, "BOS", fpts=72, pts=38, plus_minus=-4)
    settled_line(3, "DET", fpts=40, pts=20)
    settled_line(2, "BOS", fpts=40, pts=25)
    live_line(1, fpts=1, pts=1)   # last night's live read: not used once the game log has landed

    resp = get()

    assert resp.status == ApiStatus.SUCCESS
    data = resp.data
    # nba.games still has it scheduled: the last snapshot knows better.
    assert (data.game.status, data.game.away_score, data.game.home_score) == ("final", 6, 5)
    assert (data.game.period, data.game.game_clock) == (4, None)
    assert (data.home_periods, data.away_periods) == ([2, 0, 0, 3], [3, 2, 0, 1])
    assert data.lines_source == "settled"
    # By fantasy points, then points.
    assert [(line.player_name, line.team, line.fpts, line.min) for line in data.lines] == [
        ("Paul George", "BOS", 72, 30), ("Jaylen Brown", "BOS", 40, 30), ("A Rookie", "DET", 40, 30),
    ]
    assert data.lines[0].plus_minus == -4 and data.lines[0].espn_id == 9001


def test_the_score_by_period_goes_by_the_plays_own_points_and_ends_with_the_last_period_anybody_scored_in():
    """The league files some plays after the period's end, and one night's closing entry under a fifth period."""
    Game.update(status="final", home_score=2, away_score=4).where(Game.game_id == GAME).execute()
    plays((1, "DET", 3, 2), (2, "BOS", 1, 3), (1, "BOS", 1, 1), (2, None, None, 0), (5, None, None, 0))

    data = get().data

    assert (data.home_periods, data.away_periods) == ([2, 0], [1, 3])


@pytest.mark.parametrize("status", [2, 3])
@pytest.mark.parametrize(("period", "over", "home", "away"), [
    (1, 0, [11], [9]),              # the plays are the newer ones: the line ends where the score does
    (2, 0, [2, 9], [4, 5]),         # they trail the score by a few seconds: the last period makes up for it
    (3, 2, [2, 3, 6], [4, 1, 4]),   # a period with no play yet
    (3, 0, [], []),                 # they stopped before the period before it was over, so that one may be short
    (4, 2, [], []),                 # they stopped a whole period ago
])
def test_the_period_line_adds_up_to_the_score_or_is_left_out(status, period, over, home, away):
    snap(60, 11, 9, status=status, period=period)
    plays((1, "DET", 3, 2), (1, "BOS", 1, 4), (2, "DET", 3, 3), (2, "BOS", 1, 1), over=over)

    data = get().data

    assert (data.home_periods, data.away_periods) == (home, away)


def test_a_period_never_has_fewer_points_than_none():
    """The plays have a basket at the end of the first period that the score hasn't: the score still says 1."""
    snap(60, 1, 4, period=2)
    plays((1, "DET", 3, 2), (1, "BOS", 1, 4), over=1)

    assert get().data.home_periods == []


def test_the_game_log_closes_a_game_the_live_pipeline_never_saw_the_end_of():
    snap(60, 80, 77, period=3)
    Game.update(status="final", home_score=121, away_score=113).where(Game.game_id == GAME).execute()

    game = get().data.game

    assert (game.status, game.home_score, game.away_score, game.period) == ("final", 121, 113, None)


def test_a_settled_line_stored_before_its_game_was_is_placed_by_its_date_and_team():
    NBATeam.get_or_create(id="NYK", defaults={"name": "NYK", "city": "NYK", "conference": "East", "division": "Atlantic"})
    Player.create(id=4, espn_id=9004, name="Elsewhere Guard", name_normalized="elsewhere guard", position="G")
    settled_line(1, "BOS", fpts=72, pts=38)
    PlayerGameStats.create(player=3, team="DET", game=None, game_date=NIGHT, **STATS, fpts=40, min=30)
    PlayerGameStats.create(player=4, team="NYK", game=None, game_date=NIGHT, **STATS, fpts=50, min=30)  # another game
    PlayerGameStats.create(player=2, team="BOS", game=None, game_date=NIGHT - timedelta(days=2), **STATS, fpts=60, min=30)

    data = get().data

    assert data.lines_source == "settled"
    assert [(line.player_id, line.team) for line in data.lines] == [(1, "BOS"), (3, "DET")]


def test_before_the_game_log_lands_the_live_read_stands_in_with_the_team_each_player_plays_for():
    for pid in (1, 2):
        PlayerSeasonStats.upsert_season_stats(pid, NIGHT, "2026-27", {"gp": 1, "fpts": 40}, team_id="BOS")
    live_line(1, fpts=72, pts=38)
    live_line(2, fpts=40, pts=25)
    live_line(3, fpts=20, pts=10)
    # Paul George was traded this morning and the rookie has no season row; Jaylen Brown has no play yet.
    plays((1, "DET", 1, 2), (1, "DET", 3, 0))

    data = get().data

    assert data.lines_source == "live"
    assert [(line.player_id, line.team) for line in data.lines] == [(1, "DET"), (2, "BOS"), (3, "DET")]
    assert all(line.plus_minus is None for line in data.lines)


def test_without_plays_the_lines_still_come_and_the_period_line_is_empty():
    PlayerSeasonStats.upsert_season_stats(2, NIGHT, "2026-27", {"gp": 1, "fpts": 40}, team_id="BOS")
    live_line(2, fpts=40, pts=25)
    live_line(3, fpts=20, pts=10)

    resp = get()

    assert resp.status == ApiStatus.SUCCESS
    assert (resp.data.home_periods, resp.data.away_periods) == ([], [])
    assert resp.data.game.status == "scheduled"   # what nba.games says, with no snapshot to say more
    assert [(line.player_id, line.team) for line in resp.data.lines] == [(2, "BOS"), (3, None)]


def test_score_history_runs_from_the_tip_to_the_buzzer_and_keeps_only_the_ends_of_each_unchanged_run():
    for m in range(-20, 0):
        snap(m, 0, 0, status=1, period=None, clock=None)        # pre-tip polls
    for m in range(0, 5):
        snap(m, 8, 9)                                            # the feed held 9-8 for five polls
    snap(5, 19, 23, clock="PT03M24.00S")
    for m in range(6, 9):
        snap(m, 121, 113, status=3, period=4, clock=None)        # read until the box score settles

    history = get().data.score_history

    # The line ends where the game went final, not when the reads stopped.
    assert [(h.captured_at[11:16], h.away_score, h.home_score, h.game_status) for h in history] == [
        ("19:10", 9, 8, 2), ("19:14", 9, 8, 2), ("19:15", 23, 19, 2), ("19:16", 113, 121, 3),
    ]


def test_a_game_with_nothing_on_record_is_a_bare_game():

    data = get().data

    assert (data.lines, data.lines_source, data.score_history) == ([], None, [])


def test_a_game_on_another_night_or_an_unknown_id_is_not_found():

    assert get(day=NIGHT + timedelta(days=1)).status == ApiStatus.NOT_FOUND
    assert get(game_id="0022600099").status == ApiStatus.NOT_FOUND
