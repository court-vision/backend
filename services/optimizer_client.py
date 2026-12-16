"""
The features service's client, and the stream planner on it (the "Rust stream planner and trade
finder" plan; "Facts in Python, processing in Rust" step 7c deleted the Python twins).

- `answer_plan` asks the service for the stream planner's plan (a lane's plan, Dime's
  plan_streams), waited for off the CPU pool so a slow service holds no CPU slot.
- `post` and `get` are every call to the service (`services.fantasy_client` asks its league,
  day and matchup questions through `post` too). Each is a `features` span (`core.tracing.timed`),
  so the Latency page counts the service's time as features, not as our own code.
- A call that fails, or an answer that doesn't read back, is logged `optimizer_answer_failed`,
  recorded as a `failed` row in ops.optimizer_shadows (`services.optimizer_shadows`, the
  data-platform dashboard's Latency page), and raised as `unavailable()` (503,
  `PRICING_UNAVAILABLE`): nothing works the answer out in Python.
- Nothing is sent unless the service's address (`FEATURES_SERVER_ENDPOINT`) and the shared token
  (`FEATURES_TOKEN`) are both set; without them every question is `unavailable()`.

The plan's wire format (`plan_request`) is the service's: mappings travel as lists of pairs in the
dicts' own order, because that order sets the order of the model's rows. `line_from_json` reads the
streaming line's matchups (`/v1/league/line`, `services.streaming_line_service`).
"""

from __future__ import annotations

import math
import threading
import time
from typing import Any, Callable, Mapping, Optional, Sequence

import httpx

from core.errors import ServiceUnavailableError
from core.http_phases import sync_phase_hooks
from core.logging import get_logger
from core.request_timing import SERVICE_MS_ATTR
from core.settings import settings
from core.tracing import timed
from services import multi_stream_planner as msp
from services import optimizer_shadows as shadows
from services.stream_planner import DayPlayer, Stretch
from utils.constants import FEATURES_SERVER_ENDPOINT

log = get_logger("optimizer")

PLAN_PATH = "/v1/stream/plan"
# A plan solves in well under a second; one at the planner's time limit (10 s) still comes back,
# so the wait is the limit plus the trip.
PLAN_MARGIN_S = 5.0
# The client's default wait; every call names its own.
TIMEOUT = httpx.Timeout(20.0, connect=0.5)
# A question the service couldn't answer (`unavailable`)
PRICING_UNAVAILABLE = "PRICING_UNAVAILABLE"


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


# ------------------------------- the wire format ------------------------------- #


def _streamer(s: msp.Streamer) -> dict[str, Any]:
    return {
        "player_id": int(s.player_id),
        "values": [float(v) for v in s.values],
        "eligible": sorted(int(x) for x in s.eligible),
        "available_from": int(s.available_from),
        "position": None if s.position is None else int(s.position),
        "no_add": sorted(int(d) for d in s.no_add),
        "kept": sorted(int(d) for d in s.kept),
    }


def plan_request(holders: Sequence[msp.Streamer], candidates: Sequence[msp.Streamer],
                 rest_by_day: Sequence[Sequence[DayPlayer]], slot_counts: Mapping[int, int], *,
                 adds: Optional[int], day_limits: Optional[Sequence[Optional[int]]] = None,
                 rehold_after: int = 2, position_room: Optional[Mapping[int, Sequence[int]]] = None,
                 time_limit: float = msp.TIME_LIMIT_S) -> dict[str, Any]:
    """`answer_plan`'s arguments as the service takes them."""
    return {
        "holders": [_streamer(h) for h in holders],
        "candidates": [_streamer(c) for c in candidates],
        "rest_by_day": [[{"player_id": int(r.player_id), "value": float(r.value),
                          "eligible": sorted(int(x) for x in r.eligible)} for r in day] for day in rest_by_day],
        "slot_counts": [[int(s), int(n or 0)] for s, n in slot_counts.items()],
        "adds": None if adds is None else int(adds),
        "day_limits": None if day_limits is None else [None if d is None else int(d) for d in day_limits],
        "rehold_after": int(rehold_after),
        "position_room": None if position_room is None else
        [[int(pos), [int(r) for r in days]] for pos, days in position_room.items()],
        "time_limit": float(time_limit),
    }


