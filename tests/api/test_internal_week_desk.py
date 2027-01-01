"""
POST /v1/internal/teams/{id}/desk and .../desk/market over the test app: the week read and the rest
of the facts are stood in for (tests/unit/test_week_desk.py checks them) and so is the features
service. What is checked: the browser's ask reaches the service as it reads it, the answer comes
back, and refusals keep their codes.
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from typestry import features

from services.desks import week_desk as svc
from tests.features_standin import no_service, serve, whole

BODY = {"week": {"matchup_period": 10, "days": [{"day_index": 0, "date": "2026-12-22", "day_type": "today"}]},
        "live": None, "matchup": None, "boards": [None], "today_day": None, "verdicts": []}


@pytest.fixture
def week(monkeypatch):
    """The week as kept; `.reads` is how much of it each ask read again."""
    seen = SimpleNamespace(reads=[])

    async def read(team, how, *, strict=False):
        seen.reads.append(how)
        return svc.Week(body=BODY, read_at=1, history=[], boards_id="b1")

    async def facts(team, week, ask, pool=()):
        return {"free_agents": [f.model_dump(mode="json") for f in ask.free_agents]}

    async def pool(team, day):
        return {"id": "p1", "rows": []}

    monkeypatch.setattr(svc, "_week", read)
    monkeypatch.setattr(svc, "_facts", facts)
    monkeypatch.setattr(svc, "_pool", pool)
    return seen


def desk_answer(payload):
    """What is staged as it was sent: the press itself is the service's to work out."""
    return whole(features.DeskView, {"choices": payload["choices"], "ms": 4.0})


def refuse(payload):
    request = httpx.Request("POST", "http://features.test:8080/v1/desk")
    response = httpx.Response(422, json={"code": "WEEK_BAD_ASK", "error": "the week has no day 6"}, request=request)
    raise httpx.HTTPStatusError("422", request=request, response=response)


@pytest.mark.api
def test_a_press_goes_to_the_service_as_it_reads_one(authed_client, owned, week, monkeypatch):
    asked = serve(monkeypatch, {features.WEEK_DESK: desk_answer})
    r = authed_client.post("/v1/internal/teams/7/desk", json={
        "choices": {"staged": {"2": {"5104157": 11}}, "drops": [4066261]},
        "act": {"do": "add", "pick": {"player": 4432, "drop": 4066261, "from": 2}},
        "look": {"stats": 4432}, "read": "live"})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["desk"]["choices"]["staged"] == {"2": {"5104157": 11}}
    assert asked[0][1]["act"] == {"do": "add", "pick": {"player": 4432, "drop": 4066261, "from": 2, "bench": False,
                                                          "took": None}}
    assert asked[0][1]["look"]["stats"] == 4432 and "ms" not in data["desk"]
    assert (data["period"], data["boards_id"], data["boards"]) == (10, "b1", [None])
    assert week.reads == ["live"]


@pytest.mark.api
def test_the_places_a_plan_had_before_an_ir_move_go_back_to_the_desk(authed_client, owned, week, monkeypatch):
    asked = serve(monkeypatch, {features.WEEK_DESK: desk_answer})
    choices = {"staged": {"5": {"5104157": 13}}, "held": [5], "before_ir": {"5": {"5104157": 11}}}
    assert authed_client.post("/v1/internal/teams/7/desk", json={"choices": choices}).status_code == 200
    sent = json.loads(json.dumps(asked[0][1]["choices"]))
    assert {k: sent[k] for k in choices} == choices


@pytest.mark.api
def test_an_empty_body_is_the_week_as_espn_holds_it(authed_client, owned, week, monkeypatch):
    asked = serve(monkeypatch, {features.WEEK_DESK: desk_answer})
    assert authed_client.post("/v1/internal/teams/7/desk").status_code == 200
    assert asked[0][1]["choices"] == {"staged": {}, "held": [], "before_ir": {}, "drops": [], "add": None,
                                      "mode": "espn", "view_day": None}
    assert week.reads == ["kept"]


@pytest.mark.api
@pytest.mark.parametrize("ask", [
    {"act": {"do": "teleport"}}, {"act": {"do": "move", "day": 14, "moves": []}}, {"act": {"do": "move", "day": 1}},
    {"choices": {"staged": {"20": {"1": 0}}}}, {"choices": {"mode": "worst"}}, {"read": "sometimes"},
    {"choices": {"drops": list(range(21))}}])
def test_an_ask_out_of_shape_is_refused_before_anything_is_read(authed_client, owned, week, monkeypatch, ask):
    asked = serve(monkeypatch, {features.WEEK_DESK: desk_answer})
    assert authed_client.post("/v1/internal/teams/7/desk", json=ask).status_code == 422
    assert week.reads == [] and asked == []


