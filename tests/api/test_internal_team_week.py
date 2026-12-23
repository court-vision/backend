"""
POST /v1/internal/teams/{id}/week and GET /v1/internal/terminal/{id}/week over the test app: the
facts read is stood in for (tests/unit/test_team_week.py checks it) and so is the features service
(tests/features_standin.py). What is checked: the ask and the facts go to the service apart, the
answer comes back as the desk and the terminal read it, and refusals keep their codes.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from typestry import features

from schemas.common import ApiStatus
from services import team_week as svc
from tests.features_standin import no_service, serve, whole

FACTS = {"week": {"matchup_period": 10, "days": []}, "live": None, "matchup": None, "boards": [],
         "today_day": None, "verdicts": []}
NEW_GUY = {"id": 4432, "name": "New Guy", "team": "MEM", "avg": 22.5, "eligible": [0, 11], "games": [None] * 7}


@pytest.fixture
def owned(monkeypatch):
    from api import deps
    from services import user_sync_service
    user = MagicMock(); user.user_id = 42
    monkeypatch.setattr(user_sync_service.UserSyncService, "get_or_create_user", staticmethod(lambda c, e: user))
    monkeypatch.setattr(deps, "ensure_team_owned", lambda team_id, user_id: SimpleNamespace(team_id=7, user_id_id=42))


@pytest.fixture
def facts(monkeypatch):
    """The week's facts as read; set `.body = None` for a team with no matchup now."""
    read = SimpleNamespace(body=FACTS, calls=0)

    async def read_facts(team):
        read.calls += 1
        if read.body is None:
            return svc.Facts(None, ApiStatus.SUCCESS, "No current matchup found", "James's Finest Team")
        return svc.Facts(read.body, ApiStatus.SUCCESS, "Week fetched", "James's Finest Team")

    monkeypatch.setattr(svc, "read_facts", read_facts)
    return read


def week_answer(payload):
    """`POST /v1/week`, by hand: the day asked for, and the terminal's layout when it is asked for."""
    answer = {"source": {"period": 10}, "grid": {"viewDay": payload["ask"]["view_day"] or 1}, "ms": 0.4}
    if payload["terminal"] is not None:
        answer["terminal"] = {"label": f"{payload['terminal']['team_name']} · week 10"}
    return whole(features.WeekAnswer, answer)


def refuse(payload):
    request = httpx.Request("POST", "http://features.test:8080/v1/week")
    response = httpx.Response(422, json={"code": "WEEK_BAD_ASK", "error": "view_day names a day the week doesn't have"},
                              request=request)
    raise httpx.HTTPStatusError("422", request=request, response=response)


@pytest.mark.api
def test_the_desk_s_what_ifs_go_with_the_facts_and_the_grid_comes_back(authed_client, owned, facts, monkeypatch):
    asked = serve(monkeypatch, {features.TEAM_WEEK: week_answer})
    ask = {"view_day": 3, "mode": "best", "staged": {"2": {"5104157": 11}},
           "dropping": [{"id": 4066261, "from": 2}],
           "incoming": [{"player": NEW_GUY, "replaces": 4066261, "from": 2, "until": 4}],
           "held": [4]}
    r = authed_client.post("/v1/internal/teams/7/week", json=ask)
    assert r.status_code == 200, r.text
    assert [route for route, _ in asked] == [features.TEAM_WEEK]
    sent = asked[0][1]
    assert sent["facts"] == FACTS and sent["terminal"] is None
    assert sent["ask"] == {"view_day": 3, "mode": "best", "staged": {"2": {"5104157": 11}},
                           "dropping": [{"id": 4066261, "from": 2}],
                           "incoming": [{"player": NEW_GUY, "replaces": 4066261, "from": 2, "until": 4}],
                           "held": [4]}
    data = r.json()["data"]
    assert set(data) == {"source", "grid"} and (data["source"]["period"], data["grid"]["viewDay"]) == (10, 3)


@pytest.mark.api
def test_no_what_ifs_is_the_week_as_espn_holds_it(authed_client, owned, facts, monkeypatch):
    asked = serve(monkeypatch, {features.TEAM_WEEK: week_answer})
    r = authed_client.post("/v1/internal/teams/7/week")
    assert r.status_code == 200, r.text
    assert asked[0][1]["ask"] == {"view_day": None, "mode": "espn", "staged": {}, "dropping": [], "incoming": [],
                                  "held": []}


@pytest.mark.api
def test_an_ask_the_week_can_t_take_is_the_caller_s_400(authed_client, owned, facts, monkeypatch):
    serve(monkeypatch, {features.TEAM_WEEK: refuse})
    r = authed_client.post("/v1/internal/teams/7/week", json={"view_day": 6})
    assert r.status_code == 400 and r.json()["error_code"] == "WEEK_BAD_ASK"


