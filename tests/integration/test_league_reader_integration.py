"""A page's league from our own copy (services/leagues/league_reader.py), against real tables: migration 0101's columns, and what
the pieces of the copy become when they are put back together."""

import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from cv_core.db.models.league_copies import LeagueCopy, LeagueCopyDay, LeagueReader
from cv_core.db.models.leagues import League
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from db.models.roster_moves import RosterMove
from services.leagues import league_open, league_reader
from services.moves import move_door

pytestmark = pytest.mark.integration


def test_a_team_s_league_is_read_from_the_copy_once_a_look_has_stored_it(clean_tables, monkeypatch):
    user, league = a_user("copy"), a_league()
    team = Team.create(user_id=user.user_id, team_identifier="1T", league_info="{}", league=league)
    roster = {"entries": [{"playerId": 5104157, "lineupSlotId": 0, "playerPoolEntry": {"player": {"fullName": "Wemby"}}}]}
    LeagueCopyDay.create(league=league, scoring_period_id=70, starts_on=date(2026, 12, 28), version=2,
                         teams=[{"id": 3, "roster": roster}])
    LeagueCopyDay.create(league=league, scoring_period_id=71, starts_on=date(2026, 12, 29), version=2,
                         teams=[{"id": 3, "roster": {"entries": []}}, {"id": 4, "roster": roster}])     # traded for the day after
    LeagueCopyDay.create(league=league, scoring_period_id=72, starts_on=date(2026, 12, 30), version=1,
                         teams=[{"id": 3, "roster": roster}])

    monkeypatch.setattr(league_open.settings, "espn_year", 2027)
    owned = SimpleNamespace(user_id=user.user_id, team_id=team.team_id, league_id=league.id,
                            league=SimpleNamespace(id=league.id, provider="espn", season=2027))

    assert asyncio.run(league_reader.read(owned)) is None       # nobody had it open: the page reads ESPN itself
    assert asyncio.run(league_reader.mark(team.team_id)) == "version None, moved None"

    # as the data platform stores a look that found a manager's move: the periods ahead are owed (days_checked_at null)
    LeagueCopy.insert(league=league, version=2, scoring_period_id=70, answer={"teams": [{"id": 3, "name": "Goblins"}, {"id": 4}]},
                      read_as=team, checked_at=datetime.now(timezone.utc), days_checked_at=None,
                      free_agents=[{"id": 9, "status": "FREEAGENT"}], free_agents_etag='W/"1"').execute()

    async def a_page():
        league = await league_reader.read(owned)
        assert league is not None
        return league, [await league.day(period, 3) for period in (70, 71, 72, 73)]

    first, [today, tomorrow, owed, unkept] = asyncio.run(a_page())
    assert first.mark == "version 2, moved None" and first.most_owned(1) == [{"id": 9, "status": "FREEAGENT"}]
    assert today == first.payload == {"scoringPeriodId": 70, "teams": [{"id": 3, "name": "Goblins", "roster": roster}, {"id": 4}]}
    assert tomorrow == {"scoringPeriodId": 71, "teams": [{"id": 3, "name": "Goblins", "roster": {"entries": []}}, {"id": 4}]}
    assert owed is None and unkept is None
    assert datetime.now(timezone.utc) - first.checked_at < timedelta(minutes=1)

    LeagueCopy.update(days_checked_at=datetime.now(timezone.utc)).execute()      # ESPN has been asked about the days ahead
    later = asyncio.run(first.day(72, 3))
    assert later is not None and later["teams"] == [{"id": 3, "name": "Goblins", "roster": roster}, {"id": 4}]


def a_league(number: str = "1") -> League:
    return League.create(provider="espn", provider_league_id=number, season=2027, name="L", scoring_type="points", categories=[],
                         point_weights={}, matchup_periods={}, roster_slots={}, raw_settings={},
                         settings_synced_at=datetime.utcnow())


def a_user(who: str) -> User:
    return User.create(email=f"{who}@courtvision.dev", clerk_user_id=who, created_at=datetime.utcnow())


def a_move(team: Team, seconds_ago: float) -> int:
    """One that was sent then, and that nobody has heard of since."""
    log_id = move_door._note(team.user_id_id, team.team_id, date(2026, 12, 28), 70, "manual", [], None)
    RosterMove.update(created_at=datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).where(RosterMove.id == log_id).execute()
    return log_id


