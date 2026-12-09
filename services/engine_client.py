"""
The pricing engine on the features service (the "Pricing engine service" plan, steps 2 to 4).

The engine (the features repo's `engine/`) builds each morning beside the data platform, checks
every row against the one stored, and reruns the morning during the day when cron-runner tells it a
verdict, a note, the schedule or a player's team changed. Every state it answers from says whether
it is the morning or a rerun, and whether the morning it stands on matched the stored snapshot in
full (`morning.matched`).

Prices read it (`served`, step 3): on such a matched morning `live_price_service` prices from the
engine's rows (`GET /v1/rows`) in place of the stored snapshot, so a rerun reaches every price; the
scoring and the verdict caps stay the backend's own, laid on top. The engine's state is looked at
once every `STATE_SECONDS` per process and its rows fetched once per state. With the engine
unreachable, on another morning, on a morning that did not match, or with `ENGINE_PRICES` off, the
stored snapshot is read as before. So every morning is its own gate: nothing waits on a run of clean
days, and a morning that fails one falls back by itself.

Its own pricing of a night is still compared, from the rows it serves (`shadow_lines`):

- `shadow_lines` is called by `live_price_service.prices` once it has priced. At most one read
  every `SAMPLE_SECONDS` per process is compared, on a background thread, so the caller never
  waits. The first compared read of each morning (and of each engine state served) is a sweep:
  every player of the snapshot, not only the ones the read asked for.
- The comparison is per player and per game day through the reach: the nights' dates, his team,
  the chance he plays and his minutes and line that night, before the caps and the scoring. A
  number is the same within `CLOSE`.
- A read answered from another state than the snapshot priced is `skipped`, named: another
  morning, another engine state than the rows served, or a rerun beside the stored snapshot (which
  differs from it by design).
- Each comparison logs `engine_parity` and is a row in ops.optimizer_shadows (endpoint
  `engine_lines`) for the dashboard's Latency tab. A call that fails logs `engine_shadow_failed`.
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
from core.settings import settings
from services import live_projection as live
from services import optimizer_client
from services import optimizer_shadows as shadows
from services.scoring.models import StatLine
from utils.espn_helpers import normalize_nba_abbrev

log = get_logger("engine")

LINES_PATH = "/v1/lines"
STATE_PATH = "/v1/state"
ROWS_PATH = "/v1/rows"
# How long one look at the engine's state answers for: a rerun reaches prices within it
STATE_SECONDS = 10.0
STATE_TIMEOUT = httpx.Timeout(2.0, connect=0.5)
ROWS_TIMEOUT = httpx.Timeout(10.0, connect=0.5)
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
# The mornings (and engine states) already swept: (as_of, run_id, engine version or None)
_swept: set[tuple[str, Optional[str], Optional[int]]] = set()

# What prices read: the last look at the engine's state, the snapshot built from its rows, and
# why the stored one was read instead (logged when it changes)
_served_lock = threading.Lock()
_look: tuple[float, Optional[dict[str, Any]]] = (-math.inf, None)
_kept: Optional[live.LiveSnapshot] = None
_off_reason: Optional[str] = None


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


# ------------------------------- what prices read ------------------------------- #


def request_state() -> dict[str, Any]:
    """GET the engine's state (raises on any failure)."""
    return optimizer_client.get(STATE_PATH, STATE_TIMEOUT)


def request_rows() -> dict[str, Any]:
    """GET every player's row from the engine's state, with that state (raises on any failure)."""
    return optimizer_client.get(ROWS_PATH, ROWS_TIMEOUT)


def forget() -> None:
    """Drop the look at the engine and the rows kept (tests, and `live_price_service.clear_cache`)."""
    global _look, _kept, _off_reason
    with _served_lock:
        _look, _kept, _off_reason = (-math.inf, None), None, None
    _swept.clear()


def _look_at_state() -> Optional[dict[str, Any]]:
    """The engine's state, looked at once every `STATE_SECONDS`; None when it can't be read."""
    global _look
    with _served_lock:
        at, found = _look
    if time.monotonic() - at < STATE_SECONDS:
        return found
    try:
        found = request_state().get("state")
    except Exception as exc:
        log.warning("engine_state_unavailable", error=type(exc).__name__, detail=str(exc)[:200])
        found = None
    with _served_lock:
        _look = (time.monotonic(), found)
    return found


