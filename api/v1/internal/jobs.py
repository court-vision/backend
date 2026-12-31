"""
Service-to-service jobs the data-platform asks for, authenticated with the shared
pipeline bearer token (`PIPELINE_API_TOKEN`). gofer's flows call api/v1/internal/flows.py. No user
identity: the caller names the user and team, and ownership is re-checked here.
"""

from fastapi import APIRouter, Query, Security

from cv_core.pipeline_auth import verify_pipeline_token
from core.responses import respond
from schemas.ai_spend import AiBillResp, AiCapReq, AiCapResp, AiSpendResp
from schemas.analyst import AnalystReadReq, AnalystReadResp, AnalystSpendResp
from schemas.common import ApiStatus
from schemas.daily_actions import DailyActionsRunReq, DailyActionsRunResp
from schemas.lineup_editor import LineupEvaluateReq, LineupEvaluationResp
from services import pre_game
from services.ai import analyst, bill, spend_report
from services.daily_actions_job import DailyActionsJob
from services.lineup_editor_service import LineupEditorService

router = APIRouter(prefix="/jobs", tags=["internal jobs"], dependencies=[Security(verify_pipeline_token)])


@router.post("/lineup/evaluate", response_model=LineupEvaluationResp, deprecated=True)
async def evaluate_lineup(req: LineupEvaluateReq):
    """Plan today's fill-only moves for one team; apply them when `apply` is set.

    Called by data-platform's lineup-alerts pipeline until its look before the first tip is gone: a team's own
    look here does the same (services/pre_game.py), and only one of the two has the team at a time.
    Business outcomes are reported in `data.outcome`, never raised.
    """
    async with pre_game.alone_on(req.team_id):
        return respond(await LineupEditorService.evaluate(req))


@router.post("/daily-actions/run", response_model=DailyActionsRunResp, deprecated=True)
async def run_daily_actions(req: DailyActionsRunReq):
    """Make one team's daily actions at Act: the Week desk's IR moves and a free agent for each
    open roster spot, never a drop.

    Called by data-platform's daily_actions pipeline until its look before the first tip is gone, as
    `evaluate_lineup` is. The outcome is reported in `data.outcome`, never raised: applied (with the IR
    moves and pickups made, and `held` when something was left), noop, skipped (why), rejected
    or failed (nothing went).
    """
    async with pre_game.alone_on(req.team_id):
        return respond(await DailyActionsJob.run(req))


@router.post("/analyst/read", response_model=AnalystReadResp)
async def analyst_read(req: AnalystReadReq):
    """One read of one player by the live rankings' analyst (the Live rankings plan, step 4).

    Called by data-platform's analyst pipeline for each player its morning
    screen picks, with what the live projection assumes about him and the stored
    items about him. The answer is a proposal in the projection's own inputs (a
    return date, minutes, a share of the offense, an end, the items it rests
    on), or that nothing should be written. Nothing is written here: the data
    platform checks the proposal against its stored items and bounds and owns
    the tables. `data.outcome` carries every business result (`read`, `declined`,
    `malformed`, `budget`, `off`); only a provider failure is an error, and the
    pipeline reads the player again on its next run.
    """
    data = await analyst.read(req)
    return respond(AnalystReadResp(status=ApiStatus.SUCCESS, message=f"Analyst read: {data.outcome}", data=data))


@router.get("/analyst/spend", response_model=AnalystSpendResp)
async def analyst_spend():
    """What the analyst's reads have spent this month and what they may, for the
    data platform's morning digest."""
    data = await analyst.month()
    return respond(AnalystSpendResp(status=ApiStatus.SUCCESS, message="Analyst spend this month", data=data))


@router.get("/ai/spend", response_model=AiSpendResp)
async def ai_spend(days: int = Query(30, ge=1, le=spend_report.MAX_DAYS,
                                     description="How many UTC days back, today included")):
    """What AI has spent, for the data platform's AI spend page: this month against
    each line's cap (the desk, Dime's check-ins, the analyst) and against the whole
    app's, the ledger over the window split by day, feature, user and team, what each call's record says it used
    (model and tokens), and every user with spend or a cap, with their caps."""
    data = await spend_report.report(days)
    return respond(AiSpendResp(status=ApiStatus.SUCCESS, message=f"AI spend over {days} days", data=data))


@router.get("/ai/bill", response_model=AiBillResp)
async def ai_bill():
    """The bill check, for the data platform's AI spend page: what Anthropic bills the
    organization, last month and this one by UTC day and by API key, beside the ledger.
    Read with ANTHROPIC_ADMIN_KEY and kept 5 minutes; `state` says why when it couldn't be
    read (no key, a refused key). No model call: it spends nothing."""
    data = await bill.read()
    return respond(AiBillResp(status=ApiStatus.SUCCESS, message=f"Bill check: {data.state}", data=data))


@router.put("/ai/caps", response_model=AiCapResp)
async def ai_cap(req: AiCapReq):
    """Set a line's monthly cap, the whole app's (`line` app), or one user's cap on the
    desk or autopilot line, from the next reservation on. `monthly_usd` null clears it:
    the environment's number applies again (and a user's desk cap is an equal part of
    the desk's)."""
    data = await spend_report.set_cap(req)
    what = ("whole app's cap" if req.line == "app" else f"{req.line} cap") + (
        f" for user {req.user_id}" if req.user_id is not None else "")
    message = f"Cleared the {what}" if req.monthly_usd is None else f"Set the {what} to ${req.monthly_usd}"
    return respond(AiCapResp(status=ApiStatus.SUCCESS, message=message, data=data))
