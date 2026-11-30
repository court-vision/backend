"""
The Rust optimizers on the features service (the "Rust stream planner and trade finder" plan,
step 1): the stream planner, called in shadow.

The features service runs a Rust port of `services.multi_stream_planner.plan_streams` that is
built to give the same plan for the same input (the same program, solved by the same HiGHS
release). Until it has shown that in production, Python answers every request and Rust is asked
the same question on the side:

- `plan_streams` here has the planner's signature. It runs the Python planner and returns its
  plan, then hands the same inputs to a background thread that asks the service and compares
  the two plans, logging `optimizer_parity` with both timings. The caller never waits on it.
- Nothing is sent unless the service's address (`FEATURES_SERVER_ENDPOINT`) and the shared token
  (`FEATURES_TOKEN`) are both set; without the token this module is the Python planner alone.
- A shadow call that can't run (the service down, slow or refusing) logs `optimizer_shadow_failed`
  and changes nothing. At most `SHADOW_QUEUE` comparisons wait at once; more are skipped.

The wire format (`plan_request`, `plan_from_json`) is the service's: mappings travel as lists of
pairs in the dicts' own order, because that order sets the order of the model's rows.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Mapping, Optional, Sequence

import httpx

from core.logging import get_logger
from core.settings import settings
from services import multi_stream_planner as msp
from services.lineup_planner import ACTIVE_SLOT_IDS
from services.stream_planner import DayPlayer, Stretch, best_lineup_value
from utils.constants import FEATURES_SERVER_ENDPOINT

log = get_logger("optimizer")

PLAN_PATH = "/v1/stream/plan"
# The planner's own limit is 10 s; the service gets a little more, network included.
PLAN_TIMEOUT = httpx.Timeout(15.0, connect=0.5)
SHADOW_QUEUE = 4
# Plans whose points differ by less than this are the same plan to the planner (it compares
# points to the nearest UNIT); values recomputed from the same holders agree far closer.
TIE = msp.UNIT / 2
CLOSE = 1e-6

_executor: Optional[ThreadPoolExecutor] = None
_client: Optional[httpx.Client] = None
_lock = threading.Lock()
_queued = 0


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
    """`plan_streams`'s arguments as the service takes them."""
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


def plan_to_json(plan: msp.MultiStreamPlan) -> dict[str, Any]:
    """A plan as the service returns one."""
    return {
        "holder_ids": list(plan.holder_ids),
        "spots": [list(s) for s in plan.spots],
        "stretches": [[{"player_id": r.player_id, "start": r.start, "end": r.end, "value": r.value} for r in spot]
                      for spot in plan.stretches],
        "day_values": list(plan.day_values),
        "value": plan.value,
        "hold_value": plan.hold_value,
        "adds": plan.adds,
        "switches": [{"day": s.day, "spot": s.spot, "drop_id": s.drop_id, "add_id": s.add_id} for s in plan.switches],
        "optimal": plan.optimal,
        "marginals": [list(m) for m in plan.marginals],
        "hold_values": list(plan.hold_values),
        "considered": sorted(plan.considered),
    }


def plan_from_json(d: Mapping[str, Any]) -> msp.MultiStreamPlan:
    """The service's plan as the planner's own."""
    return msp.MultiStreamPlan(
        holder_ids=tuple(d["holder_ids"]),
        spots=tuple(tuple(s) for s in d["spots"]),
        stretches=tuple(tuple(Stretch(r["player_id"], r["start"], r["end"], r["value"]) for r in spot)
                        for spot in d["stretches"]),
        day_values=tuple(d["day_values"]),
        value=d["value"],
        hold_value=d["hold_value"],
        adds=d["adds"],
        switches=tuple(msp.Switch(s["day"], s["spot"], s["drop_id"], s["add_id"]) for s in d["switches"]),
        optimal=d["optimal"],
        marginals=tuple(tuple(m) for m in d["marginals"]),
        hold_values=tuple(d["hold_values"]),
        considered=frozenset(d["considered"]),
    )


def _close(a: Sequence[float], b: Sequence[float]) -> bool:
    return len(a) == len(b) and all(abs(x - y) <= CLOSE * max(1.0, abs(x)) for x, y in zip(a, b))


def points(plan: Mapping[str, Any], request: Mapping[str, Any]) -> int:
    """A plan's first objective level as the planner scores it, in UNITs: each day's best lineup of
    the rest of the roster and the spots' players, every value rounded to the nearest UNIT first
    (`multi_stream_planner`'s `seat`), so plans the planner ranks equal score equal."""
    seats = {int(s): int(n) for s, n in request["slot_counts"] if s in ACTIVE_SLOT_IDS and int(n or 0) > 0}
    players = {p["player_id"]: p for p in [*request["holders"], *request["candidates"]]}

    def units(pid: int, value: float, eligible: Sequence[int]) -> DayPlayer:
        return DayPlayer(pid, float(round(value / msp.UNIT)), frozenset(eligible))

    total = 0
    for d, rest in enumerate(request["rest_by_day"]):
        day = [units(r["player_id"], r["value"], r["eligible"]) for r in rest]
        held = [s[d] for s in plan["spots"]]
        day += [units(pid, players[pid]["values"][d], players[pid]["eligible"]) for pid in held]
        total += round(best_lineup_value(day, seats))
    return total


