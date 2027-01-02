"""
The backend's contracts (api/contract.py) say what the backend really does. gofer's paths are the flow
routes main.py serves, and its webhooks are the commands the flow services send. The data platform's
paths are the job routes it calls. The type registry checks what a change to one would break
(.github/workflows/contract.yml).
"""

import pytest
from fastapi.routing import iter_route_contexts

from api.contract import contract, jobs_contract
from schemas import flows
from services.steps import pickup_flow

PREFIX = "/v1/internal/flows/"


@pytest.fixture(scope="module")
def doc() -> dict:
    return contract()


def _ref(content: dict) -> str:
    return content["application/json"]["schema"]["$ref"].rsplit("/", 1)[-1]


@pytest.mark.api
def test_its_paths_are_the_routes_served(doc):
    from main import app

    served = {r.path: r.methods for r in iter_route_contexts(app.routes) if (r.path or "").startswith(PREFIX)}
    assert {path: {method.upper() for method in ops} for path, ops in doc["paths"].items()} == served
    assert served and not [path for path in app.openapi()["paths"] if path.startswith(PREFIX)]


@pytest.mark.api
def test_its_webhooks_are_the_commands_sent(doc):
    commands = [c for c in vars(flows).values() if isinstance(c, flows.Command)]
    assert commands and set(commands) == {*flows.COMMANDS, *flows.GOING}
    assert {(name, _ref(hook["post"]["requestBody"]["content"]), _ref(hook["post"]["responses"]["200"]["content"]))
            for name, hook in doc["webhooks"].items()} == {
        (f"{c.object}/{c.handler}", c.takes.__name__, c.answers.__name__) for c in commands}
    assert {name for name, hook in doc["webhooks"].items() if hook["post"].get("deprecated")} == {
        f"{c.object}/{c.handler}" for c in flows.GOING}


@pytest.mark.api
def test_every_operation_has_a_name_of_its_own(doc):
    ids = [op["operationId"] for ops in (*doc["paths"].values(), *doc["webhooks"].values()) for op in ops.values()]
    assert sorted(ids) == [
        "account_save", "account_take", "answer_late_scratch", "ask_call_off", "ask_cancel", "ask_look", "ask_schedule",
        "ask_take", "attempt_pickup", "calendar_look", "cancel_ask", "cancel_pickup", "change_lane",
        "checkin_run", "decide_lanes", "lane_change", "lane_start", "lane_take", "lane_update",
        "league_moved", "league_open", "look_at_team", "pickup_cancel", "pickup_schedule", "pickups_cancel",
        "pickups_take", "read_timers", "redact_old_questions", "run_asks", "run_checkin", "save_settings",
        "start_lane", "store_ask", "take_facts", "team_look", "update_lane", "write_ask", "write_lane",
        "write_pickup", "write_settings"]


@pytest.mark.api
def test_ids_and_words_stay_named(doc):
    """What the registry builds distinct types from: an id inlined as a plain integer would be one anywhere."""
    schemas = doc["components"]["schemas"]
    counts = {("LanePlan", "attempts")}      # the integers that aren't ids
    commands = (*flows.COMMANDS, *flows.GOING)
    messages = {c.takes for c in commands} | {c.answers for c in commands} | {flows.LanePlan, flows.PickupTimer}
    for message in messages:
        for name, field in schemas[message.__name__]["properties"].items():
            shape = next((s for s in field.get("anyOf", ()) if s != {"type": "null"}), field)
            assert shape.get("type") != "integer" or (message.__name__, name) in counts, \
                f"{message.__name__}.{name} is a bare integer"
            assert shape.get("type") != "array" or "$ref" in shape["items"], f"{message.__name__}.{name} holds bare values"
    outcome = schemas["PickupOutcome"]
    assert set(pickup_flow.CANCEL_OUTCOMES) < set(outcome["enum"])
    assert len(outcome["x-enum-descriptions"]) == len(outcome["enum"])


# ---- backend-jobs: what the data platform calls ----

@pytest.fixture(scope="module")
def jobs_doc() -> dict:
    return jobs_contract()


@pytest.mark.api
def test_the_data_platforms_calls_are_routes_served(jobs_doc):
    from main import app

    asked = {(method.upper(), path): op["operationId"] for path, ops in jobs_doc["paths"].items() for method, op in ops.items()}
    assert asked == {
        ("POST", "/v1/internal/jobs/lineup/evaluate"): "evaluate_lineup",
        ("POST", "/v1/internal/jobs/daily-actions/run"): "run_daily_actions",
        ("POST", "/v1/internal/jobs/analyst/read"): "analyst_read",
        ("GET", "/v1/internal/jobs/analyst/spend"): "analyst_spend",
        ("GET", "/v1/internal/jobs/ai/spend"): "ai_spend",
        ("GET", "/v1/internal/jobs/ai/bill"): "ai_bill",
        ("PUT", "/v1/internal/jobs/ai/caps"): "ai_cap",
    }
    served = {(method, r.path) for r in iter_route_contexts(app.routes) for method in r.methods or ()}
    assert asked.keys() <= served


@pytest.mark.api
def test_what_it_answers_is_always_there_and_what_it_takes_may_be_left_out(jobs_doc):
    """FastAPI writes every field of an answer, so the reader may count on each, and is told when one goes."""
    schemas = jobs_doc["components"]["schemas"]
    for name in ("LineupEvaluationData", "LineupMoveResult", "DailyActionsRunData", "AnalystReadData", "AnalystUsage",
                 "AiSpendReport", "AiBill", "AiCapData"):
        assert set(schemas[name]["required"]) == schemas[name]["properties"].keys(), name
    assert schemas["LineupEvaluateReq"]["required"] == ["team_id", "user_id", "nba_date"]
    assert schemas["AiCapReq"]["required"] == ["line"]
    assert not [name for name in schemas if name.endswith(("-Input", "-Output"))]
