"""Home's league from our own copy (services/league_reader.py), against real tables: migration 0098's columns, and what
the pieces of the copy become when they are put back together."""

import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from cv_core.db.models.league_copies import LeagueCopy, LeagueCopyDay
from cv_core.db.models.leagues import League
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from schemas.flows import Told
from services import league_open, league_reader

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
                         teams=[{"id": 3, "roster": {"entries": []}}])       # dropped after today's first game

    async def a_look(command, key, message, *, seconds):
        # as the data platform stores what a page waited for: the periods ahead are owed (days_checked_at null)
        LeagueCopy.insert(league=league, version=2, scoring_period_id=70, answer={"teams": [{"id": 3, "name": "Goblins"}]},
                          read_as=team, checked_at=datetime.now(timezone.utc), days_checked_at=None,
                          free_agents=[{"id": 9, "status": "FREEAGENT"}], free_agents_etag='W/"1"').execute()
        return Told(due_at=datetime.now(timezone.utc))

    monkeypatch.setattr(league_reader.flows_client, "ask", a_look)
    monkeypatch.setattr(league_open.settings, "espn_year", 2027)
    league_reader.clear()
    owned = SimpleNamespace(user_id=user.user_id, team_id=team.team_id,
                            league=SimpleNamespace(id=league.id, provider="espn", season=2027))

    async def two_pages():
        first, second = await league_reader.read(owned), await league_reader.read(owned)     # which waits for no look
        return first, second, [await first.next_day(period) for period in (70, 71, 72)]

    first, second, days = asyncio.run(two_pages())
    assert first == second and first.version == 2 and first.most_owned(1) == [{"id": 9, "status": "FREEAGENT"}]
    assert first.payload == {"scoringPeriodId": 70, "teams": [{"id": 3, "name": "Goblins", "roster": roster}]}
    assert days == [None, {"scoringPeriodId": 71, "teams": [{"id": 3, "name": "Goblins", "roster": {"entries": []}}]}, None]
    assert datetime.now(timezone.utc) - first.checked_at < timedelta(minutes=1)
