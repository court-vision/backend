"""The weeks still to come: the week picker's list, and which weeks are ahead (`services.desks.upcoming_week_service`)."""

import asyncio
from datetime import date
from types import SimpleNamespace

import pytest

from cv_core import schedule_service
from cv_core.errors import BadRequestError, NotFoundError
from schemas.common import FantasyProvider, LeagueInfo
from services.leagues import espn_trim
from services.desks import upcoming_week_service as svc

pytestmark = pytest.mark.unit

TEAM = SimpleNamespace(team_id=7, user_id=42, league=SimpleNamespace(
    matchup_periods={"periods": {"9": [9], "10": [10], "20": [20, 21], "21": [22, 23]}, "period_count": 19}))
INFO = LeagueInfo(provider=FantasyProvider.ESPN, league_id=555, team_name="My Team", year=2027, espn_team_id=1)


def game(period, home, away):
    return {"matchupPeriodId": period, "home": {"teamId": home}, **({"away": {"teamId": away}} if away else {})}


PAYLOAD = {
    "status": {"currentMatchupPeriod": 9},
    "settings": {"scheduleSettings": {"matchupPeriodCount": 19, "matchupPeriods": {
        "8": [8], "9": [9], "10": [10], "11": [11], "19": [19], "20": [20, 21], "99": [99]}}},
    "teams": [{"id": 1, "name": "My Team"}, {"id": 2, "name": "Rival"}, {"id": 3, "location": "Old", "nickname": "Style"}],
    "schedule": [game(8, 1, 2), game(9, 1, 3), game(10, 2, 3), game(10, 4, 1), game(11, 3, 1), game(19, 1, 2)],
}


def test_the_weeks_after_the_one_under_way_with_whom_each_is_against():
    weeks = svc.upcoming(PAYLOAD, 1)
    assert [(w.matchup_period, w.opponent_team_name, w.playoffs) for w in weeks] == [
        (10, None, False),                                  # team 4 isn't in the league's teams
        (11, "Old Style", False), (19, "Rival", False),
        (20, None, True)]                                   # not seeded; week 99 isn't on the calendar
    start, end = schedule_service.get_dates_for_scoring_periods([20, 21])
    assert (weeks[-1].start_date, weeks[-1].end_date) == (start.isoformat(), end.isoformat())
    assert (end - start).days == 13


def test_a_bye_is_no_opponent():
    payload = {**PAYLOAD, "status": {"currentMatchupPeriod": 19}, "schedule": [game(20, 1, None)]}
    assert [(w.matchup_period, w.opponent_team_name) for w in svc.upcoming(payload, 1)] == [(20, None)]


@pytest.fixture
def league(monkeypatch):
    state = SimpleNamespace(info=INFO, payload=PAYLOAD, views=[], ours=None)

    async def info(team):
        return state.info

    async def ours(team):
        return state.ours

    async def fetch(league_info, views):
        state.views.append(views)
        return state.payload

    monkeypatch.setattr(svc, "load_owned_league_info", info)
    monkeypatch.setattr(svc.EspnService, "fetch_league", staticmethod(fetch))
    monkeypatch.setattr(svc.league_reader, "read", ours)
    return state


def test_the_list_is_one_read_and_leaves_each_week_s_opponent_for_the_week_s_own(league):
    resp = asyncio.run(svc.UpcomingWeekService.weeks(TEAM))
    assert resp.data.team_id == 7 and [w.matchup_period for w in resp.data.weeks] == [10, 11, 19, 20]
    # ESPN sends no schedule for mSchedule alone (read live 2026-12-28)
    assert len(league.views) == 1 and "mMatchupScore" in league.views[0] and "mRoster" not in league.views[0]
    assert espn_trim.recall_pair(INFO, 11) == espn_trim.MatchupPair(11, 1, 3)
    assert espn_trim.recall_pair(INFO, 20) is None and espn_trim.recall_pair(INFO) is None


def test_the_list_comes_from_our_own_copy_of_the_league_when_it_answers(league):
    from_espn = asyncio.run(svc.UpcomingWeekService.weeks(TEAM)).data
    league.ours = SimpleNamespace(payload=PAYLOAD)
    assert asyncio.run(svc.UpcomingWeekService.weeks(TEAM)).data == from_espn and len(league.views) == 1


def test_a_yahoo_team_and_a_team_not_in_its_league_are_refused(league):
    league.info = INFO.model_copy(update={"team_name": "Nobody", "espn_team_id": None})
    with pytest.raises(BadRequestError):
        asyncio.run(svc.UpcomingWeekService.weeks(TEAM))
    league.info = INFO.model_copy(update={"provider": FantasyProvider.YAHOO})
    with pytest.raises(NotFoundError) as refused:
        asyncio.run(svc.UpcomingWeekService.weeks(TEAM))
    assert refused.value.error_code == "UPCOMING_WEEKS_ESPN_ONLY"


def test_a_week_is_ahead_until_its_first_day(monkeypatch):
    start, _ = schedule_service.get_dates_for_scoring_periods([10])
    ahead = svc.UpcomingWeekService.is_ahead
    monkeypatch.setattr(svc, "fantasy_today", lambda: date.fromordinal(start.toordinal() - 1))
    assert ahead(TEAM, 10) and ahead(TEAM, 20) and not ahead(TEAM, 9) and not ahead(TEAM, 99)
    monkeypatch.setattr(svc, "fantasy_today", lambda: start)
    assert not ahead(TEAM, 10)
    assert ahead(SimpleNamespace(league=None), 11)          # no stored settings: the week's own number
    # the final starts after both weeks of the round before it, by the league's own map
    monkeypatch.setattr(svc, "fantasy_today", lambda: schedule_service.get_dates_for_scoring_periods([21])[0])
    assert ahead(TEAM, 21) and not ahead(TEAM, 20)