@pytest.mark.api
@pytest.mark.parametrize("ask", [{"mode": "worst"}, {"view_day": 14}, {"staged": {"20": {"1": 0}}},
                                 {"dropping": [{"id": 1}]}, {"held": list(range(15))}])
def test_an_ask_out_of_shape_is_refused_before_anything_is_read(authed_client, owned, facts, monkeypatch, ask):
    asked = serve(monkeypatch, {features.TEAM_WEEK: week_answer})
    r = authed_client.post("/v1/internal/teams/7/week", json=ask)
    assert r.status_code == 422
    assert facts.calls == 0 and asked == []


@pytest.mark.api
def test_a_team_with_no_matchup_now_has_no_week(authed_client, owned, facts, monkeypatch):
    asked = serve(monkeypatch, {features.TEAM_WEEK: week_answer})
    facts.body = None
    r = authed_client.post("/v1/internal/teams/7/week")
    assert r.status_code == 200 and r.json()["data"] is None
    assert r.json()["message"] == "No current matchup found" and asked == []


@pytest.mark.api
def test_a_week_the_service_can_t_work_out_is_a_503(authed_client, owned, facts, monkeypatch):
    no_service(monkeypatch)
    r = authed_client.post("/v1/internal/teams/7/week")
    assert r.status_code == 503 and r.json()["error_code"] == "WEEK_UNAVAILABLE"


@pytest.mark.api
def test_the_terminal_reads_its_layout_of_the_week_in_its_time_zone(authed_client, owned, facts, monkeypatch):
    asked = serve(monkeypatch, {features.TEAM_WEEK: week_answer})
    r = authed_client.get("/v1/internal/terminal/7/week", params={"tz": "America/Chicago"})
    assert r.status_code == 200, r.text
    sent = asked[0][1]
    assert sent["terminal"] == {"team_id": 7, "team_name": "James's Finest Team", "tz": "America/Chicago"}
    assert sent["ask"]["mode"] == "espn" and sent["ask"]["staged"] == {}
    assert r.json()["data"] == whole(features.TeamWeek, {"label": "James's Finest Team · week 10"})


@pytest.mark.api
def test_a_time_zone_that_isn_t_one_is_refused(authed_client, owned, facts, monkeypatch):
    asked = serve(monkeypatch, {features.TEAM_WEEK: week_answer})
    r = authed_client.get("/v1/internal/terminal/7/week", params={"tz": "Mars/Olympus"})
    assert r.status_code == 400 and r.json()["error_code"] == "TZ_INVALID"
    assert facts.calls == 0 and asked == []


@pytest.mark.api
def test_the_terminal_s_week_with_the_market_names_its_free_agents(authed_client, owned, facts, monkeypatch):
    from services import week_desk
    asked = serve(monkeypatch, {features.TEAM_WEEK: week_answer})
    pools = []

    async def pool(team, day):
        pools.append(day)
        return {"id": "p1", "rows": [{"player_id": 4432, "name": "New Guy", "team": "SAS"}]}

    monkeypatch.setattr(week_desk, "_pool", pool)
    r = authed_client.get("/v1/internal/terminal/7/week", params={"market": "true"})
    assert r.status_code == 200, r.text
    sent = asked[0][1]
    assert sent["market"] is True and sent["pool"] == [{"player_id": 4432, "name": "New Guy", "team": "SAS"}]
    assert sent["terminal"] == {"team_id": 7, "team_name": "James's Finest Team", "tz": None}
    assert pools == [None]                                      # the week's pool, not a day's


@pytest.mark.api
def test_the_terminal_s_week_without_the_market_reads_no_free_agents(authed_client, owned, facts, monkeypatch):
    from services import week_desk
    asked = serve(monkeypatch, {features.TEAM_WEEK: week_answer})

    async def pool(team, day):
        raise AssertionError("the market was read")

    monkeypatch.setattr(week_desk, "_pool", pool)
    assert authed_client.get("/v1/internal/terminal/7/week").status_code == 200
    assert "pool" not in asked[0][1] and "market" not in asked[0][1]


@pytest.mark.api
def test_a_bye_with_the_market_has_no_week_even_when_the_search_fails(authed_client, owned, facts, monkeypatch):
    from cv_core.errors import ServiceUnavailableError
    from services import week_desk
    asked = serve(monkeypatch, {features.TEAM_WEEK: week_answer})

    async def pool(team, day):
        raise ServiceUnavailableError("STREAMERS_UNAVAILABLE", "The free agents can't be read just now.")

    monkeypatch.setattr(week_desk, "_pool", pool)
    facts.body = None
    r = authed_client.get("/v1/internal/terminal/7/week", params={"market": "true"})
    assert r.status_code == 200 and r.json()["data"] is None and asked == []
    facts.body = FACTS
    r = authed_client.get("/v1/internal/terminal/7/week", params={"market": "true"})
    assert r.status_code == 503 and asked == []
