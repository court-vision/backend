"""
API tests for the move tester and the trade finder on the teams router.

POST /v1/internal/teams/{team_id}/league/moves/test
GET  /v1/internal/teams/{team_id}/league/trades
"""

from types import SimpleNamespace

import pytest

from schemas.common import LeagueInfo

LEAGUE_INFO = '{"provider": "espn", "league_id": 1, "team_name": "T", "year": 2026}'


def _own_team(monkeypatch):
    from api import deps
    from api.v1.internal import teams as teams_routes
    team = SimpleNamespace(team_id=7, user_id_id=42, league_info=LEAGUE_INFO)
    monkeypatch.setattr(deps, "ensure_team_owned", lambda team_id, user_id: team)

    async def hydrate(_team):
        return LeagueInfo.model_validate_json(team.league_info)
    monkeypatch.setattr(teams_routes, "load_owned_league_info", hydrate)


def _player(name, espn_id):
    return {"name": name, "espn_id": espn_id, "player_id": 1, "nba_team": "DEN", "positions": ["C"], "slot": "BE",
            "per_game": 40.0, "season_value": 2400.0, "window_value": None, "projected": True}


def _numbers(week):
    return {"regular_season_week": week, "regular_season_rank": 2, "playoff_week": week, "playoff_rank": 2,
            "projected_wins": 9.5, "playoff_odds": 0.8, "title_odds": 0.2}


def _tested():
    side = {"league_team_id": 3, "team_name": "Mine", "before": _numbers(1500.0), "after": _numbers(1520.0),
            "change": _numbers(20.0)}
    return {
        "league_name": "Test", "format": "points", "today": "2026-11-29", "projection_as_of": "2026-11-29",
        "from_day": "2026-11-30",
        "move": {"partner_league_team_id": 5, "partner_name": "Theirs", "give": [_player("Out", 11)],
                 "get": [_player("In", 21)], "add": [], "drop": [], "partner_drops": [], "partner_adds": [],
                 "open_spots": 0},
        "you": side, "partner": {**side, "league_team_id": 5, "team_name": "Theirs"},
        "matchups": [{"matchup": 6, "status": "current", "playoffs": False, "weeks": [6], "start": "2026-11-23",
                      "end": "2026-11-29", "schedule_incomplete": False, "opponent": "Theirs",
                      "opponent_league_team_id": 5,
                      "before": {"you": 1400.0, "rank": 3, "opponent_score": 1350.0, "win_chance": 0.6,
                                 "partner": 1350.0},
                      "after": {"you": 1410.0, "rank": 3, "opponent_score": 1345.0, "win_chance": 0.65,
                                "partner": 1345.0}}],
        "simulations": 10000, "in_playoffs": False, "incomplete_weeks": [], "notes": ["The move counts from Mon Nov 30"],
    }


@pytest.mark.api
def test_a_move_is_tested_for_an_owned_team(authed_client, as_user_42, monkeypatch):
    from api.v1.internal import teams as teams_routes
    _own_team(monkeypatch)
    seen = {}

    async def fake(league_info, move, **kwargs):
        seen.update(move=move, league_id=league_info.league_id)
        return _tested()

    monkeypatch.setattr(teams_routes, "move_test", fake)
    res = authed_client.post("/v1/internal/teams/7/league/moves/test",
                             json={"give": [11], "get": [21], "partner_league_team_id": 5})
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "success" and body["data"]["you"]["change"]["regular_season_week"] == 20.0
    # what the app adds up over the weeks it shows, for both sides
    (matchup,) = body["data"]["matchups"]
    assert [matchup[k]["partner"] for k in ("before", "after")] == [1350.0, 1345.0]
    move = seen["move"]
    assert (move.give, move.get, move.add, move.drop, move.partner, seen["league_id"]) == ((11,), (21,), (), (), 5, 1)


@pytest.mark.api
def test_a_move_too_big_is_refused_before_any_read(authed_client, as_user_42, monkeypatch):
    from api.v1.internal import teams as teams_routes
    _own_team(monkeypatch)

    async def never(league_info, move, **kwargs):
        raise AssertionError("no read for a bad body")

    monkeypatch.setattr(teams_routes, "move_test", never)
    res = authed_client.post("/v1/internal/teams/7/league/moves/test", json={"drop": [1, 2, 3, 4, 5]})
    assert res.status_code == 422


@pytest.mark.api
def test_a_move_that_can_t_be_made_answers_400_with_its_code(authed_client, as_user_42, monkeypatch):
    from api.v1.internal import teams as teams_routes
    from cv_core.errors import BadRequestError
    _own_team(monkeypatch)

    async def refuse(league_info, move, **kwargs):
        raise BadRequestError("LEAGUE_MOVE_ROSTER_FULL", "That leaves you 1 over your 13 roster spots: add a drop")

    monkeypatch.setattr(teams_routes, "move_test", refuse)
    res = authed_client.post("/v1/internal/teams/7/league/moves/test", json={"add": [91]})
    assert res.status_code == 400 and res.json()["error_code"] == "LEAGUE_MOVE_ROSTER_FULL"


def _found():
    return {
        "league_name": "Test", "format": "points", "today": "2026-11-29", "projection_as_of": "2026-11-29",
        "from_day": "2026-11-30",
        "window": {"key": "rest_of_season", "first_matchup": 6, "last_matchup": 22, "start": "2026-11-30",
                   "end": "2027-03-28", "days": 119, "playoffs": True},
        "trades": [{"kind": "1-for-1", "partner_league_team_id": 5, "partner_name": "Theirs",
                    "give": [_player("Out", 11)], "get": [_player("In", 21)], "add": [], "drop": [],
                    "partner_adds": [], "partner_drops": [], "you_gain": 300.0, "them_gain": 120.0,
                    "you_gain_week": 17.6, "them_gain_week": 7.1}],
        "tried": 900, "valued": 650, "both_gain": 40, "complete": True, "min_gain_week": 1.0,
        "protected": ["Keeper"], "notes": [],
    }


@pytest.mark.api
def test_trades_are_found_for_an_owned_team_over_the_window_asked(authed_client, as_user_42, monkeypatch):
    from api.v1.internal import teams as teams_routes
    _own_team(monkeypatch)
    seen = {}

    async def fake(team_id, league_info, **kwargs):
        seen.update(kwargs, team_id=team_id, league_id=league_info.league_id)
        return _found()

    monkeypatch.setattr(teams_routes, "find_trades", fake)
    res = authed_client.get("/v1/internal/teams/7/league/trades?window=playoffs&partner=5")
    assert res.status_code == 200
    body = res.json()
    assert body["message"] == "1 trade(s) found" and body["data"]["trades"][0]["you_gain_week"] == 17.6
    assert seen == {"window": "playoffs", "first_matchup": None, "last_matchup": None, "partner": 5,
                    "league_now": None, "team_id": 7, "league_id": 1}


@pytest.mark.api
@pytest.mark.parametrize("query", ["window=someday", "first_matchup=0", "partner=0"])
def test_a_trade_search_the_route_can_t_read_is_refused_before_any_read(authed_client, as_user_42, monkeypatch, query):
    from api.v1.internal import teams as teams_routes
    _own_team(monkeypatch)

    async def never(team_id, league_info, **kwargs):
        raise AssertionError("no read for a bad query")

    monkeypatch.setattr(teams_routes, "find_trades", never)
    assert authed_client.get(f"/v1/internal/teams/7/league/trades?{query}").status_code == 422