def why_not(state: Optional[Mapping[str, Any]], stored: live.LiveSnapshot) -> Optional[str]:
    """Why prices may not read the engine's `state` beside the `stored` snapshot; None when they may:
    the same morning, built beside the same stored run, and every row of it matched."""
    if not state:
        return "engine unreachable"
    if state.get("as_of") != stored.as_of.isoformat():
        return "another morning"
    morning = state.get("morning") or {}
    if stored.run_id is not None and morning.get("stored_run") != stored.run_id:
        return "another stored run"
    if not morning.get("matched"):
        return "the morning did not match"
    return None


def _fall_back(why: str, state: Optional[Mapping[str, Any]]) -> None:
    """Prices read the stored snapshot for `why` (logged when the reason changes)."""
    global _off_reason
    with _served_lock:
        changed, _off_reason = _off_reason != why, why
    if changed:
        log.info("engine_prices", source="stored", reason=why, engine_version=(state or {}).get("version"))


def snapshot_of(answer: Mapping[str, Any], stored: live.LiveSnapshot) -> Optional[live.LiveSnapshot]:
    """A snapshot from the engine's rows (`GET /v1/rows`), each player as the stored snapshot names
    him (a row for a player the stored snapshot lacks is left out). None when the answer's own state
    may not be read beside `stored`."""
    state = answer.get("state") or {}
    if why_not(state, stored) is not None:
        return None
    players: dict[int, live.LivePlayer] = {}
    version: Optional[str] = None
    for row in answer.get("rows") or []:
        pid = row.get("player")
        known = stored.players.get(pid)
        raw = row.get("raw") if isinstance(row.get("raw"), Mapping) else {}
        if known is None:
            continue
        version = version or (str(raw["version"]) if raw.get("version") else None)
        try:
            games = float(raw.get("games"))
        except (TypeError, ValueError):
            games = float(row.get("projected_gp") or 0)
        players[pid] = live.LivePlayer(
            player_id=pid, name=known.name, espn_id=known.espn_id, name_normalized=known.name_normalized,
            team=str(raw["team"]) if raw.get("team") else None,
            line=StatLine(**{k: float(row.get(k) or 0) for k in StatLine.ROW_KEYS}, gp=1.0), games=games,
            timeline=live.parse_timeline(raw.get("timeline")),
            parts=raw["parts"] if isinstance(raw.get("parts"), Mapping) else {},
            rates=live._rates(raw.get("rates")),
        )
    if not players:
        return None
    return live.LiveSnapshot(as_of=stored.as_of, version=version or stored.version, players=players,
                             run_id=stored.run_id, engine_version=int(state["version"]))


def served(stored: live.LiveSnapshot) -> live.LiveSnapshot:
    """The snapshot prices read beside the `stored` one: the engine's rows when `why_not` says they
    may be read, else `stored`. Never raises."""
    global _kept, _off_reason
    try:
        if not settings.engine_prices or not optimizer_client.enabled():
            return stored
        state = _look_at_state()
        why = why_not(state, stored)
        if why is not None:
            _fall_back(why, state)
            return stored
        version = int(state["version"])
        with _served_lock:
            kept = _kept
        if kept is not None and kept.engine_version == version and kept.as_of == stored.as_of \
                and kept.run_id == stored.run_id:
            return kept
        answer = request_rows()
        snapshot = snapshot_of(answer, stored)
        if snapshot is None:
            _fall_back("the rows answered from another state", answer.get("state"))
            return stored
        with _served_lock:
            _kept, _off_reason = snapshot, None
        log.info("engine_prices", source="engine", engine_version=snapshot.engine_version,
                 basis=(answer.get("state") or {}).get("basis"), players=len(snapshot.players),
                 as_of=stored.as_of.isoformat())
        return snapshot
    except Exception as exc:
        _fall_back(f"read failed: {type(exc).__name__}", None)
        return stored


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
    return optimizer_client.post(LINES_PATH, payload, TIMEOUT)