@pytest.mark.api
@pytest.mark.parametrize("path,route", [("desk", features.WEEK_DESK), ("desk/market", features.WEEK_DESK_MARKET)])
def test_a_day_the_week_doesn_t_have_is_the_caller_s_400(authed_client, owned, week, monkeypatch, path, route):
    serve(monkeypatch, {route: refuse})
    r = authed_client.post(f"/v1/internal/teams/7/{path}", json={"choices": {"view_day": 6}})
    assert r.status_code == 400 and r.json()["error_code"] == "WEEK_BAD_ASK"


@pytest.mark.api
@pytest.mark.parametrize("path", ["desk", "desk/market"])
def test_a_desk_the_service_can_t_work_out_is_a_503(authed_client, owned, week, monkeypatch, path):
    no_service(monkeypatch)
    r = authed_client.post(f"/v1/internal/teams/7/{path}")
    assert r.status_code == 503 and r.json()["error_code"] == "WEEK_UNAVAILABLE"


@pytest.mark.api
def test_the_market_s_ranking_comes_back_with_its_free_agents(authed_client, owned, week, monkeypatch):
    asked = serve(monkeypatch, {features.WEEK_DESK_MARKET: lambda p: whole(features.PoolAnswer, {"day": 2, "room": 1})})
    r = authed_client.post("/v1/internal/teams/7/desk/market", json={"ask": "replace", "player": 4066261, "from": 2})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert asked[0][1]["ask"] == {"ask": "replace", "player": 4066261, "from": 2}
    assert (data["market"]["day"], data["market"]["room"], "ms" in data["market"]) == (2, 1, False)
    assert (data["pool_id"], data["pool"]) == ("p1", [])


@pytest.mark.api
@pytest.mark.parametrize("path", ["desk", "desk/market"])
def test_somebody_else_s_team_is_not_shown(authed_client, week, monkeypatch, path):
    from api import deps
    from cv_core.errors import NotFoundError
    from services.accounts import user_sync_service
    user = MagicMock(); user.user_id = 42
    monkeypatch.setattr(user_sync_service.UserSyncService, "get_or_create_user", staticmethod(lambda c, e: user))

    def not_yours(team_id, user_id):
        raise NotFoundError("TEAM_NOT_FOUND", "Team not found")

    monkeypatch.setattr(deps, "ensure_team_owned", not_yours)
    r = authed_client.post(f"/v1/internal/teams/7/{path}")
    assert r.status_code == 404 and r.json()["error_code"] == "TEAM_NOT_FOUND"
    assert week.reads == []


# ---- GET /v1/internal/terminal/{id}/macros/{name} ----


WEMBY = {"name": "Victor Wembanyama", "team": "SAS", "pos": "C", "nbaId": 1641705, "espnId": 5104157, "where": "roster"}


def macro_answer(payload):
    ask = payload["ask"]
    return {"picks": [{"player": WEMBY, "note": "BE · LAL 6:30P"}], "about": f"{ask['name']} on {ask['day']} in {ask['tz']}",
            "ms": 0.3}


@pytest.mark.api
def test_a_macro_goes_to_the_service_with_the_prompt_s_day_and_zone(authed_client, owned, week, monkeypatch):
    asked = serve(monkeypatch, {features.TERMINAL_MACRO: macro_answer})
    r = authed_client.get("/v1/internal/terminal/7/macros/bench", params={"day": 2, "tz": "America/Chicago"})
    assert r.status_code == 200, r.text
    assert r.json()["data"] == {"picks": [{"player": WEMBY, "note": "BE · LAL 6:30P"}], "about": "bench on 2 in America/Chicago"}
    assert asked[0][1]["ask"] == {"name": "bench", "n": None, "day": 2, "tz": "America/Chicago"}
    assert week.reads == ["lineup"]


@pytest.mark.api
@pytest.mark.parametrize("path", ["macros/best", "macros/fa?n=26", "macros/fa?n=0", "macros/out?day=14",
                                  "macros/bench?tz=Mars/Olympus"])
def test_a_macro_out_of_shape_is_refused_before_anything_is_read(authed_client, owned, week, monkeypatch, path):
    asked = serve(monkeypatch, {features.TERMINAL_MACRO: macro_answer})
    r = authed_client.get(f"/v1/internal/terminal/7/{path}")
    assert r.status_code in (400, 422), r.text
    assert week.reads == [] and asked == []


@pytest.mark.api
def test_a_macro_on_a_day_the_week_doesn_t_have_is_the_caller_s_400(authed_client, owned, week, monkeypatch):
    serve(monkeypatch, {features.TERMINAL_MACRO: refuse})
    r = authed_client.get("/v1/internal/terminal/7/macros/out", params={"day": 6})
    assert r.status_code == 400 and r.json()["error_code"] == "WEEK_BAD_ASK"
