"""
The audit's rows 5 and 9 against real SQL: roster % with its weekly change
(`ownership_service.roster_pcts`, nba.player_ownership) and points left on the bench
(`bench_points._season`, the stored lineups of migration 0029).
"""

import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from cv_core.errors import BadRequestError, NotFoundError
from cv_core.db.models.leagues import League
from cv_core.db.models.lineup_snapshots import LineupSnapshot, LineupSnapshotPlayer
from cv_core.db.models.nba.player_ownership import PlayerOwnership
from cv_core.db.models.nba.players import Player
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from services.numbers import bench_points as bp
from services.leagues.lineup_snapshot_service import league_ref, public_league_info
from services.nba.ownership_service import roster_pcts

pytestmark = pytest.mark.integration

NIGHT = date(2026, 12, 7)
OPENING_NIGHT = date(2026, 10, 20)
MON, TUE, WED = date(2026, 11, 30), date(2026, 12, 1), date(2026, 12, 7)
PG, UT, BE, IR = 0, 11, 12, 13


def _player(nba_id, espn_id=None, name=None):
    Player.create(id=nba_id, espn_id=espn_id, name=name or f"P{nba_id}", name_normalized=(name or f"p{nba_id}").lower(),
                  created_at=datetime.utcnow(), updated_at=datetime.utcnow())


# ---- roster % -------------------------------------------------------------------------------


def test_roster_pcts_read_the_newest_night_and_the_week_before(integration_db):
    for pid in (1, 2, 3, 4):
        _player(pid)
    PlayerOwnership.create(player=1, snapshot_date=NIGHT - timedelta(days=8), rost_pct=10.0)
    PlayerOwnership.create(player=1, snapshot_date=NIGHT, rost_pct=30.0)
    # 2 is missing from the baseline night but was read two days before it: that reading stands in
    PlayerOwnership.create(player=3, snapshot_date=NIGHT - timedelta(days=8), rost_pct=50.0)
    PlayerOwnership.create(player=2, snapshot_date=NIGHT - timedelta(days=10), rost_pct=40.0)
    PlayerOwnership.create(player=2, snapshot_date=NIGHT, rost_pct=35.5)
    # 4 has only last night: no change is known
    PlayerOwnership.create(player=4, snapshot_date=NIGHT, rost_pct=5.0)

    as_of, rows = roster_pcts([1, 2, 3, 4, 99], 7)
    assert as_of == NIGHT
    assert rows == {1: (30.0, 20.0), 2: (35.5, -4.5), 4: (5.0, None)}         # 3 isn't on the newest night


def test_roster_pcts_with_no_snapshot_is_empty(integration_db):
    assert roster_pcts([1], 7) == (None, {})


# ---- bench points ---------------------------------------------------------------------------


OWNER = SimpleNamespace(
    team_id=7, user_id=42, league_id=None, league=None,
    league_info_json=json.dumps({"provider": "espn", "league_id": 1001, "team_name": "Goblins", "year": 2027}),
)
INFO = public_league_info(OWNER)
REF = league_ref(INFO)


def _stored(day, period, players, team_id=1, name="Goblins"):
    header = LineupSnapshot.create(
        provider="espn", provider_league_id="1001", season=2027, provider_team_id=team_id, team_name=name,
        scoring_period_id=(day - OPENING_NIGHT).days + 1, nba_date=day, matchup_period_id=period,
        opponent_provider_team_id=6, applied_stat_total=None, player_count=len(players),
    )
    for espn_id, slot, points, eligible in players:
        LineupSnapshotPlayer.create(snapshot=header, player_id=espn_id, player_name=f"Player {espn_id}",
                                    pro_team="SAS", default_position_id=5, lineup_slot_id=slot,
                                    eligible_slot_ids=list(eligible), applied_total=points)


@pytest.fixture
def two_weeks(integration_db):
    _player(1641705, 101, "Victor Wembanyama")
    _player(2, 102)
    guard = (PG, UT, BE, IR)
    # Week 8: Monday the bench outscored the starter by 20; Tuesday nothing was left
    _stored(MON, 8, [(101, BE, 50.0, guard), (102, PG, 30.0, guard), (103, IR, 60.0, guard)])
    _stored(TUE, 8, [(101, PG, 40.0, guard), (102, BE, None, guard)])
    # Week 9: the starter played, the bench didn't
    _stored(WED, 9, [(101, PG, 45.0, guard), (102, BE, 0.0, guard)])
    # Someone else's lineup in the same league is never read
    _stored(MON, 8, [(201, BE, 99.0, guard), (202, PG, 1.0, guard)], team_id=6, name="Franz")


def test_the_season_is_each_week_from_espns_own_points(two_weeks):
    season = bp._season(7, REF, INFO, {"PG": 1, "UT": 1}, None)
    assert season.slots_from_settings
    w8, w9 = season.weeks
    assert (w8.period, w8.counted, w8.best, w8.left) == (8, 70.0, 120.0, 50.0)   # Monday: 101 and 102 both start
    mon = w8.days[0]
    assert [s.espn_id for s in mon.should_have_started] == [101]                 # IR's 60 never counts
    assert mon.started_instead == ()                                              # UT was open: 102 kept his seat
    assert (w9.period, w9.left) == (9, 0.0)
    assert season.nba_ids == {101: 1641705, 102: 2}


def test_without_settings_the_slots_are_the_most_each_held(two_weeks):
    season = bp._season(7, REF, INFO, None, None)
    assert not season.slots_from_settings
    mon = season.weeks[0].days[0]
    assert (mon.counted, mon.best, mon.left) == (30.0, 50.0, 20.0)                # one PG seat seen: 101 for 102
    assert [s.espn_id for s in mon.started_instead] == [102]


def test_a_team_with_nothing_stored(integration_db):
    with pytest.raises(NotFoundError):
        bp._season(7, REF, INFO, {"PG": 1}, None)


def test_a_categories_league_is_refused_even_previewed_as_points(two_weeks):
    # The team's scoring preview changes how Court Vision shows it, not what ESPN stores
    user = User.create(email="wemby@example.com", clerk_user_id="user_wemby", created_at=datetime.utcnow())
    league = League.create(provider="espn", provider_league_id="1001", season=2027, scoring_type="categories")
    info = {"provider": "espn", "league_id": 1001, "team_name": "Goblins", "year": 2027, "scoring_preview": "points"}
    team = Team.create(user_id=user.user_id, team_identifier="1001Goblins", league_info=json.dumps(info), league=league)
    with pytest.raises(BadRequestError):
        bp._season(team.team_id, REF, INFO, {"PG": 1}, None)
    league.scoring_type = "points"
    league.save()
    assert bp._season(team.team_id, REF, INFO, {"PG": 1}, None).weeks


def test_stored_days_without_a_single_point_are_refused(two_weeks):
    LineupSnapshotPlayer.update(applied_total=None).execute()
    with pytest.raises(BadRequestError):
        bp._season(7, REF, INFO, {"PG": 1}, None)