def compare(python: Mapping[str, Any], rust: Mapping[str, Any],
            request: Optional[Mapping[str, Any]] = None) -> tuple[str, list[str]]:
    """How two plans (`plan_to_json`'s shape) compare: "same" (the same holders every day and the
    same values), "tie" (other holders, equal on every level the planner ranks plans by: points to
    the nearest UNIT, adds, switches today, and both proven or not), or "mismatch", with the fields
    that differ. With the `request` both answered, points are scored exactly as the planner scores
    them (`points`); without it, plans whose values are within half a UNIT count as equal."""
    today = lambda p: sum(1 for s in p["switches"] if s["day"] == 0)       # noqa: E731
    if request is not None:
        same_points = points(python, request) == points(rust, request)
    else:
        same_points = abs(python["value"] - rust["value"]) < TIE
    level = [k for k, same in (
        ("value", same_points),
        ("adds", python["adds"] == rust["adds"]),
        ("switches_today", today(python) == today(rust)),
        ("optimal", python["optimal"] == rust["optimal"]),
        ("considered", list(python["considered"]) == list(rust["considered"])),
    ) if not same]
    if level:
        return "mismatch", level
    if [list(s) for s in python["spots"]] != [list(s) for s in rust["spots"]]:
        return "tie", ["spots"]
    off = [k for k in ("day_values", "hold_values") if not _close(python[k], rust[k])]
    off += [k for k in ("value", "hold_value") if not _close([python[k]], [rust[k]])]
    if len(python["marginals"]) != len(rust["marginals"]) or \
            any(not _close(a, b) for a, b in zip(python["marginals"], rust["marginals"])):
        off.append("marginals")
    runs = lambda p: [[(r["player_id"], r["start"], r["end"]) for r in s] for s in p["stretches"]]  # noqa: E731
    worth = lambda p: [r["value"] for s in p["stretches"] for r in s]                                # noqa: E731
    if runs(python) != runs(rust) or not _close(worth(python), worth(rust)):
        off.append("stretches")
    if python["switches"] != rust["switches"]:
        off.append("switches")
    return ("mismatch", off) if off else ("same", [])


# ------------------------------- the calls ------------------------------- #


def _http() -> httpx.Client:
    global _client
    with _lock:
        if _client is None:
            _client = httpx.Client(base_url=FEATURES_SERVER_ENDPOINT, timeout=PLAN_TIMEOUT)
        return _client


def request_plan(payload: Mapping[str, Any]) -> dict[str, Any]:
    """POST a plan request to the service and return its plan (raises on any failure)."""
    response = _http().post(PLAN_PATH, json=payload, headers={"Authorization": f"Bearer {_token()}"})
    response.raise_for_status()
    return response.json()


def _shadow(payload: dict[str, Any], python: dict[str, Any], python_ms: float, context: dict[str, Any]) -> None:
    global _queued
    try:
        started = time.perf_counter()
        rust = request_plan(payload)
        rust_ms = (time.perf_counter() - started) * 1000
        verdict, fields = compare(python, rust, payload)
        log_fn = log.warning if verdict == "mismatch" else log.info
        log_fn("optimizer_parity", endpoint="stream_plan", verdict=verdict, fields=fields,
               python_ms=round(python_ms, 1), rust_ms=round(rust_ms, 1),
               spots=len(payload["holders"]), candidates=len(payload["candidates"]),
               days=len(payload["rest_by_day"]), python_value=python["value"], rust_value=rust["value"],
               **context)
    except Exception as exc:   # a shadow call never touches the answer
        log.warning("optimizer_shadow_failed", endpoint="stream_plan", error=type(exc).__name__,
                    detail=str(exc)[:200], **context)
    finally:
        with _lock:
            _queued -= 1


def _submit(build: Callable[[], dict[str, Any]], plan: msp.MultiStreamPlan, python_ms: float,
            context: dict[str, Any]) -> None:
    """Queue one comparison, unless `SHADOW_QUEUE` already wait: the payload is built (on the
    caller's thread, from inputs it may reuse) only once a place is held."""
    global _executor, _queued
    with _lock:
        if _queued >= SHADOW_QUEUE:
            log.info("optimizer_shadow_skipped", endpoint="stream_plan", queued=_queued, **context)
            return
        if _executor is None:
            _executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="optimizer-shadow")
        _queued += 1
    try:
        _executor.submit(_shadow, build(), plan_to_json(plan), python_ms, context)
    except Exception as exc:
        with _lock:
            _queued -= 1
        log.warning("optimizer_shadow_failed", endpoint="stream_plan", error=type(exc).__name__,
                    detail=str(exc)[:200], **context)


def plan_streams(holders: Sequence[msp.Streamer], candidates: Sequence[msp.Streamer],
                 rest_by_day: Sequence[Sequence[DayPlayer]], slot_counts: Mapping[int, int], *,
                 adds: Optional[int], day_limits: Optional[Sequence[Optional[int]]] = None,
                 rehold_after: int = 2, position_room: Optional[Mapping[int, Sequence[int]]] = None,
                 time_limit: float = msp.TIME_LIMIT_S, context: Optional[Mapping[str, Any]] = None
                 ) -> msp.MultiStreamPlan:
    """`multi_stream_planner.plan_streams`, with the Rust planner asked the same question in shadow
    (see the module docstring). `context` is logged with the comparison (e.g. which caller)."""
    started = time.perf_counter()
    plan = msp.plan_streams(holders, candidates, rest_by_day, slot_counts, adds=adds, day_limits=day_limits,
                            rehold_after=rehold_after, position_room=position_room, time_limit=time_limit)
    python_ms = (time.perf_counter() - started) * 1000
    if enabled():
        _submit(lambda: plan_request(holders, candidates, rest_by_day, slot_counts, adds=adds, day_limits=day_limits,
                                     rehold_after=rehold_after, position_room=position_room, time_limit=time_limit),
                plan, python_ms, dict(context or {}))
    return plan
