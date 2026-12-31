"""
Integration: get_players (services/dime/player_cards.py), several players in one read, against the
real schema: the stat lines and box scores it returns, what it leaves out, and the parts beside
them (status, news, the draft market and ESPN's projection).
"""

import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from cv_core.nba_calendar import nba_date_et
from core.settings import settings
from cv_core.db.models.nba.draft_market import DraftMarket
from cv_core.db.models.nba.games import Game
from cv_core.db.models.nba.player_game_stats import PlayerGameStats
from cv_core.db.models.nba.player_injuries import PlayerInjury
from cv_core.db.models.nba.player_projections import PlayerProjection
from cv_core.db.models.nba.players import Player
from cv_core.db.models.nba.teams import NBATeam
from services.dime import player_cards, tools

pytestmark = [pytest.mark.integration]

SEASON, LAST = "2026-27", "2025-26"
LINE = {"fpts": 20, "pts": 10, "reb": 5, "ast": 2, "stl": 1, "blk": 1, "tov": 1,
        "min": 25, "fgm": 4, "fga": 8, "fg3m": 1, "fg3a": 3, "ftm": 1, "fta": 2}
WEMBY, ROOKIE = 401, 402


def run(raw):
    outcome = asyncio.run(tools.run_tool("get_players", raw, ctx=tools.ToolContext(user_id=1)))
    assert not outcome.is_error, outcome.content
    return json.loads(outcome.content)


def _played(pid, day, n, season, **line):
    gid = f"00226{n:05d}" if season == SEASON else f"00225{n:05d}"
    Game.create(game_id=gid, game_date=day, season=season, home_team="SAS", away_team="BOS",
                status="final", season_type="regular")
    PlayerGameStats.create(player=pid, team="SAS", game_date=day, game=gid, season=season, season_type="regular",
                           **{**LINE, **line})


@pytest.fixture
def players(integration_db, monkeypatch):
    monkeypatch.setattr(settings, "nba_season", SEASON)
    for abbrev in ("SAS", "BOS"):
        NBATeam.get_or_create(id=abbrev, defaults={"name": abbrev, "city": abbrev,
                                                   "conference": "West", "division": "Southwest"})
    Player.create(id=WEMBY, name="Victor Wembanyama", name_normalized="victor wembanyama", position="C")
    Player.create(id=ROOKIE, name="New Rookie", name_normalized="new rookie", position="G")
    _played(WEMBY, date(2026, 1, 5), 1, LAST, pts=30)
    # Twelve games this season: ten at ten points, then the last two at 40 and 0-for-0 from the line
    for i in range(12):
        late = i >= 10
        _played(WEMBY, date(2026, 11, 1) + timedelta(days=i), 100 + i, SEASON,
                pts=40 if late else 10, fgm=8 if late else 4, ftm=0 if late else 1, fta=0 if late else 2)
    PlayerProjection.create(player=WEMBY, season=SEASON, source="espn", as_of_date=date(2026, 10, 1), projected_gp=70,
                            **{k: v for k, v in LINE.items() if k != "fpts"})
    DraftMarket.create(player=WEMBY, season=SEASON, source="espn", as_of_date=date(2026, 10, 1), adp=1.5)
    PlayerInjury.create(player=WEMBY, status="Out", injury_type="Ankle", injury_detail="sprain",
                        report_date=nba_date_et())
    return None


def _lines(card):
    return {row[0]: dict(zip(player_cards.LINE_COLUMNS, row)) for row in card["lines"]}


def test_a_card_holds_the_season_the_recent_games_last_season_and_the_projection(players):
    out = run({"player_ids": [WEMBY], "games": 3})
    assert out["line_columns"] == list(player_cards.LINE_COLUMNS)
    [card] = out["players"]
    lines = _lines(card)
    assert list(lines) == ["season", "last_10", "last_5", "last_season", "projected"]
    assert (lines["season"]["games"], lines["season"]["pts"]) == (12, 15.0)
    assert lines["last_5"]["pts"] == 22.0 and lines["last_season"]["pts"] == 30.0
    # Makes over attempts across the games, never an average of each game's rate
    assert lines["season"]["fg_pct"] == round(56 / 96, 3) and lines["season"]["ft_pct"] == 0.5
    # The projection's fantasy points are on the formula every stored fpts uses
    assert lines["projected"]["games"] == 70 and lines["projected"]["fpts"] > 0
    assert (card["name"], card["team"], card["adp"]) == ("Victor Wembanyama", "SAS", 1.5)
    assert card["status"]["injury"] == "Out: Ankle sprain"
    # Newest first, under one list of column names
    games = [dict(zip(out["game_columns"], g)) for g in card["games"]]
    assert [g["date"] for g in games] == ["2026-11-12", "2026-11-11", "2026-11-10"]
    assert (games[0]["pts"], games[0]["fg"], games[0]["opponent"]) == (40, "8/8", "BOS")