def plan_from_json(d: Mapping[str, Any]) -> msp.MultiStreamPlan:
    """The service's plan in the planner's shapes. ValueError when a number in it isn't one
    (serde_json writes a NaN as null): a failed call."""
    num = lambda xs, name: tuple(_number(x, name) for x in xs)    # noqa: E731
    return msp.MultiStreamPlan(
        holder_ids=tuple(_count(x, "holder_ids") for x in d["holder_ids"]),
        spots=tuple(tuple(_count(x, "spots") for x in s) for s in d["spots"]),
        stretches=tuple(tuple(Stretch(_count(r["player_id"], "player_id"), _count(r["start"], "start"),
                                      _count(r["end"], "end"), _number(r["value"], "stretch value"))
                              for r in spot)
                        for spot in d["stretches"]),
        day_values=num(d["day_values"], "day_values"),
        value=_number(d["value"], "value"),
        hold_value=_number(d["hold_value"], "hold_value"),
        adds=_count(d["adds"], "adds"),
        switches=tuple(msp.Switch(_count(s["day"], "day"), _count(s["spot"], "spot"),
                                  _count(s["drop_id"], "drop_id"), _count(s["add_id"], "add_id"))
                       for s in d["switches"]),
        optimal=bool(d["optimal"]),
        marginals=tuple(num(m, "marginals") for m in d["marginals"]),
        hold_values=num(d["hold_values"], "hold_values"),
        considered=frozenset(_count(x, "considered") for x in d["considered"]),
    )


# ------------------------------- the streaming line ------------------------------- #

def _number(value: Any, name: str) -> float:
    """A finite number from an answer, or ValueError: serde_json writes a NaN or an infinity as
    null, and a null kept in an answer would fail later, far from the call."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} is not a finite number: {value!r}")
    return value


def _count(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} is not a whole number: {value!r}")
    return value


def _maybe(read: Callable[[Any, str], Any], value: Any, name: str) -> Any:
    return None if value is None else read(value, name)


def _service_ms(answer: Mapping[str, Any]) -> Optional[float]:
    """The service's own time from an answer, for the log only: anything else than a finite
    number reads as None, so it never fails an answer."""
    ms = answer.get("ms")
    if isinstance(ms, bool) or not isinstance(ms, (int, float)) or not math.isfinite(ms):
        return None
    return round(float(ms), 1)


def line_from_json(d: Mapping[str, Any]) -> Any:
    """The service's answer for one matchup as a `MatchupLine`. ValueError when a number in it
    isn't one: a failed call."""
    from services import streaming_line as sl

    return sl.MatchupLine(
        days=_count(d["days"], "days"),
        adds=_maybe(_count, d["adds"], "adds"),
        base=_number(d["base"], "base"),
        lanes=tuple(sl.Lane(_count(ln["lane"], "lane"), _count(ln["holder"], "holder"),
                            _number(ln["total"], "total"), _number(ln["gain"], "gain"),
                            _count(ln["adds"], "lane adds"), bool(ln["optimal"]))
                    for ln in d["lanes"]),
        worth_running=_count(d["worth_running"], "worth_running"),
        line=_maybe(_number, d["line"], "line"),
        line_low=_maybe(_number, d["line_low"], "line_low"),
        games=_number(d["games"], "games"),
        low_games=_number(d["low_games"], "low_games"),
        streamed=tuple(_count(k, "streamed") for k in d["streamed"]),
        worth={int(k): _number(v, "worth") for k, v in d["worth"]},
    )


def _http() -> httpx.Client:
    global _client
    with _lock:
        if _client is None:
            _client = httpx.Client(base_url=FEATURES_SERVER_ENDPOINT, timeout=TIMEOUT,
                                   event_hooks=sync_phase_hooks())
        return _client


def post(path: str, payload: Mapping[str, Any], timeout: httpx.Timeout) -> dict[str, Any]:
    """POST `payload` to the service's `path` and return its answer (raises on any failure). The
    call is a `features` span, so a request's time on the service shows as features. The
    service's own time (`ms` in its answer) goes on the span, so the rest of the call reads as
    time on our own wire (core/request_timing.py)."""
    with timed("features", f"POST features {path}") as span:
        response = _http().post(path, json=payload, headers={"Authorization": f"Bearer {_token()}"},
                                timeout=timeout)
        response.raise_for_status()
        answer = response.json()
        own = _own_ms(answer)
        if own is not None:
            span.set_attribute(SERVICE_MS_ATTR, own)
        return answer


