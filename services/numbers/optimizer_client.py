"""
The features service's client, and the stream planner on it (the "Rust stream planner and trade
finder" plan; "Facts in Python, processing in Rust" step 7c deleted the Python twins).

- `answer_plan` asks the service for the stream planner's plan (a lane's plan, Dime's
  plan_streams), waited for off the CPU pool so a slow service holds no CPU slot.
- `post` is every question to the service (`services.numbers.fantasy_client` asks its league, day and
  matchup questions through it too). It is a `features` span (`core.tracing.timed`), so the Latency
  page counts the service's time as features, not as our own code.
- What a route takes and answers is the service's own contract, generated in typestry: a
  `features.STREAM_PLAN` names the path, `features.PlanRequest` the body and `features.StreamPlan`
  the answer. `post` reads every answer against it, so a field that is missing, null where it can't
  be or of another type is a failed call here, and the code that reads an answer checks only what
  the contract can't say (that it is about the players sent). No shape of the service's is typed
  again in this repo: a message changes in the features repo, and a new typestry brings it here.
- A call that fails, or an answer that isn't the contract's, is logged `optimizer_answer_failed` and
  raised as `unavailable()` (503, `PRICING_UNAVAILABLE`): nothing works the answer out in Python.
- Every question is a point of the metric `features.answer` (`answered`, `unanswered`), which the
  data-platform dashboard's Latency page shows.
- Nothing is sent unless the service's address (`FEATURES_SERVER_ENDPOINT`) and the shared token
  (`FEATURES_TOKEN`) are both set; without them every question is `unavailable()`.

A plan's mappings travel as lists of pairs in the dicts' own order (`plan_request`), because that
order sets the order of the model's rows.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Mapping, Optional, Sequence

import httpx  # noqa: TID251 features' client
from metrics_client import in_a_row, metric, often, over
from typestry import Route, features

from cv_core.errors import ServiceUnavailableError
from cv_core.sports import SportKey
from core.http_phases import sync_phase_hooks
from cv_core.logging import get_logger
from core.request_timing import SERVICE_MS_ATTR
from core.settings import settings
from core.tracing import timed
from services.numbers import multi_stream_planner as msp
from services.numbers.stream_planner import DayPlayer, Stretch
from utils.constants import FEATURES_SERVER_ENDPOINT

log = get_logger("optimizer")

PLAN = features.STREAM_PLAN.name
# A plan solves in well under a second; one at the planner's time limit (10 s) still comes back,
# so the wait is the limit plus the trip.
PLAN_MARGIN_S = 5.0
# The client's default wait; every call names its own.
TIMEOUT = httpx.Timeout(20.0, connect=0.5)
# For a caller that gives its question a time of its own, or treats no answer in time as a case apart
Timeout = httpx.Timeout
TimedOut = httpx.TimeoutException
# A question the service couldn't answer (`unavailable`)
PRICING_UNAVAILABLE = "PRICING_UNAVAILABLE"

QUESTIONS = metric(
    "features.answer", "A question that we asked the features service", subject="question", unit="ms",
    alert=[
        in_a_row(5, across="question", level="critical", title="The features service answers nothing",
                 do="No desk can price a player until it does. Look at its logs on Railway, and restart it if it hangs."),
        often(10, of=50, level="warning", title="A question to the features service often gets no answer",
              do="The Latency page of the dashboard has the newest ones that failed, with why and what was asked. The "
                 "service's log on Railway has the same questions by their trace."),
        # An answer takes 0.01 to 0.3 s
        over(2000, count=25, of=50, level="warning", title="The features service is slow",
             do="Compare the service's own time with ours on the Latency page. If its own is long, look at its CPU and memory "
                "on Railway. If not, the wait is on our side of the call."),
    ])


class Paused(RuntimeError):
    """A question turned away unasked: the service timed out on its kind a moment ago, and a caller
    that pauses after a timeout doesn't ask again for a while. Recorded like any other failure."""

_client: Optional[httpx.Client] = None
_lock = threading.Lock()


def _token() -> Optional[str]:
    token = settings.features_token.get_secret_value() if settings.features_token else ""
    return token or None


def enabled() -> bool:
    """Whether the Rust service is asked at all: its address and the shared token are set."""
    return bool(FEATURES_SERVER_ENDPOINT) and _token() is not None


# ------------------------------- the stream planner's shapes ------------------------------- #


def _streamer(s: msp.Streamer) -> features.PlanStreamer:
    sent: features.PlanStreamer = {
        "player_id": int(s.player_id),
        "values": [float(v) for v in s.values],
        "eligible": sorted(int(x) for x in s.eligible),
        "available_from": int(s.available_from),
        "position": None if s.position is None else int(s.position),
        "no_add": sorted(int(d) for d in s.no_add),
        "kept": sorted(int(d) for d in s.kept),
    }
    if any(s.starts):
        sent["starts"] = [float(c) for c in s.starts]
    if any(kind is not None for kind in s.kinds):
        sent["kinds"] = list(s.kinds)
    return sent


