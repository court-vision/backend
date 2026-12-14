"""
/v1/internal/jobs/lineup/evaluate, /jobs/pickups/execute and /jobs/asks/run: the pipeline-token
routes. No Clerk user — a missing or wrong bearer is refused, the right one reaches
the (stubbed) service.
"""

from datetime import date, timedelta

import pytest

from core import pipeline_auth
from schemas.common import ApiStatus
from schemas.lineup_editor import LineupEvaluationData, LineupEvaluationResp
from schemas.scheduled_pickup import PickupExecuteData, PickupExecuteResp
from services import lineup_editor_service as svc
from services import scheduled_pickup_service as pickups
from services.ai import asks

BODY = {"team_id": 21, "user_id": 11, "nba_date": "2026-10-20", "apply": False}


@pytest.fixture
def token(monkeypatch):
    monkeypatch.setattr(pipeline_auth, "PIPELINE_API_TOKEN", "pipe-token")


@pytest.mark.api
def test_missing_bearer_is_refused(client, token):
    assert client.post("/v1/internal/jobs/lineup/evaluate", json=BODY).status_code in (401, 403)


@pytest.mark.api
def test_wrong_bearer_is_401(client, token):
    r = client.post("/v1/internal/jobs/lineup/evaluate", json=BODY, headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401


@pytest.mark.api
def test_right_bearer_reaches_the_service(client, token, monkeypatch):
    seen = []

    async def fake(req):
        seen.append(req)
        return LineupEvaluationResp(status=ApiStatus.SUCCESS, message="Lineup planned",
                                    data=LineupEvaluationData(outcome="planned", team_name="T"))

    monkeypatch.setattr(svc.LineupEditorService, "evaluate", staticmethod(fake))
    r = client.post("/v1/internal/jobs/lineup/evaluate", json=BODY, headers={"Authorization": "Bearer pipe-token"})
    assert r.status_code == 200 and r.json()["data"]["outcome"] == "planned"
    assert seen[0].team_id == 21 and seen[0].apply is False and str(seen[0].nba_date) == "2026-10-20"


@pytest.mark.api
def test_unconfigured_token_is_a_500(client, monkeypatch):
    monkeypatch.setattr(pipeline_auth, "PIPELINE_API_TOKEN", None)
    r = client.post("/v1/internal/jobs/lineup/evaluate", json=BODY, headers={"Authorization": "Bearer x"})
    assert r.status_code == 500


# ---- /v1/internal/jobs/asks/run --------------------------------------------------

ASKS = "/v1/internal/jobs/asks/run"


@pytest.mark.api
def test_asks_missing_or_wrong_bearer_is_refused(client, token):
    assert client.post(ASKS).status_code in (401, 403)
    assert client.post(ASKS, headers={"Authorization": "Bearer nope"}).status_code == 401


@pytest.mark.api
def test_asks_right_bearer_runs_one_look_and_says_what_started(client, token, monkeypatch):
    looks = []

    async def fake(now=None, ask_ids=None):
        looks.append(ask_ids)
        return {"off": False, "started": [{"ask_id": 5, "team_id": 21, "checkin_id": 9}], "waiting": 1,
                "closed": 2, "stale": 0, "requeued": 0}

    monkeypatch.setattr(asks, "run_due", fake)
    r = client.post(ASKS, headers={"Authorization": "Bearer pipe-token"})
    assert r.status_code == 200 and looks == [None]
    assert r.json()["data"] == {"off": False, "started": [{"ask_id": 5, "team_id": 21, "checkin_id": 9}],
                                "waiting": 1, "closed": 2, "stale": 0, "requeued": 0, "events": 0}
    assert r.json()["message"] == "Started 1 ask(s)"
    # cron-runner's call: the ask its due event names (migration 0070)
    body = {"trigger": "event", "events": [{"id": 3, "kind": "ask.due", "keys": {"asks": [5]},
                                            "at": "2026-11-22T23:00:00Z", "due_at": "2026-11-22T23:30:00Z"}]}
    r = client.post(ASKS, json=body, headers={"Authorization": "Bearer pipe-token"})
    assert r.status_code == 200 and looks == [None, [5]] and r.json()["data"]["events"] == 1


@pytest.mark.api
def test_checkins_right_bearer_looks_at_the_teams_named(client, token, monkeypatch):
    from services.ai import checkins

    looks = []

    async def fake(now=None, *, team_ids=None, checkin_ids=(), answering=()):
        looks.append((team_ids, list(checkin_ids)))
        return {"off": False, "teams": 1, "started": [], "missed": 0, "skipped": 0, "stale": 0, "requeued": 0}

    monkeypatch.setattr(checkins, "run_due", fake)
    body = {"trigger": "event", "events": [
        {"id": 3, "kind": "checkin.due", "keys": {"teams": [21]}, "at": "2026-11-22T23:00:00Z",
         "due_at": "2026-11-22T14:00:00Z"},
        {"id": 4, "kind": "checkin.stale", "keys": {"checkins": [40]}, "at": "2026-11-22T23:00:00Z",
         "due_at": "2026-11-22T14:16:00Z"}]}
    r = client.post("/v1/internal/jobs/checkins/run", json=body, headers={"Authorization": "Bearer pipe-token"})
    assert r.status_code == 200 and looks == [([21], [40])]
    assert r.json()["data"]["events"] == 2 and r.json()["message"] == "Started 0 check-in(s)"
    r = client.post("/v1/internal/jobs/checkins/run", headers={"Authorization": "Bearer pipe-token"})
    assert r.status_code == 200 and looks[-1] == (None, [])


# ---- /v1/internal/jobs/pickups/execute ------------------------------------------

PICKUPS = "/v1/internal/jobs/pickups/execute"


@pytest.mark.api
def test_pickups_missing_or_wrong_bearer_is_refused(client, token):
    assert client.post(PICKUPS, json={}).status_code in (401, 403)
    assert client.post(PICKUPS, json={}, headers={"Authorization": "Bearer nope"}).status_code == 401


@pytest.mark.api
def test_pickups_right_bearer_reaches_the_service_with_defaults(client, token, monkeypatch):
    seen = []

    async def fake(req):
        seen.append(req)
        return PickupExecuteResp(status=ApiStatus.SUCCESS, message="0 pickup(s) attempted",
                                 data=PickupExecuteData(due=0, results=[]))

    monkeypatch.setattr(pickups.ScheduledPickupService, "execute_due", staticmethod(fake))
    r = client.post(PICKUPS, json={}, headers={"Authorization": "Bearer pipe-token"})
    assert r.status_code == 200 and r.json()["data"] == {"due": 0, "results": [], "lanes": [], "requeued": 0}
    assert seen[0].limit == 4 and seen[0].now is None
    assert seen[0].pickup_ids is None and seen[0].lane_ids is None                  # no ids: every due row

    r = client.post(PICKUPS, json={"limit": 2, "now": "2026-10-22T00:05:00Z"}, headers={"Authorization": "Bearer pipe-token"})
    assert r.status_code == 200 and seen[1].limit == 2 and seen[1].now.isoformat() == "2026-10-22T00:05:00+00:00"
    assert client.post(PICKUPS, json={"limit": 0}, headers={"Authorization": "Bearer pipe-token"}).status_code == 422


@pytest.mark.api
def test_pickups_clock_override_without_an_offset_is_422(client, token, monkeypatch):
    seen = []

    async def fake(req):
        seen.append(req)
        return PickupExecuteResp(status=ApiStatus.SUCCESS, message="0 pickup(s) attempted",
                                 data=PickupExecuteData(due=0, results=[]))

    monkeypatch.setattr(pickups.ScheduledPickupService, "execute_due", staticmethod(fake))
    auth = {"Authorization": "Bearer pipe-token"}
    # read in the server's own zone it would claim rows for another instant than the caller meant
    assert client.post(PICKUPS, json={"now": "2026-10-22T00:05:00"}, headers=auth).status_code == 422
    assert seen == []
    r = client.post(PICKUPS, json={"now": "2026-10-21T20:05:00-04:00"}, headers=auth)
    assert r.status_code == 200 and seen[0].now.utcoffset() == timedelta(hours=-4)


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
    from services.ai import analyst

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
    from services.ai import service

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
    from services.ai import spend_report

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
    from services.ai import bill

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


# ---- /v1/internal/jobs/events/dime and /events/late-scratch (cron-runner's event jobs) ----------

EVENTS = {"trigger": "event", "events": [
    {"id": 7, "kind": "verdict.reaction", "at": "2026-12-10T22:40:02Z",
     "keys": {"players": [1641705], "dates": ["2026-12-10"], "changes": [
         {"player_id": 1641705, "game_date": "2026-12-10", "verdict": "out", "previous_verdict": "available",
          "reason": "Left Ankle; Sprain", "source": "nba_report", "changed_at": "2026-12-10T22:40:00+00:00"}]}},
    {"id": 8, "kind": "news.stored", "keys": {"items": [41]}, "at": "2026-12-10T22:41:00Z"},
]}


@pytest.mark.api
@pytest.mark.parametrize("path", ["/v1/internal/jobs/events/dime", "/v1/internal/jobs/events/late-scratch"])
def test_event_jobs_refuse_a_missing_or_wrong_bearer(client, token, path):
    assert client.post(path, json=EVENTS).status_code in (401, 403)
    assert client.post(path, json=EVENTS, headers={"Authorization": "Bearer nope"}).status_code == 401


@pytest.mark.api
def test_dime_events_reach_the_receiver(client, token, monkeypatch):
    from services.ai import events as ai_events

    seen = []

    async def receive(verdicts, news):
        seen.append((verdicts, news))
        return {"off": False, "teams": 1, "facts": 2, "recorded": 2, "started": []}

    monkeypatch.setattr(ai_events, "receive", receive)
    r = client.post("/v1/internal/jobs/events/dime", json=EVENTS, headers={"Authorization": "Bearer pipe-token"})

    assert r.status_code == 200 and r.json()["data"]["recorded"] == 2
    assert seen == [([(1641705, date(2026, 12, 10))], [41])]


@pytest.mark.api
def test_late_scratch_events_answer_500_when_a_change_must_be_sent_again(client, token, monkeypatch):
    from schemas.events import LateScratchEventsData, LateScratchEventsResp
    from services import event_jobs

    async def answer(req):
        assert [e.kind for e in req.events] == ["verdict.reaction", "news.stored"]
        return LateScratchEventsResp(status=ApiStatus.SERVER_ERROR, message="send the events again",
                                     data=LateScratchEventsData(changes=1, answered=[], already_answered=0,
                                                                unreadable=0))

    monkeypatch.setattr(event_jobs, "late_scratch", answer)
    r = client.post("/v1/internal/jobs/events/late-scratch", json=EVENTS,
                    headers={"Authorization": "Bearer pipe-token"})
    assert r.status_code == 500


# ---- /v1/internal/jobs/pickups/run and /ai/questions/redact (cron-runner's clock jobs, step 3) ------

@pytest.mark.api
@pytest.mark.parametrize("path", ["/v1/internal/jobs/pickups/run", "/v1/internal/jobs/ai/questions/redact"])
def test_clock_jobs_refuse_a_missing_or_wrong_bearer(client, token, path):
    assert client.post(path).status_code in (401, 403)
    assert client.post(path, headers={"Authorization": "Bearer nope"}).status_code == 401


@pytest.mark.api
def test_the_pickups_run_takes_the_due_events_or_no_body_and_a_limit(client, token, monkeypatch):
    from schemas.scheduled_pickup import PickupRunData, PickupRunResp
    from services import clock_jobs

    seen = []

    async def run(limit, req=None):
        seen.append((limit, req))
        return PickupRunResp(status=ApiStatus.SUCCESS, message="No scheduled pickups are due",
                             data=PickupRunData(ran=False))

    monkeypatch.setattr(clock_jobs, "pickups", run)
    auth = {"Authorization": "Bearer pipe-token"}
    assert client.post("/v1/internal/jobs/pickups/run", headers=auth).json()["data"]["ran"] is False
    assert client.post("/v1/internal/jobs/pickups/run?limit=6", headers=auth).status_code == 200
    assert client.post("/v1/internal/jobs/pickups/run?limit=0", headers=auth).status_code == 422
    assert seen == [(4, None), (6, None)]                     # a hand call: no body

    body = {"trigger": "event", "events": [
        {"id": 41, "kind": "pickup.due", "keys": {"pickups": [7]}, "at": "2026-12-13T15:00:00Z"},
        {"id": 42, "kind": "lane.due", "keys": {"lanes": [3]}, "at": "2026-12-13T15:00:01Z"}]}
    assert client.post("/v1/internal/jobs/pickups/run", json=body, headers=auth).status_code == 200
    limit, req = seen[-1]
    assert limit == 4 and [(e.id, e.kind, e.keys) for e in req.events] == [
        (41, "pickup.due", {"pickups": [7]}), (42, "lane.due", {"lanes": [3]})]
    assert client.post("/v1/internal/jobs/pickups/run", json={"events": [{"id": 0, "kind": "x"}]},
                       headers=auth).status_code == 422


@pytest.mark.api
def test_the_retention_sweep_answers_its_rows_and_500_when_it_fails(client, token, monkeypatch):
    from services.ai import questions

    rows = [5]

    async def sweep():
        if not rows:
            raise RuntimeError("database gone")
        return rows.pop()

    monkeypatch.setattr(questions, "_sweep", sweep)
    auth = {"Authorization": "Bearer pipe-token"}
    r = client.post("/v1/internal/jobs/ai/questions/redact", headers=auth)
    assert r.status_code == 200 and r.json()["data"] == {"redacted": 5}
    assert client.post("/v1/internal/jobs/ai/questions/redact", headers=auth).status_code == 500