def _own_ms(answer: Any) -> Optional[float]:
    """The service's own time on a call: its work (`ms`) plus any wait for a CPU it reports
    (`waited_ms`); None when it reports no work time (a plan answer)."""
    if not isinstance(answer, Mapping):
        return None
    ms = _service_ms(answer)
    if ms is None:
        return None
    waited = _service_ms({"ms": answer.get("waited_ms")})
    return round(ms + (waited or 0.0), 1)


def get(path: str, timeout: httpx.Timeout) -> dict[str, Any]:
    """GET the service's `path` and return its answer (raises on any failure), a `features` span."""
    with timed("features", f"GET features {path}"):
        response = _http().get(path, headers={"Authorization": f"Bearer {_token()}"}, timeout=timeout)
        response.raise_for_status()
        return response.json()


def request_plan(payload: Mapping[str, Any], timeout: httpx.Timeout) -> dict[str, Any]:
    """POST a plan request to the service and return its plan (raises on any failure)."""
    return post(PLAN_PATH, payload, timeout)


# ------------------------------- Rust answers ------------------------------- #


def answer_failed(endpoint: str, exc: Exception, context: dict[str, Any]) -> None:
    log.warning("optimizer_answer_failed", endpoint=endpoint, error=type(exc).__name__,
                detail=str(exc)[:200], **context)
    shadows.record(endpoint, "failed", error=type(exc).__name__, context=context,
                   detail={"message": str(exc)[:200]})


def unavailable() -> ServiceUnavailableError:
    """The error a question the service couldn't answer raises (503, `PRICING_UNAVAILABLE`): the desk
    shows its message, Dime reads it as a tool's error and says it couldn't price, a job skips."""
    return ServiceUnavailableError(PRICING_UNAVAILABLE,
                                   "The pricing engine couldn't answer just now, so this can't be priced. "
                                   "Try again in a minute.")


def failed(endpoint: str, exc: Exception, context: Optional[Mapping[str, Any]] = None) -> ServiceUnavailableError:
    """Record a question the service couldn't answer (`answer_failed`) and give the error to raise."""
    answer_failed(endpoint, exc, dict(context or {}))
    return unavailable()


# ------------------------------- the stream planner ------------------------------- #


def answer_plan(holders: Sequence[msp.Streamer], candidates: Sequence[msp.Streamer],
                rest_by_day: Sequence[Sequence[DayPlayer]], slot_counts: Mapping[int, int], *,
                adds: Optional[int], day_limits: Optional[Sequence[Optional[int]]] = None,
                rehold_after: int = 2, position_room: Optional[Mapping[int, Sequence[int]]] = None,
                time_limit: float = msp.TIME_LIMIT_S, context: Optional[Mapping[str, Any]] = None
                ) -> msp.MultiStreamPlan:
    """The stream planner's plan, from the service. Raises `unavailable()` when the service isn't
    set up or the call fails (logged and recorded with `context`, e.g. which caller). Blocks on the
    network: call it off the event loop, and off the CPU pool (`asyncio.to_thread`), so a slow
    service holds no CPU slot."""
    ctx = dict(context or {})
    if not enabled():
        raise failed("stream_plan", RuntimeError("the features service isn't set up"), ctx)
    try:
        payload = plan_request(holders, candidates, rest_by_day, slot_counts, adds=adds, day_limits=day_limits,
                               rehold_after=rehold_after, position_room=position_room, time_limit=time_limit)
        started = time.perf_counter()
        answer = request_plan(payload, httpx.Timeout(time_limit + PLAN_MARGIN_S, connect=0.5))
        rust_ms = (time.perf_counter() - started) * 1000
        plan = plan_from_json(answer)
        if len(plan.spots) != len(holders):
            raise ValueError(f"{len(plan.spots)} spots for {len(holders)} holders")
        if any(len(row) != len(rest_by_day) for row in plan.spots):
            raise ValueError(f"spot rows do not cover {len(rest_by_day)} days")
    except Exception as exc:
        raise failed("stream_plan", exc, ctx) from None
    log.info("optimizer_answered", endpoint="stream_plan", rust_ms=round(rust_ms, 1), spots=len(holders),
             candidates=len(candidates), days=len(rest_by_day), optimal=plan.optimal, adds=plan.adds, **ctx)
    return plan
