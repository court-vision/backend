"""A team renamed on ESPN is still the user's team (cv_core.espn_vocab.find_espn_team), and
resolving it brings the stored id and name up to date."""

import pytest

from schemas.common import LeagueInfo
from services.leagues.espn_service import EspnService

pytestmark = pytest.mark.unit

SWID = "{AAAAAAAA-1111-2222-3333-444444444444}"
TEAMS = [
    {"id": 3, "name": "Someone Else", "owners": ["{BBBBBBBB-1111-2222-3333-444444444444}"],
     "roster": {"entries": []}},
    {"id": 7, "name": "New Name", "owners": [SWID], "roster": {"entries": [{"playerId": 1}]}},
]


def test_resolve_team_brings_league_info_up_to_date():
    info = LeagueInfo(league_id=1, team_name="Old Name", year=2026, swid=SWID, espn_s2="x")
    assert EspnService.resolve_team(info, TEAMS)["id"] == 7
    assert (info.espn_team_id, info.team_name) == (7, "New Name")


@pytest.mark.parametrize("stored_id", [None, 7])
def test_resolve_team_keeps_id_when_found(stored_id):
    info = LeagueInfo(league_id=1, team_name="New Name", year=2026, espn_team_id=stored_id)
    assert EspnService.resolve_team(info, TEAMS)["id"] == 7
    assert info.espn_team_id == 7
