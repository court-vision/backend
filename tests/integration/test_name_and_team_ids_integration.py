"""
Integration: `services.leagues.providers.identity.nba_ids_by_name_and_team` on the real tables. Yahoo
rosters reach the pricing engine by name (its ids share no namespace with ESPN's), so a name two
players in play share is settled by the NBA team the roster gives, against each one's latest season
row, as the stored-value lookups did before Rust plan step 7e. A shared name the team doesn't
settle stays unresolved: no id is better than another player's.
"""

from datetime import date

import pytest

from core.settings import settings
from cv_core.db.models.nba.player_season_stats import PlayerSeasonStats
from cv_core.db.models.nba.players import Player
from cv_core.db.models.nba.teams import NBATeam
from services.leagues.providers.identity import nba_ids_by_name, nba_ids_by_name_and_team

pytestmark = pytest.mark.integration

# The season row's stat columns, which the lookup never reads
_STATS = [f for f in PlayerSeasonStats._meta.sorted_field_names
          if f not in {"id", "player", "team", "season", "as_of_date", "gp", "created_at", "updated_at",
                       "pipeline_run_id"}]


def _season_row(pid, team, as_of):
    PlayerSeasonStats.create(player=pid, team=team, season=settings.nba_season, as_of_date=as_of, gp=10,
                             **{f: 0 for f in _STATS})


def _player(pid, name, team, as_of=date(2026, 12, 1)):
    Player.create(id=pid, name=name.title(), name_normalized=name)
    if team is not None:
        NBATeam.get_or_create(id=team, defaults={"name": team, "conference": "West", "division": "Southwest"})
        _season_row(pid, team, as_of)


def test_a_shared_name_resolves_by_the_team_and_a_lone_name_needs_none():
    _player(1641705, "victor wembanyama", "SAS")
    _player(1, "jalen williams", "OKC")
    _player(2, "jalen williams", "PHX")
    _player(3, "trade guy", "BOS", as_of=date(2026, 11, 1))
    _season_row(3, "SAS", date(2026, 12, 1))
    _player(4, "trade guy", "BOS")

    # name alone: the shared names are dropped
    assert nba_ids_by_name(["victor wembanyama", "jalen williams"]) == {"victor wembanyama": 1641705}

    found = nba_ids_by_name_and_team([
        ("victor wembanyama", None),          # one player by that name: no team needed
        ("jalen williams", "PHO"),            # Yahoo's spelling of Phoenix
        ("trade guy", "BOS"),                 # 3's latest row is on SAS now, so 4 is the one on BOS
    ])
    assert found == {"victor wembanyama": 1641705, "jalen williams": 2, "trade guy": 4}


def test_a_shared_name_the_team_doesn_t_settle_stays_unresolved():
    _player(1, "jalen williams", "OKC")
    _player(2, "jalen williams", "OKC")
    _player(5, "two names", "LAL")
    _player(6, "two names", None)                       # no season row

    assert nba_ids_by_name_and_team([("jalen williams", "OKC")]) == {}       # both on the team
    assert nba_ids_by_name_and_team([("jalen williams", None)]) == {}        # no team given
    assert nba_ids_by_name_and_team([("two names", "LAL"), ("nobody", "LAL")]) == {"two names": 5}
    assert nba_ids_by_name_and_team([]) == {}
