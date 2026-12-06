"""
The pricing engine on the features service (the "Pricing engine service" plan, step 2), asked in
shadow.

The engine (the features repo's `engine/`) builds each morning's projection beside the data
platform, checks every row against the one stored, and prices a player's nights from its own rows
the way `services.live_projection` prices the stored snapshot: the run a night falls in gives the
chance he plays, his per-minute rates over the run's minutes (the ball stats scaled by its usage)
give his line. Until it has shown that in production the backend prices every read itself, and a
sample of the reads is asked of the engine on the side:

- `shadow_lines` is called by `live_price_service.prices` once it has priced. At most one read
  every `SAMPLE_SECONDS` per process is compared (prices are read on every board, and a morning
  answers the same all day); the request is sent and compared on a background thread, so the
  caller never waits.
- The comparison is per player and per game day through the reach: the nights' dates, his team,
  the chance he plays and his minutes and line that night. That is the estimate alone: the
  verdict caps and the league's scoring stay the backend's own and are laid on top of it, so they
  are not compared. A number is the same within `CLOSE`.
- A read answered from another morning than the snapshot priced (the engine not caught up with a
  rebuild yet, or this process's snapshot older than the engine's) is `skipped`, both named.
- Each comparison logs `engine_parity` and is a row in ops.optimizer_shadows (endpoint
  `engine_lines`) for the dashboard's Latency tab, beside the optimizer's shadows. A call that
  fails (the service down, slow, or answering 503 because it has no database or no state yet) logs
  `engine_shadow_failed` and changes nothing.
- Nothing is sent unless the service's address and the shared token are set
  (`optimizer_client.enabled`).
"""

from __future__ import annotations

import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from typing import Any, Iterable, Mapping, Optional, Sequence

import httpx

from core.logging import get_logger
from services import live_projection as live
from services import optimizer_client
from services import optimizer_shadows as shadows
from utils.espn_helpers import normalize_nba_abbrev

log = get_logger("engine")

LINES_PATH = "/v1/lines"
ENDPOINT = "engine_lines"
TIMEOUT = httpx.Timeout(10.0, connect=0.5)
SAMPLE_SECONDS = 60.0
# Both sides multiply the same stored numbers in the same order; this only forgives the wire.
CLOSE = 1e-9
EXAMPLES = 5
STATS = ("pts", "reb", "ast", "stl", "blk", "tov", "fgm", "fga", "fg3m", "fg3a", "ftm", "fta")

_lock = threading.Lock()
_executor: Optional[ThreadPoolExecutor] = None
_busy = False
_last = -math.inf


def _due() -> bool:
    """Whether this read is the one sampled: none in flight and none for `SAMPLE_SECONDS`.
    Holds the place when it is."""
    global _busy, _last
    now = time.monotonic()
    with _lock:
        if _busy or now - _last < SAMPLE_SECONDS:
            return False
        _busy, _last = True, now
        return True


def _done() -> None:
    global _busy
    with _lock:
        _busy = False


# ------------------------------- the backend's side ------------------------------- #


def python_nights(player: live.LivePlayer, game_days: Sequence[date], reach: date) -> list[dict[str, Any]]:
    """His nights through `reach` as the stored snapshot prices them, before any cap."""
    out = []
    for day in game_days:
        if day > reach:
            break
        run = live.run_on(player.timeline, day)
        line = live.run_line(player, run)
        out.append({"date": day.isoformat(), "chance": run.chance if run is not None else 0.0,
                    "minutes": float(line.min), "line": {k: float(getattr(line, k)) for k in STATS}})
    return out


def _off(a: Any, b: Any) -> float:
    """How far apart two numbers are; inf when either is missing or not a finite number (a NaN
    compares as nothing, so it must never read as the same)."""
    try:
        off = abs(float(a) - float(b))
    except (TypeError, ValueError):
        return math.inf
    return off if math.isfinite(off) else math.inf


def compare_player(python: Sequence[Mapping[str, Any]], team: Optional[str],
                   engine: Mapping[str, Any]) -> tuple[list[str], float]:
    """What differs between his nights here and the engine's answer for him, and by how much at
    most (a number's largest difference; inf when a night or a field is missing)."""
    if engine.get("absent"):
        return ["absent"], math.inf
    fields: list[str] = []
    if (engine.get("team") or None) != (team or None):
        fields.append("team")
    theirs = engine.get("nights") or []
    if [n["date"] for n in python] != [n.get("date") for n in theirs]:
        return fields + ["nights"], math.inf
    worst = 0.0
    for ours, night in zip(python, theirs):
        for key in ("chance", "minutes"):
            off = _off(ours[key], night.get(key))
            worst = max(worst, off)
            if off > CLOSE and key not in fields:
                fields.append(key)
        line = night.get("line") or {}
        for stat in STATS:
            off = _off(ours["line"][stat], line.get(stat))
            worst = max(worst, off)
            if off > CLOSE and "line" not in fields:
                fields.append("line")
    return fields, worst


