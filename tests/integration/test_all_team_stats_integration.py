"""Every team's stats in one read: the newest row of each, of the newest season only."""

import asyncio
from datetime import date
from decimal import Decimal

import pytest

from cv_core.db.models.nba.team_stats import TeamStats
from cv_core.db.models.nba.teams import NBATeam
from db.base import db
from schemas.common import ApiStatus
from services.nba.nba_team_stats_service import NBATeamStatsService

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def teams(clean_tables):
    db.execute_sql("TRUNCATE nba.team_stats RESTART IDENTITY")
    for team, conference in (("DEN", "West"), ("BOS", "East"), ("SAS", "West")):
        NBATeam.get_or_create(id=team, defaults={"name": team, "city": team, "conference": conference, "division": "Any"})
    yield
    db.execute_sql("TRUNCATE nba.team_stats RESTART IDENTITY")


def stats(team, day, season="2026-27", **values):
    TeamStats.create(team=team, as_of_date=day, season=season, **values)


def test_each_team_is_there_once_with_its_newest_row():
    stats("SAS", date(2026, 12, 29), w=26, l=8, off_rating=Decimal("118.0"))
    stats("SAS", date(2026, 12, 30), w=27, l=8, off_rating=Decimal("118.4"), def_rating=Decimal("108.2"))
    # Boston's last row is a day older than San Antonio's: it still counts.
    stats("BOS", date(2026, 12, 29), w=20, l=13)

    resp = asyncio.run(NBATeamStatsService.get_all_team_stats())

    assert resp.status == ApiStatus.SUCCESS
    assert resp.data.season == "2026-27"
    assert [(t.team, t.w, t.l, t.off_rating, t.def_rating) for t in resp.data.teams] == [
        ("BOS", 20, 13, None, None), ("SAS", 27, 8, 118.4, 108.2),
    ]


def test_a_team_that_has_not_played_yet_is_left_out_and_not_shown_with_last_years_record():
    stats("DEN", date(2026, 4, 12), season="2025-26", w=54, l=28)
    stats("SAS", date(2026, 4, 12), season="2025-26", w=60, l=22)
    stats("SAS", date(2026, 10, 20), w=1, l=0)

    resp = asyncio.run(NBATeamStatsService.get_all_team_stats())

    assert [(t.team, t.w, t.l) for t in resp.data.teams] == [("SAS", 1, 0)]


def test_with_nothing_stored_the_answer_is_an_empty_list():
    resp = asyncio.run(NBATeamStatsService.get_all_team_stats())

    assert (resp.status, resp.data.season, resp.data.teams) == (ApiStatus.SUCCESS, None, [])
