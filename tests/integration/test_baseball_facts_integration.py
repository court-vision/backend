"""Baseball's facts off its own tables (`mlb.*`, services/sports/baseball.py): the day's games by the clock, two
of them on a day, who is named to start, and what a player did."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest
from freezegun import freeze_time

from cv_core.db.models.mlb import Game, Player, PlayerGame, Starter
from cv_core.db.models.mlb.games import FINAL, OFF, ON, TO_COME
from services.sports import BASEBALL

pytestmark = pytest.mark.integration

DAY, NEXT = dt.date(2026, 5, 9), dt.date(2026, 5, 10)
NOW = dt.datetime(2026, 5, 9, 21, 0)                            # 5 PM in New York


def at(hour: int, minute: int = 0, day: dt.date = DAY) -> dt.datetime:
    return dt.datetime.combine(day, dt.time(hour, minute), dt.timezone.utc)


def game(number: int, away: str, home: str, starts_at: dt.datetime | None, status: int, day: dt.date = DAY) -> None:
    Game.create(id=number, season=2026, scoring_period=46, day=day, starts_at=starts_at, home_team=home, away_team=away,
                status=status)


@pytest.fixture(autouse=True)
def saturday(integration_db):
    def empty():
        integration_db.execute_sql("truncate mlb.games, mlb.players, mlb.player_games, mlb.starters cascade")

    empty()
    game(1, "TB", "BOS", at(17), FINAL)
    game(3, "MIN", "CLE", at(22, 40), TO_COME)
    game(2, "MIN", "CLE", at(17, 10), ON)                       # the first of two, and the table is behind
    game(4, "SF", "LAD", at(20, 10), TO_COME)                   # begun, by its hour
    game(5, "SEA", "HOU", None, TO_COME)
    game(6, "NYY", "BAL", at(17), OFF)
    game(7, "TB", "BOS", at(17, day=NEXT), TO_COME, NEXT)
    with freeze_time(NOW):
        yield
    empty()


def test_the_days_games_go_by_the_clock_and_a_rained_out_one_isnt_there():
    games = BASEBALL.games([DAY])[DAY]
    assert [(g.away_team_id, g.home_team_id, g.game_status, g.meetings) for g in games] == [
        ("TB", "BOS", FINAL, 1), ("MIN", "CLE", ON, 2), ("SF", "LAD", ON, 1), ("MIN", "CLE", TO_COME, 2),
        ("SEA", "HOU", TO_COME, 1)]
    assert (games[0].start_time_et, games[0].game_date, games[4].start_time_et) == (dt.time(13), DAY, None)
    with freeze_time(at(22, 30)):                               # no game goes on for five hours
        assert BASEBALL.games([DAY])[DAY][1].game_status == FINAL


def test_what_is_left_of_a_teams_day_is_of_both_its_games():
    left = BASEBALL.shares_left(DAY)
    assert "HOU" not in left and left["BOS"] == 0.0
    assert left["LAD"] == pytest.approx(1 - 50 / 165)
    assert left["CLE"] == pytest.approx((0.0 + 1.0) / 2)        # 3 hours 50 minutes in, the first is as good as over


def test_a_starter_is_whom_espn_named_last():
    for player, said_at, status in [(10, at(1), "PROBABLE"), (11, at(1), "PROBABLE"), (11, at(2), "NOTSTARTING"),
                                    (12, at(1), None), (12, at(2), "PROBABLE")]:
        Starter.create(game_id=4, player_id=player, said_at=said_at, status=status)
    Starter.create(game_id=7, player_id=13, said_at=at(1), status="PROBABLE")
    Starter.create(game_id=6, player_id=14, said_at=at(1), status="PROBABLE")       # rained out
    assert BASEBALL.starters([DAY, NEXT]) == {DAY: {10, 12}, NEXT: {13}}
    assert BASEBALL.starters([NEXT]) == {NEXT: {13}}


def test_a_starters_day_is_his_own_game_of_the_two():
    for player, number in [(20, 2), (21, 3)]:
        Starter.create(game_id=number, player_id=player, said_at=at(1), status="PROBABLE")
    team = [SimpleNamespace(player_id=i, position=position, team="CLE") for i, position in [(20, "SP"), (21, "SP"), (22, "C")]]
    assert BASEBALL.work_left(team, DAY, {}) == pytest.approx({20: 0.0, 21: 1.0, 22: 0.5})


def test_a_day_adds_up_a_players_two_games():
    Player.create(id=10, name="Player 10", name_normalized="player 10", position="SS")
    PlayerGame.create(player_id=10, game_id=2, day=DAY, team="CLE", line={"ab": 4, "h": 1})
    PlayerGame.create(player_id=10, game_id=3, day=DAY, team="CLE", line={"ab": 3, "h": 2, "hr": 1})
    (row,) = BASEBALL.box_scores([10, 11], [DAY, NEXT]).values()
    assert row.line == {"ab": 7, "h": 3, "hr": 1}
    assert BASEBALL.named([10, 11]) == {10: (10, "Player 10")}


def test_an_average_is_per_game_of_his_team_since_his_first():
    """So one who sits out every other day has half of it, and one called up in June didn't sit out April."""
    first = dt.date(2026, 5, 1)
    for i in range(6):
        day = first + dt.timedelta(days=i)
        game(100 + i, "TB", "BOS", None, FINAL, day)
        if i % 2 == 0:
            PlayerGame.create(player_id=10, game_id=100 + i, day=day, team="BOS", line={"ab": 4, "h": 1})
        if i >= 3:
            PlayerGame.create(player_id=11, game_id=100 + i, day=day, team="BOS", line={"ab": 4, "h": 2})
    season = BASEBALL.averages([10, 11, 12])                    # game 1, of the 9th, is one that both sat out
    assert dict(season[10]) == pytest.approx({"ab": 12 / 7, "h": 3 / 7})
    assert dict(season[11]) == pytest.approx({"ab": 12 / 4, "h": 6 / 4})
    assert 12 not in season
    lately = BASEBALL.averages([10, 11], 5)                     # from the 4th on: he played on the 5th
    assert dict(lately[10]) == pytest.approx({"ab": 4 / 3, "h": 1 / 3})
    assert BASEBALL.averages([]) == {}


def test_a_traded_players_average_goes_by_the_games_of_the_team_he_was_on():
    first = dt.date(2026, 5, 1)
    for i in range(6):
        day = first + dt.timedelta(days=i)
        game(100 + i, "TB", "BOS", None, FINAL, day)
        game(200 + i, "SF", "LAD", None, FINAL, day)
        if i % 2 == 0:                                          # traded on the 3rd
            team, number = ("BOS", 100 + i) if i < 2 else ("LAD", 200 + i)
            PlayerGame.create(player_id=10, game_id=number, day=day, team=team, line={"ab": 4, "h": 1})
    # two of Boston's, and Los Angeles' four since the 3rd
    assert dict(BASEBALL.averages([10])[10]) == pytest.approx({"ab": 12 / 6, "h": 3 / 6})