def test_a_move_ends_what_was_kept_of_its_league_alone_for_everybody_in_it(clean_tables):
    mine, theirs, alone = a_user("mine"), a_user("theirs"), a_user("alone")
    league, other = a_league("1"), a_league("2")
    ours, rival, elsewhere, unsaved = [
        Team.create(user_id=user, team_identifier=name, league_info="{}", league=in_) for user, name, in_ in
        ((mine, "ours", league), (theirs, "rival", league), (mine, "elsewhere", other), (alone, "unsaved", None))]
    LeagueCopy.insert(league=league, version=2, scoring_period_id=70, answer={"teams": []}, read_as=ours,
                      checked_at=datetime.now(timezone.utc)).execute()

    def marks() -> dict[int, str]:
        return {**asyncio.run(league_reader.marks(mine.user_id)), **asyncio.run(league_reader.marks(theirs.user_id)),
                **asyncio.run(league_reader.marks(alone.user_id))}

    before = marks()
    assert before == {ours.team_id: "version 2, moved None", rival.team_id: "version 2, moved None",
                      elsewhere.team_id: "version None, moved None", unsaved.team_id: "version None, moved None"}

    sent = a_move(rival, seconds_ago=60)
    during = marks()
    assert during[ours.team_id] == during[rival.team_id] != before[ours.team_id]
    assert (during[elsewhere.team_id], during[unsaved.team_id]) == (before[elsewhere.team_id], before[unsaved.team_id])

    move_door._took(sent, 200)                      # ESPN has it, and then it shows
    taken = marks()[ours.team_id]
    move_door._settle(sent, "applied")
    shown = marks()[ours.team_id]
    assert len({during[ours.team_id], taken, shown}) == 3 and asyncio.run(league_reader.mark(rival.team_id)) == shown

    refused = a_move(ours, seconds_ago=0)
    assert marks()[ours.team_id] != shown
    move_door._settle(refused, "rejected")          # ESPN said no: nothing has changed, and what was kept is as good as it was
    assert marks()[ours.team_id] == shown

    a_move(unsaved, seconds_ago=0)                  # a team whose league isn't stored has its own moves
    assert marks()[unsaved.team_id] != before[unsaved.team_id] and marks()[ours.team_id] == shown


@pytest.mark.parametrize("heard, asked, drawn", [
    (True, -1, False), (True, 1.5, False), (True, 2.5, True),
    (False, 2.5, True)])        # one that nobody hears of again, cut while it was being sent, holds the league no longer
def test_a_league_is_drawn_from_the_copy_again_once_espn_was_asked_after_the_move(clean_tables, monkeypatch, heard, asked, drawn):
    monkeypatch.setattr(league_open.settings, "espn_year", 2027)
    league = a_league()
    team = Team.create(user_id=a_user("mine"), team_identifier="ours", league_info="{}", league=league)
    last = datetime.now(timezone.utc) - timedelta(seconds=5)
    sent = a_move(team, seconds_ago=6)
    (RosterMove.update({RosterMove.settled_at if heard else RosterMove.created_at: last})
     .where(RosterMove.id == sent).execute())
    LeagueCopyDay.create(league=league, scoring_period_id=70, starts_on=date(2026, 12, 28), version=1, teams=[])
    LeagueCopy.insert(league=league, version=1, scoring_period_id=70, answer={"teams": []}, read_as=team,
                      checked_at=last + timedelta(seconds=asked)).execute()

    found = asyncio.run(league_reader.read(SimpleNamespace(
        user_id=team.user_id_id, team_id=team.team_id, league_id=league.id,
        league=SimpleNamespace(id=league.id, provider="espn", season=2027))))
    assert (found is not None) == drawn
    assert found is None or found.mark == asyncio.run(league_reader.mark(team.team_id))


@pytest.mark.parametrize("reads, ago, drawn", [
    (None, None, False),                    # nobody has asked ESPN about their sign-in yet
    (True, timedelta(minutes=59), True),
    (True, timedelta(minutes=61), False),   # too long ago to go by
    (False, timedelta(minutes=1), False),
])
def test_another_account_in_the_league_gets_the_copy_once_espn_took_its_sign_in(clean_tables, monkeypatch, reads, ago, drawn):
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(league_open.settings, "espn_year", 2027)
    league = a_league()
    theirs, ours = [Team.create(user_id=a_user(who), team_identifier=who, league_info="{}", league=league)
                    for who in ("theirs", "ours")]
    LeagueCopyDay.create(league=league, scoring_period_id=70, starts_on=date(2026, 12, 28), version=1, teams=[])
    LeagueCopy.insert(league=league, version=1, scoring_period_id=70, answer={"teams": []}, read_as=theirs, checked_at=now).execute()
    if reads is not None:
        LeagueReader.insert(team=ours, league=league, reads=reads, asked_at=now - ago).execute()

    def page(team):
        return asyncio.run(league_reader.read(SimpleNamespace(
            user_id=team.user_id_id, team_id=team.team_id, league_id=league.id,
            league=SimpleNamespace(id=league.id, provider="espn", season=2027))))

    assert page(theirs) is not None and (page(ours) is not None) == drawn
