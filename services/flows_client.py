"""
Commands to the durable flows on Restate (Backboard row `restate-flows`, step 1: the pickup pilot).
Each command, what it takes and what it answers are in cv-core's catalog (cv_core.catalog).

A command goes to Restate's ingress first and waits: Restate saves it, runs the flow's handler in
the flows service, and the handler's first step calls back into the backend's step routes
(api/v1/internal/flows.py) to write the row. So the write and what follows it (the pickup's timer)
are one durable flow, with no event on the bus between them. The call answers with what the step
answered, and the desk reads its own write.

    POST {RESTATE_INGRESS_URL}/{Object}/{key}/{handler}     idempotency-key: <the command's key>
                                                            x-cv-command: v1=<signature>

Restate's ingress takes calls from anything on the private network, so the flows service runs a
command only when the backend signed it: the HMAC-SHA256, under the pipeline token (which flows
holds for its step calls), of "{Object}/{key}/{handler}", a newline and the body as sent (`sign`;
cron-runner's internal/flows/command.go checks it).

The same idempotency key sent again returns the first answer (or waits on the first call while it
runs), so a call that lost its connection is sent once more with it. A call that times out isn't
sent again (Restate has it and is still running it). When Restate can't be reached, answers an
error or a body that isn't the command's answer, or doesn't answer in time, the call raises
FlowsUnavailable (503 FLOWS_UNAVAILABLE), and the command settles what happened itself
(pickup_flow.schedule).

The pilot: pickups on James's Finest Team (21) and Minomjep (24), both free for any writes, and
only while RESTATE_INGRESS_URL is set. A stream lane's pickups stay on the due events (lanes are
step 3). Every other team's pickups are timed by their due events, as before.
"""

from __future__ import annotations

import hashlib
import hmac
from typing import Optional

import httpx
from cv_core.catalog.base import Command, Message
from pydantic import ValidationError

from core.errors import ServiceUnavailableError
from core.logging import get_logger
from core.settings import settings

log = get_logger("flows_client")

PILOT_TEAM_IDS = frozenset({21, 24})   # James's Finest Team, Minomjep
SENDS = 3                              # the first send, and two more with the same idempotency key

_client: Optional[httpx.AsyncClient] = None


class FlowsUnavailable(ServiceUnavailableError):
    error_code = "FLOWS_UNAVAILABLE"
    default_message = "The scheduler didn't answer. Reload to see whether it was saved, then try again."
    log_level = "error"


def pickups_in_flows(team_id: int) -> bool:
    """Whether this team's pickups are commands to the Pickup object."""
    return bool(settings.restate_ingress_url) and team_id in PILOT_TEAM_IDS


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=httpx.Timeout(settings.restate_timeout_seconds, connect=3.0))
    return _client


def sign(obj: str, key: str | int, handler: str, raw: bytes) -> str:
    """The command's signature, as the flows service checks it."""
    mac = hmac.new(settings.pipeline_api_token.get_secret_value().encode(), digestmod=hashlib.sha256)
    mac.update(f"{obj}/{key}/{handler}\n".encode())
    mac.update(raw)
    return "v1=" + mac.hexdigest()


async def call[In: Message, Out: Message](command: Command[In, Out], key: str | int, message: In, *,
                                          idempotency_key: str) -> Out:
    """Send `command` to its object under `key` and wait for its answer."""
    obj, handler = command.object, command.handler
    url = f"{(settings.restate_ingress_url or '').rstrip('/')}/{obj}/{key}/{handler}"
    raw = message.model_dump_json().encode()
    headers = {"content-type": "application/json", "idempotency-key": idempotency_key,
               "x-cv-command": sign(obj, key, handler, raw)}
    last = ""
    for send in range(1, SENDS + 1):
        try:
            resp = await _http().post(url, content=raw, headers=headers)
        except httpx.TimeoutException as exc:
            # Restate has the command and is still running it: the same key would only wait on it again.
            last = f"{type(exc).__name__}: {exc}"
            break
        except httpx.HTTPError as exc:
            last = f"{type(exc).__name__}: {exc}"
            log.warning("flows_call_unanswered", obj=obj, key=str(key), handler=handler, send=send, error=last)
            continue
        if resp.status_code < 300:
            try:
                return command.answers.model_validate_json(resp.content)
            except ValidationError as exc:
                last = f"{resp.status_code} without a {command.answers.__name__}: {exc.errors(include_url=False)}"[:600]
                break
        last = f"{resp.status_code}: {resp.text[:300]}"
        if resp.status_code not in (502, 503, 504):
            break   # the flow answered with an error (it gave up on its step): sending again changes nothing
        log.warning("flows_call_unanswered", obj=obj, key=str(key), handler=handler, send=send, error=last)
    log.error("flows_call_failed", obj=obj, key=str(key), handler=handler, error=last)
    raise FlowsUnavailable(data={"handler": f"{obj}.{handler}"})
