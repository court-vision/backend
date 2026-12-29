"""
Commands to the durable flows on Restate (Backboard row `restate-flows`): scheduled pickups, stream
lanes, the user's asks and settings, and the teams Dime runs. Each command, what it takes and what it
answers are in schemas/flows.py.

A command goes to Restate's ingress first and waits: Restate saves it, runs the flow's handler in
the flows service, and the handler's first step calls back into the backend's step routes
(api/v1/internal/flows.py) to write the row. So the write and what follows it (the row's timer)
are one durable flow, with nothing between them that could be lost. The call answers with what the
step answered, and the desk reads its own write.

    POST {RESTATE_INGRESS_URL}/{Object}/{key}/{handler}     idempotency-key: <the command's key>
                                                            x-cv-command: v1=<signature>

Restate's ingress takes calls from anything on the private network, so the flows service runs a
command only when the backend signed it: the HMAC-SHA256, under the pipeline token (which flows
holds for its step calls), of "{Object}/{key}/{handler}", a newline and the body as sent
(cv_core.flows, which the data platform sends with too; gofer's internal/flows/command.go checks it).

The same idempotency key sent again returns the first answer (or waits on the first call while it
runs), so a call that lost its connection is sent again with it. Restate takes 5 to 7 seconds to
restart, so the sends are spread over about ten (`PAUSES`): a command sent while it is down waits
for it instead of failing. All of them together take no longer than one command may
(`restate_timeout_seconds`). A call that times out isn't sent again (Restate has it and is still
running it). When Restate can't be reached, answers an error or a body that isn't the command's
answer, or doesn't answer in time, the call raises FlowsUnavailable (503 FLOWS_UNAVAILABLE), and the
command settles what happened itself:

- A pickup (services/pickup_flow.py) leaves a cancelled row under its id, which a late write finds.
- A lane or an ask (services/lane_flow.py, services/ask_flow.py) carries `good_until`, the moment its
  caller stops waiting. Its step does nothing after that, so once it has passed (`wait_out`) the
  database says for good whether it got in.
- Whatever only stops something (cancel, pause, stop) is then done in the database directly. The
  timer the flow still holds finds nothing to do and ends.
- A save of settings (services/settings_flow.py) is then written directly, by the same step.

A 404 is Restate saying it knows no such handler (a flows service that doesn't serve it yet, or no
longer): nothing was taken.

`ask` is a command whose caller waits a moment for the answer and can do without it (a page that wants our
copy of a league brought up to date before it draws, and otherwise reads ESPN itself). Its 404 is NotServed,
which is no fault of anybody's.

`send` is a command nobody waits on: a hint that something an object waits for has changed. One that
is lost costs time, never the work: the object's own timer comes round later.

With no RESTATE_INGRESS_URL the command's step runs right here, in a development environment only
(`run`): the row is written, and nothing times it. On Railway that is an outage (FlowsUnavailable).
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, Optional

import httpx  # noqa: TID251 Restate's client
from pydantic import ValidationError

from cv_core import flows
from cv_core.flows import Command, Message
from cv_core.errors import ServiceUnavailableError
from cv_core.logging import get_logger
from core.settings import settings

log = get_logger("flows_client")

PAUSES = (0.5, 1.0, 2.0, 3.0, 3.0)     # before each send of a call after the first, all with its idempotency key
HINT_SENDS = 3                         # of a `send`, one after the other: a hint isn't worth waiting for
CONNECT_SECONDS = 3.0
STEP_MARGIN = timedelta(seconds=2)     # a step checks `good_until` this long before its caller gives up

_client: Optional[httpx.AsyncClient] = None


class FlowsUnavailable(ServiceUnavailableError):
    error_code = "FLOWS_UNAVAILABLE"
    default_message = "The scheduler didn't answer. Reload to see whether it was saved, then try again."
    log_level = "error"
    maybe_taken = True     # Restate may have the command, and may still run it (`_untaken` says when not)


class NotServed(Exception):
    """Restate knows no such handler: the flows service doesn't serve it yet, or no longer. Nothing was taken."""


class TooLate(Exception):
    """A step that got its locks after its command's `good_until`: it writes nothing."""


def in_time(good_until: Optional[datetime]) -> None:
    """Called by a step inside its transaction, once it holds the locks it waited for: a wait on a busy
    database can outlast the caller, who has then been told it didn't happen. Raises TooLate."""
    if good_until is not None and datetime.now(timezone.utc) > good_until:
        raise TooLate()


def _untaken() -> FlowsUnavailable:
    """The command never reached Restate, so nothing will run it."""
    exc = FlowsUnavailable()
    exc.maybe_taken = False
    return exc


def good_until() -> datetime:
    """The `good_until` of a command sent now: just before its caller stops waiting."""
    return datetime.now(timezone.utc) + timedelta(seconds=settings.restate_timeout_seconds) - STEP_MARGIN


async def wait_out(until: datetime) -> None:
    """Until a step that began in time has had time to write: after this, what the database says about
    a command that went unanswered is final."""
    await asyncio.sleep(max((until + STEP_MARGIN - datetime.now(timezone.utc)).total_seconds(), 0))  # noqa: TID251 until a step that began in time has written


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=httpx.Timeout(settings.restate_timeout_seconds, connect=CONNECT_SECONDS))
    return _client


def _request(command: Command, key: str | int, message: Message, idempotency_key: str, *,
             wait: bool = True) -> flows.Request:
    return flows.request(settings.restate_ingress_url or "", settings.pipeline_api_token.get_secret_value(), command,
                         key, message, idempotency_key=idempotency_key, wait=wait)