def _rest_player(r: DayPlayer) -> features.RestPlayer:
    sent: features.RestPlayer = {"player_id": int(r.player_id), "value": float(r.value),
                                 "eligible": sorted(int(x) for x in r.eligible)}
    if r.starts:
        sent["starts"] = float(r.starts)
    return sent


def plan_request(holders: Sequence[msp.Streamer], candidates: Sequence[msp.Streamer],
                 rest_by_day: Sequence[Sequence[DayPlayer]], slot_counts: Mapping[int, int], *,
                 adds: Optional[int], day_limits: Optional[Sequence[Optional[int]]] = None,
                 rehold_after: int = 2, position_room: Optional[Mapping[int, Sequence[int]]] = None,
                 time_limit: float = msp.TIME_LIMIT_S, sport: SportKey = "nba",
                 starts_left: Optional[float] = None) -> features.PlanRequest:
    """`answer_plan`'s arguments as the service takes them."""
    sent: features.PlanRequest = {
        "holders": [_streamer(h) for h in holders],
        "candidates": [_streamer(c) for c in candidates],
        "rest_by_day": [[_rest_player(r) for r in day] for day in rest_by_day],
        "sport": sport,
        "slot_counts": [(int(s), int(n or 0)) for s, n in slot_counts.items()],
        "adds": None if adds is None else int(adds),
        "day_limits": None if day_limits is None else [None if d is None else int(d) for d in day_limits],
        "rehold_after": int(rehold_after),
        "position_room": None if position_room is None else
        [(int(pos), [int(r) for r in days]) for pos, days in position_room.items()],
        "time_limit": float(time_limit),
    }
    if starts_left is not None:
        sent["starts_left"] = float(starts_left)
    return sent


def plan_of(plan: features.StreamPlan) -> msp.MultiStreamPlan:
    """The service's plan in the planner's shapes."""
    return msp.MultiStreamPlan(
        holder_ids=tuple(plan["holder_ids"]),
        spots=tuple(tuple(spot) for spot in plan["spots"]),
        stretches=tuple(tuple(Stretch(r["player_id"], r["start"], r["end"], r["value"]) for r in spot)
                        for spot in plan["stretches"]),
        day_values=tuple(plan["day_values"]),
        value=plan["value"],
        hold_value=plan["hold_value"],
        adds=plan["adds"],
        switches=tuple(msp.Switch(s["day"], s["spot"], s["drop_id"], s["add_id"]) for s in plan["switches"]),
        optimal=plan["optimal"],
        marginals=tuple(tuple(m) for m in plan["marginals"]),
        hold_values=tuple(plan["hold_values"]),
        considered=frozenset(plan["considered"]),
    )


# ------------------------------- the calls ------------------------------- #


def _http() -> httpx.Client:
    global _client
    with _lock:
        if _client is None:
            _client = httpx.Client(base_url=FEATURES_SERVER_ENDPOINT, timeout=TIMEOUT,
                                   event_hooks=sync_phase_hooks())
        return _client


def post[Takes, Answers](route: Route[Takes, Answers], body: Takes, timeout: httpx.Timeout) -> Answers:
    """POST `body` to a route of the service's and return its answer, read against the contract
    (`Route.read`). Raises on any failure, an answer that isn't the contract's (pydantic's
    ValidationError, a ValueError) among them. The call is a `features` span, so a request's time on
    the service shows as features. The service's own time (`ms` in its answer) goes on the span, so
    the rest of the call reads as time on our own wire (core/request_timing.py)."""
    with timed("features", f"POST features {route.path}") as span:
        response = _http().post(route.path, json=body, headers={"Authorization": f"Bearer {_token()}"},
                                timeout=timeout)
        response.raise_for_status()
        answer = route.read(response.content)
        own = own_ms(answer)
        if own is not None:
            span.set_attribute(SERVICE_MS_ATTR, own)
        return answer


def own_ms(answer: object) -> Optional[float]:
    """The service's own time on a call; None from the one answer that carries none (a stream plan)."""
    ms = answer.get("ms") if isinstance(answer, dict) else None
    return None if ms is None else round(ms, 1)


# ------------------------------- Rust answers ------------------------------- #


def answered(endpoint: str, ms: float, service_ms: Optional[float] = None) -> None:
    """A question that got an answer we can use, and how long that took as we saw it. `service_ms` is the
    service's own part of it."""
    QUESTIONS.ok(value=round(ms, 1), question=endpoint, detail=None if service_ms is None else {"service_ms": service_ms})


