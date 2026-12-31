"""The Week desk's games of the teams its free agents play for (services/desks/week_desk.py `_games`):
one query for all of them, each game read from its own team's side."""

from datetime import date

import pytest

from cv_core.db.models.nba.games import Game
from cv_core.db.models.nba.teams import NBATeam
from services.sports import BASKETBALL
from services.desks.week_desk import _games

pytestmark = pytest.mark.integration

WEEK = BASKETBALL.days(date(2025, 12, 22), date(2025, 12, 28))


@pytest.fixture
def games(clean_tables):
    for team in ("DEN", "LAL", "BOS", "SAS"):
        NBATeam.get_or_create(id=team, defaults={"name": team, "city": team, "conference": "West",
                                                 "division": "Pacific"})

    def play(gid, day, away, home, status="scheduled"):
        Game.create(game_id=gid, game_date=day, season="2025-26", home_team=home, away_team=away, status=status)

    play("0022500401", date(2025, 12, 21), "DEN", "SAS", "final")        # before the week
    play("0022500402", date(2025, 12, 22), "DEN", "LAL", "in_progress")
    play("0022500403", date(2025, 12, 24), "BOS", "SAS")                 # neither team asked about
    play("0022500404", date(2025, 12, 28), "SAS", "DEN")
    play("0042500405", date(2025, 12, 27), "DEN", "BOS")                 # a playoff game counts for nobody
    play("0022500406", date(2025, 12, 29), "LAL", "DEN")                 # after it


def test_each_team_s_week_from_its_own_side(games):
    assert _games(BASKETBALL, ["DEN", "LAL"], WEEK) == {
        "DEN": [{"date": "2025-12-22", "home": False, "opponent": "LAL", "status": "in_progress"},
                {"date": "2025-12-28", "home": True, "opponent": "SAS", "status": "scheduled"}],
        "LAL": [{"date": "2025-12-22", "home": True, "opponent": "DEN", "status": "in_progress"}]}


def test_a_team_with_no_games_and_one_nobody_knows_have_none(games):
    assert _games(BASKETBALL, ["XXX"], WEEK) == {"XXX": []}
