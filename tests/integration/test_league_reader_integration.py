"""A page's league from our own copy (services/leagues/league_reader.py), against real tables: migration 0101's columns, and what
the pieces of the copy become when they are put back together."""

import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from core import inflight
from cv_core.db.models.league_copies import LeagueCopy, LeagueCopyDay, LeagueReader
from cv_core.db.models.leagues import League
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from services.leagues import league_open, league_reader

pytestmark = pytest.mark.integration


def test_a_team_s_league_is_read_from_the_copy_once_a_look_has_stored_it(clean_tables, monkeypatch):
    user = User.create(email="copy@courtvision.dev", clerk_user_id="user_copy", created_at=datetime.utcnow())
    league = League.create(provider="espn", provider_league_id="1", season=2027, name="L", scoring_type="points", categories=[],
                           point_weights={}, matchup_periods={}, roster_slots={}, raw_settings={},
                           settings_synced_at=datetime.utcnow())
    team = Team.create(user_id=user.user_id, team_identifier="1T", league_info="{}", league=league)
    roster = {"entries": [{"playerId": 5104157, "lineupSlotId": 0, "playerPoolEntry": {"player": {"fullName": "Wemby"}}}]}
    LeagueCopyDay.create(league=league, scoring_period_id=70, starts_on=date(2026, 12, 28), version=2,
                         teams=[{"id": 3, "roster": roster}])
    LeagueCopyDay.create(league=league, scoring_period_id=71, starts_on=date(2026, 12, 29), version=2,
                         teams=[{"id": 3, "roster": {"entries": []}}, {"id": 4, "roster": roster}])     # traded for the day after
    LeagueCopyDay.create(league=league, scoring_period_id=72, starts_on=date(2026, 12, 30), version=1,
                         teams=[{"id": 3, "roster": roster}])

    monkeypatch.setattr(league_open.settings, "espn_year", 2027)
    monkeypatch.setattr(inflight, "_learned_at", datetime.now(timezone.utc) - timedelta(hours=1))   # no write a moment ago
    owned = SimpleNamespace(user_id=user.user_id, team_id=team.team_id, league_id=league.id,
                            league=SimpleNamespace(id=league.id, provider="espn", season=2027))

    assert asyncio.run(league_reader.read(owned)) is None       # nobody had it open: the page reads ESPN itself
    assert asyncio.run(league_reader.version(owned)) is None

    # as the data platform stores a look that found a manager's move: the periods ahead are owed (days_checked_at null)
    LeagueCopy.insert(league=league, version=2, scoring_period_id=70, answer={"teams": [{"id": 3, "name": "Goblins"}, {"id": 4}]},
                      read_as=team, checked_at=datetime.now(timezone.utc), days_checked_at=None,
                      free_agents=[{"id": 9, "status": "FREEAGENT"}], free_agents_etag='W/"1"').execute()

    async def a_page():
        league = await league_reader.read(owned)
        assert league is not None
        return league, [await league.day(period, 3) for period in (70, 71, 72, 73)]

    first, [today, tomorrow, owed, unkept] = asyncio.run(a_page())
    assert first.version == 2 and first.most_owned(1) == [{"id": 9, "status": "FREEAGENT"}]
    assert today == first.payload == {"scoringPeriodId": 70, "teams": [{"id": 3, "name": "Goblins", "roster": roster}, {"id": 4}]}
    assert tomorrow == {"scoringPeriodId": 71, "teams": [{"id": 3, "name": "Goblins", "roster": {"entries": []}}, {"id": 4}]}
    assert owed is None and unkept is None
    assert datetime.now(timezone.utc) - first.checked_at < timedelta(minutes=1)

    second = Team.create(user_id=user.user_id, team_identifier="2T", league_info="{}", league=league)     # in the same league
    elsewhere = SimpleNamespace(user_id=user.user_id, team_id=second.team_id, league_id=None)
    assert asyncio.run(league_reader.versions(user.user_id)) == {league.id: 2}
    assert [asyncio.run(league_reader.version(t)) for t in (owned, elsewhere)] == [2, None]
    assert asyncio.run(league_reader.versions(user.user_id + 1)) == {}

    LeagueCopy.update(days_checked_at=datetime.now(timezone.utc)).execute()      # ESPN has been asked about the days ahead
    later = asyncio.run(first.day(72, 3))
    assert later is not None and later["teams"] == [{"id": 3, "name": "Goblins", "roster": roster}, {"id": 4}]


@pytest.mark.parametrize("reads, ago, drawn", [
    (None, None, False),                    # nobody has asked ESPN about their sign-in yet
    (True, timedelta(minutes=59), True),
    (True, timedelta(minutes=61), False),   # too long ago to go by
    (False, timedelta(minutes=1), False),
])
def test_another_account_in_the_league_gets_the_copy_once_espn_took_its_sign_in(clean_tables, monkeypatch, reads, ago, drawn):
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(league_open.settings, "espn_year", 2027)
    monkeypatch.setattr(inflight, "_learned_at", now - timedelta(hours=1))
    league = League.create(provider="espn", provider_league_id="1", season=2027, name="L", scoring_type="points", categories=[],
                           point_weights={}, matchup_periods={}, roster_slots={}, raw_settings={},
                           settings_synced_at=datetime.utcnow())
    theirs, ours = [Team.create(user_id=User.create(email=f"{who}@courtvision.dev", clerk_user_id=who, created_at=datetime.utcnow()),
                                team_identifier=who, league_info="{}", league=league) for who in ("theirs", "ours")]
    LeagueCopyDay.create(league=league, scoring_period_id=70, starts_on=date(2026, 12, 28), version=1, teams=[])
    LeagueCopy.insert(league=league, version=1, scoring_period_id=70, answer={"teams": []}, read_as=theirs, checked_at=now).execute()
    if reads is not None:
        LeagueReader.insert(team=ours, league=league, reads=reads, asked_at=now - ago).execute()

    def page(team):
        return asyncio.run(league_reader.read(SimpleNamespace(
            user_id=team.user_id_id, team_id=team.team_id, league_id=league.id,
            league=SimpleNamespace(id=league.id, provider="espn", season=2027))))

    assert page(theirs) is not None and (page(ours) is not None) == drawn
