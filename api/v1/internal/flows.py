"""
The steps of the durable flows on Restate (Backboard row `restate-flows`), called by the flows
service with the shared pipeline bearer token.

    POST /v1/internal/flows/pickups/{id}/write      store the checked row under its id (an upsert)
    POST /v1/internal/flows/pickups/{id}/cancel     cancel it, if it is still the team's and pending
    POST /v1/internal/flows/pickups/{id}/attempt    one attempt, if it is due
    POST /v1/internal/flows/lanes/{team}/write      store a stream lane under its id
    POST /v1/internal/flows/lanes/{team}/update     pause, resume or stop one, or change its emails
    POST /v1/internal/flows/lanes/{team}/decide     make the team's due decisions
    POST /v1/internal/flows/asks/{team}/write       store what the user asked Dime to do, under its id
    POST /v1/internal/flows/asks/{team}/cancel      call one off
    POST /v1/internal/flows/asks/{team}/run         start the team's asks that are due
    POST /v1/internal/flows/late-scratches/answer   the swap a verdict change calls for, on every team
    POST /v1/internal/flows/facts                   whose teams what came in from outside is about
    POST /v1/internal/flows/teams/{team}/look       a look at a team: its daily actions and lineup, a check-in
    POST /v1/internal/flows/checkins/{id}/run       run one of Dime's check-ins to its end
    POST /v1/internal/flows/accounts/{user}/write   store settings a user saved
    POST /v1/internal/flows/questions/redact        the daily sweep of old question texts
    POST /v1/internal/flows/timers                  every timer the rows call for

What each step takes and answers is in schemas/flows.py. These routes and models are written out as the
backend's contract (api/contract.py), which the flows service's Go types are generated from: a step's
function name is what it is called there (`write_pickup`).

Every business outcome is a 200 answer (`data.outcome`), so Restate retries a step only when the
step itself failed (a 5xx, a dropped connection). Each step is safe to run twice. main.py leaves the
routes out of the app's own OpenAPI: only the flows service calls them.
"""

from fastapi import APIRouter, Security

from cv_core.pipeline_auth import verify_pipeline_token
from schemas.common import ApiStatus
from schemas.flows import (
    AskAnswer,
    AskStepResp,
    CancelAsk,
    CameIn,
    CancelPickup,
    ChangeLane,
    CheckinStepResp,
    FactsStepResp,
    LaneAnswer,
    LaneStepResp,
    LookAtTeam,
    PickupAnswer,
    PickupStepResp,
    RetentionStepResp,
    RunCheckin,
    SaveSettings,
    ScheduleAsk,
    SchedulePickup,
    ScratchedPlayer,
    ScratchStepResp,
    SettingsAnswer,
    SettingsStepResp,
    StartLane,
    TakeAsk,
    TakeLane,
    TakeSettings,
    TeamStepResp,
    TimersStepResp,
    UpdateLane,
)
from services.steps import (
    ask_flow,
    checkin_flow,
    facts_flow,
    flow_timers,
    lane_flow,
    late_scratch_flow,
    pickup_flow,
    retention_flow,
    settings_flow,
    team_flow,
)

router = APIRouter(prefix="/flows", tags=["internal flows"], dependencies=[Security(verify_pipeline_token)])


def _resp(got: PickupAnswer) -> PickupStepResp:
    return PickupStepResp(status=ApiStatus.SUCCESS, message=got.outcome, data=got)


@router.post("/pickups/{pickup_id}/write", response_model=PickupStepResp)
async def write_pickup(pickup_id: int, req: SchedulePickup):
    """Store the checked row under its id. Run again, it answers the row it stored."""
    return _resp(await pickup_flow.write(pickup_id, req))


@router.post("/pickups/{pickup_id}/cancel", response_model=PickupStepResp)
async def cancel_pickup(pickup_id: int, req: CancelPickup):
    """Cancel the row, if it is the team's and pending."""
    return _resp(await pickup_flow.cancel_step(pickup_id, req.team_id))


@router.post("/pickups/{pickup_id}/attempt", response_model=PickupStepResp)
async def attempt_pickup(pickup_id: int):
    """Make one attempt, if it is due, and email the owner once it settles."""
    return _resp(await pickup_flow.attempt(pickup_id))


def _lane(got: LaneAnswer) -> LaneStepResp:
    return LaneStepResp(status=ApiStatus.SUCCESS, message=got.outcome, data=got)


@router.post("/lanes/{team_id}/write", response_model=LaneStepResp)
async def write_lane(team_id: int, req: TakeLane):
    """Store the checked lane under its id. Run again, it answers the lane it stored."""
    return _lane(await lane_flow.write(team_id, req))


@router.post("/lanes/{team_id}/update", response_model=LaneStepResp)
async def update_lane(team_id: int, req: UpdateLane):
    """Pause, resume or stop a lane, or change where its owner hears of it."""
    return _lane(await lane_flow.update_step(team_id, req))


