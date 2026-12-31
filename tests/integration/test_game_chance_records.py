"""Both teams' records before a game (`services/nba/game_chance.records`), against the real migrations:
the facts the features service turns into the home side's chance at each score snapshot."""

from datetime import date

import pytest

from cv_core.db.models.nba.games import Game
from cv_core.db.models.nba.teams import NBATeam
from services.nba.game_chance import records

pytestmark = pytest.mark.integration

NIGHT = date(2026, 12, 14)


@pytest.fixture(autouse=True)
def teams(clean_tables):
    for team in ("SAS", "LAC", "OKC"):
        NBATeam.get_or_create(id=team, defaults={"name": team, "city": team, "conference": "West", "division": "Pacific"})


def game(n, day, home, away, home_score, away_score, season="2026-27", status="final", kind="2"):
    """A game; `kind` is its id's season type digit (1 preseason, 2 regular, 4 playoffs), which sets it."""
    Game.create(game_id=f"00{kind}{season[2:4]}{n:05d}", game_date=day, season=season, home_team=home,
                away_team=away, home_score=home_score, away_score=away_score, status=status)


def test_each_side_counts_its_games_before_the_night_home_or_away():
    game(1, date(2026, 11, 1), "SAS", "LAC", 110, 100)      # SAS +10, LAC -10
    game(2, date(2026, 11, 3), "OKC", "SAS", 120, 101)      # SAS -19
    game(3, date(2026, 11, 5), "LAC", "OKC", 99, 98)        # LAC +1
    game(4, NIGHT, "SAS", "LAC", 80, 70, status="in_progress")   # the game itself
    game(5, date(2026, 12, 20), "LAC", "SAS", 100, 90)      # later: not counted even if final
    game(6, date(2026, 10, 4), "SAS", "LAC", 140, 90, kind="1")      # preseason
    game(7, date(2026, 11, 7), "SAS", "OKC", None, None, status="scheduled")

    got = records("2026-27", NIGHT, "SAS", "LAC")

    assert got["SAS"]["season"] == {"games": 2, "margin": -9.0}
    assert got["LAC"]["season"] == {"games": 2, "margin": -9.0}
    assert got["SAS"]["last_season"] is None and got["LAC"]["last_season"] is None


def test_last_season_counts_whole_and_a_team_with_no_games_is_even():
    game(11, date(2026, 3, 1), "SAS", "OKC", 100, 120, season="2025-26")
    game(12, date(2026, 4, 25), "SAS", "OKC", 100, 90, season="2025-26", kind="4")

    got = records("2026-27", NIGHT, "SAS", "LAC")

    assert got["SAS"] == {"season": {"games": 0, "margin": 0.0}, "last_season": {"games": 2, "margin": -10.0}}
    assert got["LAC"] == {"season": {"games": 0, "margin": 0.0}, "last_season": None}