def _sweep_key(snapshot: live.LiveSnapshot) -> tuple[str, Optional[str], Optional[int]]:
    return snapshot.as_of.isoformat(), snapshot.run_id, snapshot.engine_version


def _skip_reason(snapshot: live.LiveSnapshot, state: Mapping[str, Any]) -> Optional[str]:
    """Why the engine's answer can't be compared with `snapshot`'s nights, or None."""
    if state.get("as_of") != snapshot.as_of.isoformat() or (
            snapshot.run_id is not None and state.get("stored_run") is not None
            and state.get("stored_run") != snapshot.run_id):
        return "another morning"
    if snapshot.engine_version is not None:
        if state.get("version") != snapshot.engine_version:
            return "another engine state"
    elif state.get("basis") == "rerun":
        return "a rerun beside the stored snapshot"
    return None


def _compare(snapshot: live.LiveSnapshot, game_days: Mapping[str, Sequence[date]], today: date, reach: date,
             players: Sequence[int], python_ms: float, context: dict[str, Any], sweep: bool = False) -> None:
    payload = {"players": list(players), "start": today.isoformat(), "end": reach.isoformat()}
    started = time.perf_counter()
    answer = request_lines(payload)
    rust_ms = (time.perf_counter() - started) * 1000
    state = answer.get("state") or {}
    detail: dict[str, Any] = dict(players=len(players), as_of=snapshot.as_of.isoformat(), run_id=snapshot.run_id,
                                  engine_as_of=state.get("as_of"), engine_run=state.get("stored_run"),
                                  engine_version=state.get("version"), engine_basis=state.get("basis"),
                                  served=snapshot.engine_version, sweep=sweep)
    skip = _skip_reason(snapshot, state)
    if skip is not None:
        log.info("engine_parity", endpoint=ENDPOINT, verdict="skipped", reason=skip, **detail, **context)
        shadows.record(ENDPOINT, "skipped", python_ms=python_ms, rust_ms=rust_ms, context=context,
                       detail={**detail, "reason": skip})
        return
    if sweep:
        _swept.add(_sweep_key(snapshot))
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
         players: Sequence[int], python_ms: float, context: dict[str, Any], sweep: bool = False) -> None:
    try:
        _compare(snapshot, game_days, today, reach, players, python_ms, context, sweep)
    except Exception as exc:   # a shadow call never touches the answer
        log.warning("engine_shadow_failed", endpoint=ENDPOINT, error=type(exc).__name__,
                    detail=str(exc)[:200], **context)
        shadows.record(ENDPOINT, "failed", python_ms=python_ms, error=type(exc).__name__, context=context,
                       detail={"message": str(exc)[:200]})
    finally:
        _done()


def shadow_lines(snapshot: live.LiveSnapshot, game_days: Mapping[str, Sequence[date]], today: date, reach: date,
                 players: Iterable[int], python_ms: float) -> None:
    """Ask the engine for the nights of `players` (NBA ids the backend just priced off `snapshot`,
    taking `python_ms`) from `today` through `reach`, and compare: every player of the snapshot on
    the first compared read of its morning (a sweep). Returns at once; never raises."""
    global _executor
    try:
        if not optimizer_client.enabled():
            return
        ids = sorted({int(p) for p in players if p in snapshot.players})
        if not ids or not _due():
            return
        # the first compared read of a morning (or of an engine state served) takes every player
        sweep = _sweep_key(snapshot) not in _swept
        if sweep:
            ids = sorted(int(p) for p in snapshot.players if snapshot.players[p].team)
        context = {"today": today.isoformat()}
        try:
            with _lock:
                if _executor is None:
                    _executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="engine-shadow")
                executor = _executor
            executor.submit(_run, snapshot, game_days, today, reach, ids, python_ms, context, sweep)
        except Exception:
            _done()
            raise
    except Exception as exc:
        log.warning("engine_shadow_failed", endpoint=ENDPOINT, error=type(exc).__name__, detail=str(exc)[:200])