def unanswered(endpoint: str, exc: Exception, context: Mapping[str, Any], ms: Optional[float] = None) -> None:
    """A question that got none. Only what kind of failure it was: a message can quote an answer."""
    if isinstance(exc, Paused):
        QUESTIONS.refused("not asked again so soon after it was slow", question=endpoint, detail=context)
        return
    why = f"answered {exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
    QUESTIONS.failed(why, value=None if ms is None else round(ms, 1), question=endpoint, detail=context)


def answer_failed(endpoint: str, exc: Exception, context: dict[str, Any], ms: Optional[float] = None) -> None:
    """Record a question that got no answer, and log it with its message."""
    unanswered(endpoint, exc, context, ms)
    _note(endpoint, exc, context)


def _note(endpoint: str, exc: Exception, context: dict[str, Any]) -> None:
    log.warning("optimizer_answer_failed", endpoint=endpoint, error=type(exc).__name__,
                detail=str(exc)[:200], **context)


def unavailable() -> ServiceUnavailableError:
    """The error a question the service couldn't answer raises (503, `PRICING_UNAVAILABLE`): the desk
    shows its message, Dime reads it as a tool's error and says it couldn't price, a job skips."""
    return ServiceUnavailableError(PRICING_UNAVAILABLE,
                                   "The pricing engine couldn't answer just now, so this can't be priced. "
                                   "Try again in a minute.")


def failed(endpoint: str, exc: Exception, context: Optional[Mapping[str, Any]] = None,
           ms: Optional[float] = None) -> ServiceUnavailableError:
    """Record a question the service couldn't answer (`answer_failed`) and give the error to raise."""
    answer_failed(endpoint, exc, dict(context or {}), ms)
    return unavailable()


def failed_here(endpoint: str, exc: Exception, context: Optional[Mapping[str, Any]] = None) -> ServiceUnavailableError:
    """`failed` for a slip on our own side: our read of what the question needs, or our use of a good answer. It is no
    point of `features.answer`: our database being down must not say that the features service is."""
    _note(endpoint, exc, dict(context or {}))
    return unavailable()


def since(started: float) -> float:
    """Milliseconds from `started`, a time.perf_counter()."""
    return (time.perf_counter() - started) * 1000


# ------------------------------- the stream planner ------------------------------- #


def answer_plan(holders: Sequence[msp.Streamer], candidates: Sequence[msp.Streamer],
                rest_by_day: Sequence[Sequence[DayPlayer]], slot_counts: Mapping[int, int], *,
                adds: Optional[int], day_limits: Optional[Sequence[Optional[int]]] = None,
                rehold_after: int = 2, position_room: Optional[Mapping[int, Sequence[int]]] = None,
                time_limit: float = msp.TIME_LIMIT_S, sport: SportKey = "nba", starts_left: Optional[float] = None,
                context: Optional[Mapping[str, Any]] = None) -> msp.MultiStreamPlan:
    """The stream planner's plan, from the service, for a lineup of `sport`'s slots. `starts_left`: the starts
    the league's limit still has room for. Raises `unavailable()` when the service isn't
    set up or the call fails (logged and recorded with `context`, e.g. which caller). Blocks on the
    network: call it off the event loop, and off the CPU pool (`asyncio.to_thread`), so a slow
    service holds no CPU slot."""
    ctx = dict(context or {})
    if not enabled():
        raise failed(PLAN, RuntimeError("the features service isn't set up"), ctx)
    started = time.perf_counter()
    try:
        body = plan_request(holders, candidates, rest_by_day, slot_counts, adds=adds, day_limits=day_limits,
                            rehold_after=rehold_after, position_room=position_room, time_limit=time_limit,
                            sport=sport, starts_left=starts_left)
        answer = post(features.STREAM_PLAN, body, httpx.Timeout(time_limit + PLAN_MARGIN_S, connect=0.5))
        rust_ms = since(started)
        plan = plan_of(answer)
        # what the contract can't say: a row for each spot sent, over every day sent
        if len(plan.spots) != len(holders):
            raise ValueError(f"{len(plan.spots)} spots for {len(holders)} holders")
        if any(len(row) != len(rest_by_day) for row in plan.spots):
            raise ValueError(f"spot rows do not cover {len(rest_by_day)} days")
    except Exception as exc:
        raise failed(PLAN, exc, ctx, since(started)) from None
    answered(PLAN, rust_ms)
    log.info("optimizer_answered", endpoint=PLAN, rust_ms=round(rust_ms, 1), spots=len(holders),
             candidates=len(candidates), days=len(rest_by_day), optimal=plan.optimal, adds=plan.adds, **ctx)
    return plan
