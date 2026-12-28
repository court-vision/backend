"""Matchup endpoints pass through category-league fields and keep scalar fields numeric."""


import pytest

from schemas.common import ApiStatus
from schemas.matchup import (
    CategoryComparison, CategoryScoreItem, CategoryTeamScore, MatchupData, MatchupResp, MatchupTeamResp,
)


def _team(name, score, cats=None):
    return MatchupTeamResp(team_name=name, team_id=1, current_score=score, projected_score=score + 1, roster=[], categories=cats)


@pytest.mark.api
def test_category_matchup_response_shape(authed_client, owned, monkeypatch):
    from services import matchup_service
    cmp = CategoryComparison(items=[CategoryScoreItem(key="pts", label="PTS", you=500, opp=480, winner="you",
                                                       higher_is_better=True, is_rate=False)], wins=1, losses=0, ties=0)
    data = MatchupData(
        matchup_period=4, matchup_period_start="2027-01-18", matchup_period_end="2027-01-24",
        your_team=_team("You", 5.0, CategoryTeamScore(totals={"pts": 500}, wins=5, losses=3, ties=1)),
        opponent_team=_team("Opp", 3.0, CategoryTeamScore(totals={"pts": 480}, wins=3, losses=5, ties=1)),
        projected_winner="You", projected_margin=2.0, scoring_format="categories", settings_synced=True,
        category_comparison=cmp,
    )

    async def fake(user_id, team_id, avg_window):
        return MatchupResp(status=ApiStatus.SUCCESS, message="ok", data=data)

    monkeypatch.setattr(matchup_service.MatchupService, "get_matchup_by_team_id", staticmethod(fake))
    body = authed_client.get("/v1/internal/matchups/current/7").json()
    d = body["data"]
    assert d["scoring_format"] == "categories" and d["settings_synced"] is True
    assert d["your_team"]["current_score"] == 5.0 and isinstance(d["projected_margin"], float)
    assert d["your_team"]["categories"]["wins"] == 5 and d["category_comparison"]["items"][0]["winner"] == "you"


@pytest.mark.api
def test_points_matchup_response_has_defaults_only(authed_client, owned, monkeypatch):
    from services import matchup_service
    data = MatchupData(matchup_period=4, matchup_period_start="", matchup_period_end="",
                       your_team=_team("You", 1200.5), opponent_team=_team("Opp", 1100.0),
                       projected_winner="You", projected_margin=100.5)

    async def fake(user_id, team_id, avg_window):
        return MatchupResp(status=ApiStatus.SUCCESS, message="ok", data=data)

    monkeypatch.setattr(matchup_service.MatchupService, "get_matchup_by_team_id", staticmethod(fake))
    d = authed_client.get("/v1/internal/matchups/current/7").json()["data"]
    assert d["scoring_format"] == "points" and d["settings_synced"] is False
    assert d["category_comparison"] is None and d["your_team"]["categories"] is None
    assert d["your_team"]["current_score"] == 1200.5


@pytest.mark.api
def test_the_live_matchup_hands_the_callers_stamp_to_the_service(authed_client, owned, monkeypatch):
    """`reuse_from` is the provider_read_ms of the answer a Week desk holds (services/matchup_hold.py);
    left out, as on a first read or after a move, the service is told so. Our own copy of the league
    (services/league_reader.py) is offered it each time."""
    from schemas.matchup import LiveMatchupResp
    from services import league_reader, matchup_service
    asked = []

    async def ours(team, *, unless_just_moved=False):
        assert unless_just_moved is True            # what is kept of a read right after a move is shown for a while
        return f"the league of team {team.team_id}"

    async def fake(user_id, team_id, reuse_from=None, read_league=None):
        assert await read_league() == "the league of team 7"
        asked.append((user_id, team_id, reuse_from))
        return LiveMatchupResp(status=ApiStatus.SUCCESS, message="ok", data=None)

    monkeypatch.setattr(league_reader, "read", ours)
    monkeypatch.setattr(matchup_service.MatchupService, "get_live_matchup_by_team_id", staticmethod(fake))
    assert authed_client.get("/v1/internal/matchups/live/7").status_code == 200
    assert authed_client.get("/v1/internal/matchups/live/7?reuse_from=1763256616000").status_code == 200
    assert asked == [(42, 7, None), (42, 7, 1763256616000)]
    assert authed_client.get("/v1/internal/matchups/live/7?reuse_from=soon").status_code == 422
    assert authed_client.get("/v1/internal/matchups/live/7?reuse_from=-1").status_code == 422
    assert len(asked) == 2


