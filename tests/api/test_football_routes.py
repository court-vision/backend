"""A football team over the API: the routes that go by a league's sport take it, and every other one that takes a
team says it isn't there yet, instead of reading it as a basketball team."""

import json
from types import SimpleNamespace

import pytest
from fastapi.routing import APIRoute, iter_route_contexts

from api import deps
from cv_core.sports import NBA, NFL
from tests.api.test_auth import _dependency_calls

pytestmark = pytest.mark.api

T, M = "/v1/internal/teams/{team_id}", "/v1/internal/matchups"
#: Adding a route here is a claim that all it calls goes by the league's sport (services/sports/).
ANY_SPORT = {
    ("GET", f"{T}/league"), ("POST", f"{T}/league/sync"), ("GET", f"{T}/league/projections"),
    ("GET", f"{T}/league/values"), ("GET", f"{T}/league/trades"), ("POST", f"{T}/league/moves/test"),
    ("GET", f"{T}/lineup"), ("GET", f"{T}/lineup/plan"), ("POST", f"{T}/lineup/moves"), ("POST", f"{T}/lineups"),
    ("GET", f"{T}/actions"),
    ("GET", f"{T}/activity"), ("POST", f"{T}/week"), ("POST", f"{T}/desk"), ("POST", f"{T}/desk/market"),
    ("POST", f"{T}/stream-lanes/plan"),
    ("GET", f"{M}/current/{{team_id}}"), ("GET", f"{M}/live/{{team_id}}"), ("GET", f"{M}/week/{{team_id}}"),
    ("GET", f"{M}/past-weeks/{{team_id}}"), ("GET", f"{M}/upcoming-weeks/{{team_id}}"),
}


@pytest.fixture
def football_team(monkeypatch):
    from services.accounts import user_sync_service

    team = SimpleNamespace(team_id=7, user_id_id=42, league_id=None, league=None,
                           league_info=json.dumps({"provider": "espn", "league_id": 77, "team_name": "Mine", "year": 2026, "sport": "nfl"}))
    monkeypatch.setattr(user_sync_service.UserSyncService, "get_or_create_user",
                        staticmethod(lambda clerk_id, email: SimpleNamespace(user_id=42)))
    monkeypatch.setattr(deps, "ensure_team_owned", lambda team_id, user_id: team)


def routes(app, guard, without=None):
    """The routes that ask for a team by `guard`."""
    out = set()
    for route in iter_route_contexts(app.routes):
        calls = _dependency_calls(route.dependant) if isinstance(route.original_route, APIRoute) else set()
        if guard in calls and without not in calls:
            out |= {(method, route.path) for method in route.methods or ()}
    return out


def test_the_routes_that_take_any_sport_are_these(authed_client):
    assert routes(authed_client.app, deps.get_team_of_any_sport, without=deps.get_owned_team) == ANY_SPORT


def test_every_other_route_with_a_team_says_it_isnt_there_yet(authed_client, football_team):
    others = {(m, p) for m, p in routes(authed_client.app, deps.get_owned_team) if m == "GET"}
    assert len(others) > 10, "the route walk is broken"
    for _, path in sorted(others):
        res = authed_client.get(path.replace("{team_id}", "7").replace("{day}", "2026-12-29").replace("{date}", "2026-12-29"))
        if "{" in path or res.status_code == 422:
            continue                                    # it needs more than a team before it gets that far
        assert (res.status_code, res.json()["error_code"]) == (400, "SPORT_NOT_SUPPORTED"), path


def test_a_football_teams_page_is_told_so_in_words(authed_client, football_team):
    body = authed_client.get("/v1/internal/teams/7/holds").json()
    assert (body["error_code"], body["message"]) == ("SPORT_NOT_SUPPORTED", "This isn't there for football yet.")


def test_nobody_can_add_a_football_team_yet(authed_client, football_team, monkeypatch):
    from services.leagues.team_service import TeamService

    async def asked(*args, **kwargs):
        raise AssertionError("ESPN was asked about a league that can't be added")
    monkeypatch.setattr(TeamService, "_validate_league", staticmethod(asked))
    league = {"provider": "espn", "sport": "nfl", "league_id": 77, "team_name": "Mine", "year": 2026}
    for res in (authed_client.post("/v1/internal/teams/add", json={"league_info": league}),
                authed_client.put("/v1/internal/teams/update", json={"team_id": 7, "league_info": league})):
        assert (res.status_code, res.json()["error_code"], res.json()["message"]) == (
            400, "SPORT_NOT_SUPPORTED", "Court Vision doesn't take football teams yet.")


def test_the_sports_table_lists_what_is_on_offer(authed_client, monkeypatch):
    res = authed_client.get("/v1/sports")
    assert res.status_code == 200 and "max-age" in res.headers["cache-control"]
    assert [s["key"] for s in res.json()["data"]] == ["nba"]

    monkeypatch.setattr("services.sports.ON_OFFER", (NBA, NFL))
    nba, nfl = authed_client.get("/v1/sports").json()["data"]
    assert (nba["key"], nba["lineup_period"], nba["flex_slot"]) == ("nba", "day", "UT")
    assert (nfl["key"], nfl["name"], nfl["league"], nfl["lineup_period"], nfl["flex_slot"]) == (
        "nfl", "Football", "NFL", "week", "FLEX")
    assert [s["name"] for s in nfl["slots"] if s["kind"] == "ir"] == ["IR"]
    assert {"QB", "RB", "WR", "TE", "K", "D/ST"} <= set(nfl["positions"])
    assert next(s for s in nfl["stats"] if s["key"] == "pass_int")["higher_is_better"] is False


@pytest.mark.parametrize("team, sport", [
    (SimpleNamespace(league=SimpleNamespace(sport="nfl"), league_info="{}"), "nfl"),
    (SimpleNamespace(league=None, league_info_json='{"sport": "nfl"}'), "nfl"),
    (SimpleNamespace(league=None, league_info='{"sport": "nfl"}'), "nfl"),
    (SimpleNamespace(league=None, league_info='{"league_id": 1}'), "nba"),        # saved before there was a second one
    (SimpleNamespace(league=None, league_info="not json"), "nba"),
])
def test_a_teams_sport_is_its_leagues_or_what_was_saved_with_it(team, sport):
    assert deps.sport_played(team).key == sport
