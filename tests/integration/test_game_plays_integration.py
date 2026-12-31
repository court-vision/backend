"""One game's plays (GET /v1/games/{date}/{game_id}/plays), against the real migrations."""

import asyncio
from datetime import date, datetime, timezone

import pytest

from db.base import db
from cv_core.db.models.nba.game_plays import GamePlay, GamePlayFeed
from cv_core.db.models.nba.games import Game
from cv_core.db.models.nba.teams import NBATeam
from schemas.common import ApiStatus
from services.nba.game_plays_service import GamePlaysService

pytestmark = pytest.mark.integration

NIGHT = date(2026, 12, 20)
GAME = "0022600400"
WEMBY = 1641705


@pytest.fixture(autouse=True)
def night(clean_tables):
    db.execute_sql("TRUNCATE nba.game_play_feeds CASCADE")
    for team in ("SAS", "WAS"):
        NBATeam.get_or_create(id=team, defaults={"name": team, "city": team, "conference": "East", "division": "Central"})
    Game.create(game_id=GAME, game_date=NIGHT, season="2026-27", home_team="SAS", away_team="WAS", status="final")


def play(play_id, position, game_id=GAME, **over):
    row = dict(game_id=game_id, play_id=play_id, position=position, period=1, clock="PT11M42.00S", kind="period",
               words="start of the first quarter", home_score=0, away_score=0)
    GamePlay.create(**{**row, **over})


def feed(rev, final=False, game_id=GAME):
    GamePlayFeed.create(game_id=game_id, game_date=NIGHT, rev=rev, final=final)


def get(day=NIGHT, game_id=GAME):
    return asyncio.run(GamePlaysService.get_plays(day, game_id))


def test_the_plays_come_back_in_the_games_order_whatever_their_numbers_say():
    feed(3, final=True)
    play(9, 400, words="end of the game", kind="game", period=4, home_score=2)
    play(12, 200, kind="2pt", team="SAS", player_id=WEMBY, player="V. Wembanyama", players=[WEMBY, 1629027],
         words="makes alley-oop dunk", note="2 pts, T. Young assist", made=True, points=2, home_score=2)
    play(2, 100)

    data = get().data

    assert (data.rev, data.final) == (3, True)
    assert [p.play_id for p in data.plays] == [2, 12, 9]
    dunk = data.plays[1]
    assert (dunk.player_id, dunk.player, dunk.words, dunk.made, dunk.points) == (
        WEMBY, "V. Wembanyama", "makes alley-oop dunk", True, 2)
    assert (data.plays[0].team, data.plays[0].made, data.plays[0].points) == (None, None, 0)


def test_a_play_says_when_it_happened():
    feed(1)
    at = datetime(2026, 12, 21, 1, 12, 33, tzinfo=timezone.utc)
    play(1, 1, happened_at=at), play(2, 2)

    data = get().data

    assert [p.happened_at for p in data.plays] == [at, None]
    # Sent with its zone, whichever one the database speaks in.
    assert datetime.fromisoformat(data.model_dump(mode="json")["plays"][0]["happened_at"]) == at


def test_only_the_games_own_plays_come_back():
    feed(1), feed(8, game_id="0022600401")
    play(1, 1), play(1, 1, game_id="0022600401"), play(2, 2, game_id="0022600401")

    data = get().data

    assert (data.rev, len(data.plays)) == (1, 1)


def test_a_game_nobody_has_read_yet_has_no_plays():
    resp = get()

    assert resp.status == ApiStatus.SUCCESS
    assert (resp.data.rev, resp.data.final, resp.data.plays) == (0, False, [])


@pytest.mark.parametrize("day,game_id", [(date(2026, 12, 21), GAME), (NIGHT, "0022699999")])
def test_a_game_that_is_not_on_that_date_is_not_found(day, game_id):
    resp = get(day, game_id)

    assert (resp.status, resp.data) == (ApiStatus.NOT_FOUND, None)


def test_a_games_plays_go_with_its_feed():
    feed(1)
    play(1, 1)

    db.execute_sql("DELETE FROM nba.game_play_feeds WHERE game_id = %s", (GAME,))

    assert GamePlay.select().count() == 0