# ------------------------------- the call ------------------------------- #


def request_lines(payload: Mapping[str, Any]) -> dict[str, Any]:
    """POST a lines request to the engine and return its answer (raises on any failure)."""
    response = optimizer_client._http().post(
        LINES_PATH, json=payload, headers={"Authorization": f"Bearer {optimizer_client._token()}"},
        timeout=TIMEOUT)
    response.raise_for_status()
    return response.json()


def _compare(snapshot: live.LiveSnapshot, game_days: Mapping[str, Sequence[date]], today: date, reach: date,
             players: Sequence[int], python_ms: float, context: dict[str, Any]) -> None:
    payload = {"players": list(players), "start": today.isoformat(), "end": reach.isoformat()}
    started = time.perf_counter()
    answer = request_lines(payload)
    rust_ms = (time.perf_counter() - started) * 1000
    state = answer.get("state") or {}
    detail: dict[str, Any] = dict(players=len(players), as_of=snapshot.as_of.isoformat(), run_id=snapshot.run_id,
                                  engine_as_of=state.get("as_of"), engine_run=state.get("stored_run"),
                                  engine_version=state.get("version"))
    other_morning = state.get("as_of") != snapshot.as_of.isoformat() or (
        snapshot.run_id is not None and state.get("stored_run") is not None
        and state.get("stored_run") != snapshot.run_id)
    if other_morning:
        log.info("engine_parity", endpoint=ENDPOINT, verdict="skipped", reason="another morning", **detail, **context)
        shadows.record(ENDPOINT, "skipped", python_ms=python_ms, rust_ms=rust_ms, context=context,
                       detail={**detail, "reason": "another morning"})
        return
    by_id = {p.get("player_id"): p for p in answer.get("players") or []}
    fields: set[str] = set()
    examples: list[str] = []
    mismatched = nights = 0
    worst = 0.0
    for pid in players:
        player = snapshot.players[pid]
        ours = python_nights(player, game_days.get(normalize_nba_abbrev(player.team or ""), ()), reach)
        nights += len(ours)
        off, by = compare_player(ours, player.team, by_id.get(pid) or {"absent": "not in the answer"})
        worst = max(worst, by)
        if off:
            mismatched += 1
            fields.update(off)
            if len(examples) < EXAMPLES:
                examples.append(f"{pid}: {', '.join(off)}")
    verdict = "mismatch" if mismatched else "same"
    detail.update(nights=nights, mismatched=mismatched, examples=examples,
                  max_diff=worst if math.isfinite(worst) else None)
    log_fn = log.warning if mismatched else log.info
    log_fn("engine_parity", endpoint=ENDPOINT, verdict=verdict, fields=sorted(fields),
           python_ms=round(python_ms, 1), rust_ms=round(rust_ms, 1), **detail, **context)
    shadows.record(ENDPOINT, verdict, fields=sorted(fields), python_ms=python_ms, rust_ms=rust_ms,
                   context=context, detail=detail)


def _run(snapshot: live.LiveSnapshot, game_days: Mapping[str, Sequence[date]], today: date, reach: date,
         players: Sequence[int], python_ms: float, context: dict[str, Any]) -> None:
    try:
        _compare(snapshot, game_days, today, reach, players, python_ms, context)
    except Exception as exc:   # a shadow call never touches the answer
        log.warning("engine_shadow_failed", endpoint=ENDPOINT, error=type(exc).__name__,
                    detail=str(exc)[:200], **context)
        shadows.record(ENDPOINT, "failed", python_ms=python_ms, error=type(exc).__name__, context=context,
                       detail={"message": str(exc)[:200]})
    finally:
        _done()


def shadow_lines(snapshot: live.LiveSnapshot, game_days: Mapping[str, Sequence[date]], today: date, reach: date,
                 players: Iterable[int], python_ms: float) -> None:
    """Ask the engine, in shadow, for the nights of `players` (NBA ids the backend just priced off
    `snapshot`, taking `python_ms`) from `today` through `reach`, and compare. Returns at once;
    never raises."""
    global _executor
    try:
        if not optimizer_client.enabled():
            return
        ids = sorted({int(p) for p in players if p in snapshot.players})
        if not ids or not _due():
            return
        context = {"today": today.isoformat()}
        try:
            with _lock:
                if _executor is None:
                    _executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="engine-shadow")
                executor = _executor
            executor.submit(_run, snapshot, game_days, today, reach, ids, python_ms, context)
        except Exception:
            _done()
            raise
    except Exception as exc:
        log.warning("engine_shadow_failed", endpoint=ENDPOINT, error=type(exc).__name__, detail=str(exc)[:200])