async def run[In: Message, Out: Message](command: Command[In, Out], key: str | int, message: In, *,
                                         idempotency_key: str, step: Callable[[], Awaitable[Out]]) -> Out:
    """`call`, or with no Restate in a development environment, the command's own `step` here."""
    if settings.restate_ingress_url:
        return await call(command, key, message, idempotency_key=idempotency_key)
    if settings.environment != "development":
        log.error("flows_not_configured", obj=command.object, key=str(key), handler=command.handler)
        raise _untaken()
    log.warning("flows_step_run_here", obj=command.object, key=str(key), handler=command.handler)
    return await step()


async def send(command: Command, key: str | int, message: Message, *, idempotency_key: str) -> bool:
    """Send `command` and don't wait for it to run. True once Restate has it. Never raises: what it
    tells the object, the object finds out by itself later."""
    if not settings.restate_ingress_url:
        return False
    sent = _request(command, key, message, idempotency_key, wait=False)
    last = ""
    for _ in range(HINT_SENDS):
        try:
            resp = await _http().post(sent.url, content=sent.body, headers=sent.headers)
        except httpx.HTTPError as exc:
            last = f"{type(exc).__name__}: {exc}"
            continue
        if resp.status_code < 300:
            return True
        last = f"{resp.status_code}: {resp.text[:300]}"
        if resp.status_code == 404:
            # The flows service doesn't serve this one (yet): the bus still does its work
            log.info("flows_send_not_served", obj=command.object, key=str(key), handler=command.handler)
            return False
        if resp.status_code not in (502, 503, 504):
            break
    log.warning("flows_send_failed", obj=command.object, key=str(key), handler=command.handler, error=last)
    return False


async def ask[In: Message, Out: Message](command: Command[In, Out], key: str | int, message: In, *,
                                         seconds: float) -> Optional[Out]:
    """Send `command` once and wait `seconds` at most for its answer, for a caller who can do without it: None when it
    didn't come, for whatever reason. Restate may still run it. Raises NotServed when it can't."""
    if not settings.restate_ingress_url:
        return None
    sent = _request(command, key, message, str(uuid.uuid4()))
    try:
        async with asyncio.timeout(seconds):        # httpx's own is for each read of the answer, not for all of it
            resp = await _http().post(sent.url, content=sent.body, headers=sent.headers,
                                      timeout=httpx.Timeout(seconds, connect=min(CONNECT_SECONDS, seconds)))
        if resp.status_code < 300:
            return command.answers.model_validate_json(resp.content)
        if resp.status_code == 404:
            log.info("flows_ask_not_served", obj=command.object, key=str(key), handler=command.handler)
            raise NotServed()
        last = f"{resp.status_code}: {resp.text[:300]}"
    except (httpx.HTTPError, TimeoutError) as exc:
        last = f"{type(exc).__name__}: {exc}"
    except ValidationError as exc:
        last = f"not a {command.answers.__name__}: {exc.errors(include_url=False)}"[:600]
    log.warning("flows_ask_unanswered", obj=command.object, key=str(key), handler=command.handler, error=last)
    return None


async def call[In: Message, Out: Message](command: Command[In, Out], key: str | int, message: In, *,
                                          idempotency_key: str) -> Out:
    """Send `command` to its object under `key` and wait for its answer."""
    obj, handler = command.object, command.handler
    sent = _request(command, key, message, idempotency_key)
    last, maybe_taken = "", False
    gives_up = time.monotonic() + settings.restate_timeout_seconds
    for n, pause in enumerate((0.0, *PAUSES), start=1):
        if gives_up - time.monotonic() - pause <= STEP_MARGIN.total_seconds():
            break       # its step would find it too late, so nobody waits out the pause for it
        await asyncio.sleep(pause)  # noqa: TID251 before asking Restate again, within its caller's time
        left = gives_up - time.monotonic()
        try:
            resp = await _http().post(sent.url, content=sent.body, headers=sent.headers,
                                      timeout=httpx.Timeout(left, connect=min(CONNECT_SECONDS, left)))
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            last = f"{type(exc).__name__}: {exc}"      # no connection: this send never left
            log.warning("flows_call_unanswered", obj=obj, key=str(key), handler=handler, send=n, error=last)
            continue
        except httpx.TimeoutException as exc:
            # Restate has the command and is still running it: the same key would only wait on it again.
            last, maybe_taken = f"{type(exc).__name__}: {exc}", True
            break
        except httpx.HTTPError as exc:
            last, maybe_taken = f"{type(exc).__name__}: {exc}", True
            log.warning("flows_call_unanswered", obj=obj, key=str(key), handler=handler, send=n, error=last)
            continue
        if resp.status_code == 404:
            last = f"404: {resp.text[:300]}"       # no such handler: nothing ran, unless an earlier send did
            break
        maybe_taken = True
        if resp.status_code < 300:
            try:
                return command.answers.model_validate_json(resp.content)
            except ValidationError as exc:
                last = f"{resp.status_code} without a {command.answers.__name__}: {exc.errors(include_url=False)}"[:600]
                break
        last = f"{resp.status_code}: {resp.text[:300]}"
        if resp.status_code not in (502, 503, 504):
            break   # the flow answered with an error (it gave up on its step): sending again changes nothing
        log.warning("flows_call_unanswered", obj=obj, key=str(key), handler=handler, send=n, error=last)
    log.error("flows_call_failed", obj=obj, key=str(key), handler=handler, error=last)
    failed = FlowsUnavailable(data={"handler": f"{obj}.{handler}"})
    failed.maybe_taken = maybe_taken
    raise failed
