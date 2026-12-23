"""
The steps of the durable flows on Restate (Backboard row `restate-flows`), called by the flows
service with the shared pipeline bearer token. Step 1, the pilot: the Pickup object's three steps.

    POST /v1/internal/flows/pickups/{id}/write      store the checked row under its id (an upsert)
    POST /v1/internal/flows/pickups/{id}/cancel     cancel it, if it is still the team's and pending
    POST /v1/internal/flows/pickups/{id}/attempt    one attempt, made as the executor makes one

What each step takes and answers is in schemas/flows.py. These routes and models are written out as the
backend's contract (api/contract.py), which the flows service's Go types are generated from: a step's
function name is what it is called there (`write_pickup`).

Every business outcome is a 200 answer (`data.outcome`), so Restate retries a step only when the
step itself failed (a 5xx, a dropped connection). Each step is safe to run twice. A write for a team
outside the pilot is a 403, which the flow does not retry. main.py leaves the routes out of the app's
own OpenAPI: only the flows service calls them.
"""

from fastapi import APIRouter, Security

from core.pipeline_auth import verify_pipeline_token
from schemas.common import ApiStatus
from schemas.flows import CancelPickup, PickupAnswer, PickupStepResp, SchedulePickup
from services import pickup_flow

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
    """Make one attempt, as the executor makes one, and email the owner once it settles."""
    return _resp(await pickup_flow.attempt(pickup_id))