def test_several_players_come_back_in_the_order_asked_and_a_silent_part_is_left_out(players):
    _played(ROOKIE, date(2026, 11, 20), 200, SEASON)
    out = run({"player_ids": [ROOKIE, WEMBY, ROOKIE], "games": 0})
    assert [p["player_id"] for p in out["players"]] == [ROOKIE, WEMBY]
    rookie = out["players"][0]
    # One game: no last ten or five, no last season, no projection, no draft cost, nothing reported
    assert list(_lines(rookie)) == ["season"] and "adp" not in rookie and "news" not in rookie
    assert rookie["status"] is None
    assert "game_columns" not in out and "games" not in rookie


def test_an_unknown_id_is_named_and_one_alone_is_an_error(players):
    out = run({"player_ids": [WEMBY, 999]})
    assert len(out["players"]) == 1 and "999" in out["notes"][0]
    outcome = asyncio.run(tools.run_tool("get_players", {"player_ids": [999]}))
    assert outcome.is_error and "999" in outcome.content


def _broken(*_a, **_k):
    raise RuntimeError("down")


def test_a_status_that_cannot_be_read_is_said_rather_than_shown_as_healthy(players, monkeypatch):
    monkeypatch.setattr(player_cards.news_service, "_verdict", _broken)
    out = run({"player_ids": [WEMBY]})
    assert "status" not in out["players"][0]
    assert any("Status couldn't be read" in n for n in out["notes"])
    assert _lines(out["players"][0])["season"]["games"] == 12


def test_news_that_cannot_be_read_leaves_the_status_in_place(players, monkeypatch):
    monkeypatch.setattr(player_cards.news_service, "_latest", _broken)
    out = run({"player_ids": [WEMBY]})
    assert out["players"][0]["status"]["injury"] == "Out: Ankle sprain"
    assert out["notes"] == ["News and projection notes couldn't be read just now."]


def test_roster_shares_and_prices_that_cannot_be_read_are_named(players, monkeypatch):
    async def no_league(_team):
        raise RuntimeError("league settings unreadable")

    monkeypatch.setattr("services.nba.ownership_service.roster_pcts", _broken)
    monkeypatch.setattr(tools, "load_owned_league_info", no_league)
    monkeypatch.setattr(tools, "ensure_team_owned", lambda team_id, user_id: SimpleNamespace(
        team_id=team_id, user_id=user_id))
    out = run({"player_ids": [WEMBY], "team_id": 22})
    assert sorted(out["notes"]) == ["Rest-of-season prices couldn't be read just now.",
                                    "Roster % couldn't be read just now."]
    assert _lines(out["players"][0])["season"]["games"] == 12


def test_a_team_that_is_not_the_users_is_still_refused(players, monkeypatch):
    monkeypatch.setattr(tools, "ensure_team_owned", lambda team_id, user_id: None)
    outcome = asyncio.run(tools.run_tool("get_players", {"player_ids": [WEMBY], "team_id": 22},
                                         ctx=tools.ToolContext(user_id=1)))
    assert outcome.is_error and "not one of the user's teams" in outcome.content


def test_a_box_score_stored_before_its_game_was_scheduled_counts_in_the_season_of_its_date(players):
    PlayerGameStats.create(player=WEMBY, team="SAS", game_date=date(2026, 11, 14), **{**LINE, "pts": 53})
    PlayerGameStats.create(player=WEMBY, team="SAS", game_date=date(2026, 1, 7), **{**LINE, "pts": 10})
    PlayerGameStats.create(player=WEMBY, team="SAS", game_date=date(2025, 7, 31), **LINE)  # two seasons back
    [card] = (out := run({"player_ids": [WEMBY], "games": 1}))["players"]
    lines = _lines(card)
    assert (lines["season"]["games"], lines["season"]["pts"]) == (13, round((180 + 53) / 13, 1))
    assert (lines["last_season"]["games"], lines["last_season"]["pts"]) == (2, 20.0)
    newest = dict(zip(out["game_columns"], card["games"][0]))
    assert (newest["date"], newest["opponent"], newest["pts"]) == ("2026-11-14", None, 53)


def test_a_projection_with_a_stat_missing_works_nothing_out_from_it(players):
    PlayerProjection.create(player=ROOKIE, season=SEASON, source="espn", as_of_date=date(2026, 10, 1), projected_gp=60,
                            **{k: v for k, v in LINE.items() if k not in ("fpts", "ast", "fgm")})
    line = _lines(run({"player_ids": [ROOKIE]})["players"][0])["projected"]
    assert (line["pts"], line["ast"], line["fpts"], line["fg_pct"], line["ft_pct"]) == (10.0, None, None, None, 0.5)


def test_a_five_player_read_is_far_smaller_than_one_read_each(players):
    ids = [WEMBY]
    for n in range(4):
        Player.create(id=500 + n, name=f"Player {n}", name_normalized=f"player {n}", position="F")
        for i in range(12):
            _played(500 + n, date(2026, 11, 1) + timedelta(days=i), 1000 + n * 100 + i, SEASON)
        ids.append(500 + n)
    together = len(json.dumps(run({"player_ids": ids, "games": 5})))
    apart = 0
    for pid in ids:
        for name, raw in (("get_player_stats", {"player_id": pid}), ("get_player_status", {"player_id": pid}),
                          ("get_game_log", {"player_id": pid})):
            apart += len(asyncio.run(tools.run_tool(name, raw)).content)
    assert together < apart / 2
