"""An NBA team's roster as Scout reads it, over a real database (services/nba/nba_team_roster_service.py)."""

from datetime import date, timedelta

import pytest

from core.settings import settings
from cv_core.db.models.nba.player_injuries import PlayerInjury
from cv_core.db.models.nba.player_season_stats import PlayerSeasonStats
from cv_core.db.models.nba.players import Player
from cv_core.db.models.nba.teams import NBATeam
from cv_core.nba_calendar import nba_date_et
from services.nba.nba_team_roster_service import NBATeamRosterService

pytestmark = pytest.mark.integration

SEASON = "2026-27"
HURT, UNDATED, PLAYS = 931_001, 931_002, 931_003


def test_a_hurt_player_carries_the_day_he_is_expected_back(integration_db, monkeypatch):
    monkeypatch.setattr(settings, "nba_season", SEASON, raising=False)
    NBATeam.get_or_create(id="DEN", defaults={"name": "Denver Nuggets", "conference": "West", "division": "Northwest"})
    for pid in (HURT, UNDATED, PLAYS):
        Player.create(id=pid, espn_id=pid - 900_000, name=f"P{pid}", name_normalized=f"p{pid}", position="C")
        PlayerSeasonStats.create(player=pid, team="DEN", season=SEASON, as_of_date=date(2026, 12, 30), gp=10,
                                 fpts=300, pts=200, reb=50, ast=50, stl=10, blk=10, tov=20, min=300, fgm=80, fga=160,
                                 fg3m=20, fg3a=60, ftm=20, fta=25)
    back = nba_date_et() + timedelta(days=60)
    PlayerInjury.upsert_injury(HURT, nba_date_et(), "Out", injury_type="Ankle", expected_return=back)
    PlayerInjury.upsert_injury(UNDATED, nba_date_et(), "Questionable", injury_type="Knee")

    roster = NBATeamRosterService.get_team_roster.__wrapped__("DEN").data.players

    assert {p.player_id: (p.injury_status, p.expected_return) for p in roster} == {
        HURT: ("Out", back), UNDATED: ("Questionable", None), PLAYS: (None, None)}
