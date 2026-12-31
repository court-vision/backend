"""
/v1/internal/jobs/lineup/evaluate and the rest of the pipeline-token routes. No Clerk user — a
missing or wrong bearer is refused, the right one reaches the (stubbed) service.
"""

from contextlib import asynccontextmanager
from datetime import date, timedelta

import pytest

from schemas.common import ApiStatus
from schemas.lineup_editor import LineupEvaluationData, LineupEvaluationResp
from services.moves import lineup_editor_service as svc
from services.moves import pre_game

BODY = {"team_id": 21, "user_id": 11, "nba_date": "2026-10-20", "apply": False}


@pytest.fixture
def token(monkeypatch):
    monkeypatch.setenv("PIPELINE_API_TOKEN", "pipe-token")


@pytest.mark.api
def test_missing_bearer_is_refused(client, token):
    assert client.post("/v1/internal/jobs/lineup/evaluate", json=BODY).status_code in (401, 403)


@pytest.mark.api
def test_wrong_bearer_is_401(client, token):
    r = client.post("/v1/internal/jobs/lineup/evaluate", json=BODY, headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401


@pytest.mark.api
def test_right_bearer_reaches_the_service(client, token, monkeypatch):
    """With the team to itself: the team's own look may be doing the same."""
    seen = []

    @asynccontextmanager
    async def alone_on(team_id):
        seen.append(team_id)
        yield

    async def fake(req):
        seen.append(req)
        return LineupEvaluationResp(status=ApiStatus.SUCCESS, message="Lineup planned",
                                    data=LineupEvaluationData(outcome="planned", team_name="T"))

    monkeypatch.setattr(pre_game, "alone_on", alone_on)
    monkeypatch.setattr(svc.LineupEditorService, "evaluate", staticmethod(fake))
    r = client.post("/v1/internal/jobs/lineup/evaluate", json=BODY, headers={"Authorization": "Bearer pipe-token"})
    assert r.status_code == 200 and r.json()["data"]["outcome"] == "planned"
    held, req = seen
    assert held == req.team_id == 21 and req.apply is False and str(req.nba_date) == "2026-10-20"


@pytest.mark.api
def test_unconfigured_token_is_a_500(client, monkeypatch):
    monkeypatch.delenv("PIPELINE_API_TOKEN")
    r = client.post("/v1/internal/jobs/lineup/evaluate", json=BODY, headers={"Authorization": "Bearer x"})
    assert r.status_code == 500


# ---- /v1/internal/jobs/analyst ---------------------------------------------------

ANALYST_READ = "/v1/internal/jobs/analyst/read"
ANALYST_SPEND = "/v1/internal/jobs/analyst/spend"
AUTH = {"Authorization": "Bearer pipe-token"}
READ_BODY = {
    "season": "2026-27", "as_of": "2026-11-16", "player_id": 7, "name": "Player 7", "team": "DEN",
    "reasons": ["A new injury item since his last read"],
    "items": [{"ref": "news:91", "kind": "injury", "citable": True, "source": "espn_player_news",
               "text": "Player 7 (calf) will be re-evaluated in two weeks."}],
}


@pytest.fixture
def analyst_stub(monkeypatch):
    """The analyst's read and month, answered from memory; returns what it was asked."""
    from schemas.analyst import AnalystProposal, AnalystReadData, AnalystSpendData, AnalystUsage
    from services.dime import analyst

    asked = []

    async def read(req):
        asked.append(req)
        return AnalystReadData(
            outcome="read", prompt_version="analyst-1", month_spent_micros=18_200, month_cap_micros=40_000_000,
            proposal=AnalystProposal(decision="write", reason="Re-evaluated in two weeks.", kind="injury_current",
                                     return_date=date(2026, 12, 8), review_date=date(2026, 11, 30),
                                     confidence="likely", cites=["news:91"]),
            usage=AnalystUsage(model="claude-opus-5-5", input_tokens=2_000, output_tokens=500, cost_micros=18_000),
        )

    async def month():
        return AnalystSpendData(enabled=True, month_spent_micros=18_200, month_cap_micros=40_000_000,
                                read_max_micros=300_000, model="claude-opus-5-5", prompt_version="analyst-1")

    monkeypatch.setattr(analyst, "read", read)
    monkeypatch.setattr(analyst, "month", month)
    return asked


@pytest.mark.api
def test_the_analyst_routes_need_the_pipeline_token(client, token, analyst_stub):
    assert client.post(ANALYST_READ, json=READ_BODY).status_code in (401, 403)
    assert client.post(ANALYST_READ, json=READ_BODY, headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get(ANALYST_SPEND).status_code in (401, 403)
    assert analyst_stub == []


@pytest.mark.api
def test_an_analyst_read_answers_with_the_proposal_and_what_it_cost(client, token, analyst_stub):
    r = client.post(ANALYST_READ, json=READ_BODY, headers=AUTH)

    assert r.status_code == 200
    data = r.json()["data"]
    assert (data["outcome"], data["prompt_version"]) == ("read", "analyst-1")
    assert data["proposal"]["decision"] == "write" and data["proposal"]["return_date"] == "2026-12-08"
    assert data["proposal"]["cites"] == ["news:91"]
    assert data["usage"]["cost_micros"] == 18_000
    (req,) = analyst_stub
    assert (req.player_id, req.as_of, req.items[0].ref) == (7, date(2026, 11, 16), "news:91")


@pytest.mark.api
@pytest.mark.parametrize("change", [
    {"player_id": 0},
    {"name": ""},
    {"as_of": "soon"},
    {"items": [{"ref": "news:91", "kind": "injury", "citable": True, "source": "espn", "text": ""}]},
    {"items": [{"kind": "injury", "citable": True, "source": "espn", "text": "x"}]},
])
def test_an_analyst_read_refuses_a_request_it_cannot_read(client, token, analyst_stub, change):
    r = client.post(ANALYST_READ, json={**READ_BODY, **change}, headers=AUTH)

    assert r.status_code == 422 and analyst_stub == []


@pytest.mark.api
def test_an_analyst_read_while_the_ai_layer_is_off_asks_nothing(client, token, monkeypatch):
    from core.settings import settings
    from services.dime import service

    monkeypatch.setattr(settings, "ai_enabled", False)
    monkeypatch.setattr(service, "get_client", lambda: pytest.fail("no model call while off"))

    r = client.post(ANALYST_READ, json=READ_BODY, headers=AUTH)

    assert r.status_code == 200
    assert r.json()["data"]["outcome"] == "off" and r.json()["data"]["proposal"] is None


@pytest.mark.api
def test_the_analysts_month(client, token, analyst_stub):
    data = client.get(ANALYST_SPEND, headers=AUTH).json()["data"]

    assert (data["enabled"], data["month_spent_micros"], data["month_cap_micros"]) == (True, 18_200, 40_000_000)
    assert data["read_max_micros"] == 300_000


# ---- /v1/internal/jobs/ai: the AI spend page and its caps ------------------------

AI_SPEND = "/v1/internal/jobs/ai/spend"
AI_CAPS = "/v1/internal/jobs/ai/caps"
PIPE = {"Authorization": "Bearer pipe-token"}


@pytest.fixture
def spend_stub(monkeypatch):
    """The report and the cap writes, answered from memory; returns what each was asked."""
    from datetime import datetime, timezone

    from schemas.ai_spend import AiCapData, AiSpendApp, AiSpendLine, AiSpendReport
    from services.dime import spend_report

    asked = {"report": [], "set": []}

    async def report(days=30, now=None):
        asked["report"].append(days)
        return AiSpendReport(
            as_of=datetime(2026, 11, 20, 12, tzinfo=timezone.utc), month_start=date(2026, 11, 1),
            since=date(2026, 11, 20) - timedelta(days=days - 1), days=days,
            turn_max_micros=1_000_000, read_max_micros=300_000,
            lines=[AiSpendLine(line="analyst", spent_micros=2_400_000, open_micros=0, cap_micros=40_000_000,
                               default_cap_micros=40_000_000, cap_set=False)],
            app=AiSpendApp(spent_micros=2_400_000, open_micros=0, cap_micros=100_000_000,
                           default_cap_micros=100_000_000, cap_set=False),
            rows=[], usage=[], users=[], teams=[])

    async def set_cap(req, now=None):
        asked["set"].append(req)
        return AiCapData(line=req.line, user_id=req.user_id, cap_micros=25_000_000, default_cap_micros=50_000_000,
                         cap_set=req.monthly_usd is not None, updated_by=req.author)

    monkeypatch.setattr(spend_report, "report", report)
    monkeypatch.setattr(spend_report, "set_cap", set_cap)
    return asked


@pytest.mark.api
@pytest.mark.parametrize("method, path", [("get", AI_SPEND), ("put", AI_CAPS)])
def test_the_ai_spend_routes_take_the_pipeline_token(client, token, spend_stub, method, path):
    body = {"json": {"line": "desk", "monthly_usd": 10}} if method == "put" else {}
    assert getattr(client, method)(path, headers={"Authorization": "Bearer nope"}, **body).status_code == 401
    assert spend_stub == {"report": [], "set": []}


@pytest.mark.api
def test_the_report_is_over_the_days_asked_for(client, token, spend_stub):
    r = client.get(AI_SPEND, params={"days": 7}, headers=PIPE)

    assert r.status_code == 200
    assert r.json()["data"]["lines"][0]["spent_micros"] == 2_400_000
    assert r.json()["data"]["app"]["cap_micros"] == 100_000_000
    assert spend_stub["report"] == [7]


@pytest.mark.api
@pytest.mark.parametrize("days", [0, 91])
def test_the_window_is_one_to_ninety_days(client, token, spend_stub, days):
    assert client.get(AI_SPEND, params={"days": days}, headers=PIPE).status_code == 422
    assert spend_stub["report"] == []


@pytest.mark.api
def test_setting_a_user_s_cap_reaches_the_service(client, token, spend_stub):
    r = client.put(AI_CAPS, json={"line": "desk", "user_id": 11, "monthly_usd": "25.00", "author": "James"},
                   headers=PIPE)

    assert r.status_code == 200
    assert r.json()["message"] == "Set the desk cap for user 11 to $25.00"
    assert r.json()["data"]["cap_micros"] == 25_000_000
    req = spend_stub["set"][0]
    assert (req.line, req.user_id, str(req.monthly_usd), req.author) == ("desk", 11, "25.00", "James")


@pytest.mark.api
def test_the_whole_app_s_cap_is_set_on_line_app(client, token, spend_stub):
    r = client.put(AI_CAPS, json={"line": "app", "monthly_usd": 100, "author": "James"}, headers=PIPE)

    assert r.status_code == 200
    assert r.json()["message"] == "Set the whole app's cap to $100"
    assert (spend_stub["set"][0].line, spend_stub["set"][0].user_id) == ("app", None)


@pytest.mark.api
def test_a_null_cap_clears_it(client, token, spend_stub):
    r = client.put(AI_CAPS, json={"line": "analyst", "monthly_usd": None}, headers=PIPE)

    assert r.status_code == 200 and r.json()["message"] == "Cleared the analyst cap"
    assert spend_stub["set"][0].monthly_usd is None


@pytest.mark.api
@pytest.mark.parametrize("body", [
    {"line": "everything", "monthly_usd": 10},
    {"line": "desk", "monthly_usd": -1},
    {"line": "desk", "monthly_usd": 1000.01},
    {"line": "desk", "monthly_usd": "10.005"},
    {"line": "desk", "user_id": 0, "monthly_usd": 10},
])
def test_a_cap_out_of_bounds_is_refused_before_the_service(client, token, spend_stub, body):
    assert client.put(AI_CAPS, json=body, headers=PIPE).status_code == 422
    assert spend_stub["set"] == []


AI_BILL = "/v1/internal/jobs/ai/bill"


@pytest.mark.api
def test_the_bill_check_takes_the_pipeline_token_and_answers_its_state(client, token, monkeypatch):
    from datetime import datetime, timezone

    from schemas.ai_spend import AiBill
    from services.dime import bill

    reads = []

    async def read(now=None):
        reads.append(now)
        return AiBill(state="refused", message="Anthropic answered 401: invalid x-api-key",
                      read_at=datetime(2026, 11, 26, 12, tzinfo=timezone.utc))
    monkeypatch.setattr(bill, "read", read)

    assert client.get(AI_BILL, headers={"Authorization": "Bearer nope"}).status_code == 401
    assert reads == []
    r = client.get(AI_BILL, headers=PIPE)
    assert r.status_code == 200
    assert r.json()["message"] == "Bill check: refused"
    assert r.json()["data"]["state"] == "refused" and r.json()["data"]["months"] == []
    assert len(reads) == 1