@pytest.mark.api
def test_a_week_number_reads_the_finished_week_and_none_reads_the_current(authed_client, owned, monkeypatch):
    from schemas.matchup import WeekFinal, WeeklyMatchupData, WeeklyMatchupResp
    from services import matchup_service, past_week_service
    asked = []

    async def past(team, period):
        asked.append(("past", team.team_id, period))
        final = WeekFinal(your_team_name="You", opponent_team_name="Opp", your_score=1040.0, opponent_score=1072.0,
                          result="loss", score_source="provider")
        return WeeklyMatchupResp(status=ApiStatus.SUCCESS, message="ok",
                                 data=WeeklyMatchupData(matchup_period=period, days=[], final=final))

    async def current(user_id, team_id):
        asked.append(("current", team_id))
        return WeeklyMatchupResp(status=ApiStatus.SUCCESS, message="ok", data=WeeklyMatchupData(matchup_period=8, days=[]))

    monkeypatch.setattr(past_week_service.PastWeekService, "week", staticmethod(past))
    monkeypatch.setattr(matchup_service.MatchupService, "get_weekly_matchup", staticmethod(current))
    body = authed_client.get("/v1/internal/matchups/week/7?matchup_period=7").json()
    assert body["data"]["final"] == {
        "your_team_name": "You", "opponent_team_name": "Opp", "your_score": 1040.0, "opponent_score": 1072.0,
        "result": "loss", "scoring_format": "points", "category_comparison": None, "score_source": "provider",
    }
    assert authed_client.get("/v1/internal/matchups/week/7").json()["data"]["final"] is None
    assert asked == [("past", 7, 7), ("current", 7)]
    assert authed_client.get("/v1/internal/matchups/week/7?matchup_period=0").status_code == 422


@pytest.mark.api
def test_a_week_not_stored_is_a_404(authed_client, owned, monkeypatch):
    from cv_core.errors import NotFoundError
    from services import past_week_service

    async def past(team, period):
        raise NotFoundError("WEEK_NOT_STORED", "Week 1's lineups aren't stored")

    monkeypatch.setattr(past_week_service.PastWeekService, "week", staticmethod(past))
    res = authed_client.get("/v1/internal/matchups/week/7?matchup_period=1")
    assert res.status_code == 404 and res.headers.get("X-Error-Code") == "WEEK_NOT_STORED"


@pytest.mark.api
def test_past_weeks_lists_the_season(authed_client, owned, monkeypatch):
    from schemas.matchup import PastWeek, PastWeeksData, PastWeeksResp
    from services import past_week_service

    async def weeks(team):
        return PastWeeksResp(status=ApiStatus.SUCCESS, message="ok", data=PastWeeksData(team_id=team.team_id, weeks=[
            PastWeek(matchup_period=1, start_date="2026-10-20", end_date="2026-10-25", opponent_team_name="Opp",
                     days=6, stored_days=6),
        ]))

    monkeypatch.setattr(past_week_service.PastWeekService, "weeks", staticmethod(weeks))
    body = authed_client.get("/v1/internal/matchups/past-weeks/7").json()
    assert body["data"]["team_id"] == 7 and body["data"]["weeks"][0]["matchup_period"] == 1


@pytest.mark.api
def test_upcoming_weeks_lists_the_season_ahead(authed_client, owned, monkeypatch):
    from schemas.matchup import UpcomingWeek, UpcomingWeeksData, UpcomingWeeksResp
    from services import upcoming_week_service

    async def weeks(team):
        return UpcomingWeeksResp(status=ApiStatus.SUCCESS, message="ok", data=UpcomingWeeksData(
            team_id=team.team_id, weeks=[
                UpcomingWeek(matchup_period=11, start_date="2026-12-28", end_date="2027-01-03", opponent_team_name="Opp"),
                UpcomingWeek(matchup_period=20, start_date="2027-03-08", end_date="2027-03-21", playoffs=True)]))

    monkeypatch.setattr(upcoming_week_service.UpcomingWeekService, "weeks", staticmethod(weeks))
    body = authed_client.get("/v1/internal/matchups/upcoming-weeks/7").json()
    assert body["data"]["team_id"] == 7
    assert [(w["opponent_team_name"], w["playoffs"]) for w in body["data"]["weeks"]] == [("Opp", False), (None, True)]