@router.post("/lanes/{team_id}/start", response_model=LaneStepResp, deprecated=True)
async def start_lane(team_id: int, req: StartLane):
    """write_lane, as it was asked for before TakeLane."""
    return _lane(await lane_flow.start_step(team_id, req))


@router.post("/lanes/{team_id}/change", response_model=LaneStepResp, deprecated=True)
async def change_lane(team_id: int, req: ChangeLane):
    """update_lane, as it was asked for before UpdateLane."""
    return _lane(await lane_flow.change_step(team_id, req))


@router.post("/lanes/{team_id}/decide", response_model=LaneStepResp)
async def decide_lanes(team_id: int):
    """Make the team's due decisions: each lane keeps its player for the day, or schedules a switch."""
    return _lane(await lane_flow.decide(team_id))


def _ask(got: AskAnswer) -> AskStepResp:
    return AskStepResp(status=ApiStatus.SUCCESS, message=got.outcome, data=got)


@router.post("/asks/{team_id}/write", response_model=AskStepResp)
async def write_ask(team_id: int, req: TakeAsk):
    """Store the ask under its id. Run again, it answers as it did."""
    return _ask(await ask_flow.write(team_id, req))


@router.post("/asks/{team_id}/store", response_model=AskStepResp, deprecated=True)
async def store_ask(team_id: int, req: ScheduleAsk):
    """write_ask, as it was asked for before TakeAsk."""
    return _ask(await ask_flow.store(team_id, req))


@router.post("/asks/{team_id}/cancel", response_model=AskStepResp)
async def cancel_ask(team_id: int, req: CancelAsk):
    """Call the ask off, if it is the team's and hasn't run."""
    return _ask(await ask_flow.cancel_step(team_id, req))


@router.post("/asks/{team_id}/run", response_model=AskStepResp)
async def run_asks(team_id: int):
    """Start the team's oldest ask that is due, as a check-in that goes on by itself."""
    return _ask(await ask_flow.run(team_id))


@router.post("/late-scratches/answer", response_model=ScratchStepResp)
async def answer_late_scratch(req: ScratchedPlayer):
    """Make, or suggest, the swap a verdict change calls for on every team that wants one, once each."""
    got = await late_scratch_flow.answer(req)
    return ScratchStepResp(status=ApiStatus.SUCCESS, message=got.outcome, data=got)


@router.post("/facts", response_model=FactsStepResp)
async def take_facts(req: CameIn):
    """Say whose teams the verdicts, the news and a change to the schedule are about. Run again, it says the same."""
    got = await facts_flow.take(req)
    return FactsStepResp(status=ApiStatus.SUCCESS, message=got.did, data=got)


@router.post("/teams/{team_id}/look", response_model=TeamStepResp)
async def look_at_team(team_id: int, req: LookAtTeam):
    """Look at a team: make its daily actions and set or suggest its lineup when they are due, record what came
    in about its players, start a check-in that is due, and say when to look next."""
    got = await team_flow.look(team_id, req)
    return TeamStepResp(status=ApiStatus.SUCCESS, message=got.did, data=got)


@router.post("/checkins/{checkin_id}/run", response_model=CheckinStepResp)
async def run_checkin(checkin_id: int, req: RunCheckin):
    """Run a claimed check-in to its end, minutes at most. Asked again while it runs, it waits for that end;
    asked again after its process died, it runs it again."""
    got = await checkin_flow.run(checkin_id, req)
    return CheckinStepResp(status=ApiStatus.SUCCESS, message=got.outcome, data=got)


def _settings(got: SettingsAnswer) -> SettingsStepResp:
    return SettingsStepResp(status=ApiStatus.SUCCESS, message=got.outcome, data=got)


@router.post("/accounts/{user_id}/write", response_model=SettingsStepResp)
async def write_settings(user_id: int, req: TakeSettings):
    """Store the settings a user saved, and say which objects have to look again. Run again, it answers as it
    did."""
    return _settings(await settings_flow.write_step(user_id, req))


@router.post("/accounts/{user_id}/save", response_model=SettingsStepResp, deprecated=True)
async def save_settings(user_id: int, req: SaveSettings):
    """write_settings, as it was asked for before TakeSettings."""
    return _settings(await settings_flow.save_step(user_id, req))


@router.post("/questions/redact", response_model=RetentionStepResp)
async def redact_old_questions():
    """Clear the text and context of every question past its 90 days, and say when the next sweep is."""
    got = await retention_flow.sweep()
    return RetentionStepResp(status=ApiStatus.SUCCESS, message="redacted", data=got)


@router.post("/timers", response_model=TimersStepResp)
async def read_timers():
    """Every timer the rows call for, for the flows service to set the ones it doesn't hold."""
    return TimersStepResp(status=ApiStatus.SUCCESS, message="timers", data=await flow_timers.timers())
