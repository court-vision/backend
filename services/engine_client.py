"""
The pricing engine on the features service (the "Pricing engine service" plan, steps 2 to 4).

The engine (the features repo's `engine/`) prices every player from what the tables hold now: a
game counts as played the moment its box score is final (the data platform's live-stats run writes
it into the game log), and its day follows the clock (the fantasy day, turning at 3 AM ET). It
rebuilds when cron-runner tells it something changed (a verdict, a note, the schedule, a player's
team, a final box score) and as the day turns. Each morning the data platform stores is still built
beside and compared (`morning.matched`), as a check on the port, not a gate.

Prices read it (`served`, step 3): `live_price_service` prices from the engine's rows
(`GET /v1/rows`) in place of the stored snapshot whenever the engine answers on the stored
snapshot's day or a later one, so a rerun reaches every price; the scoring and the verdict caps stay
the backend's own, laid on top. The engine's state is looked at once every `STATE_SECONDS` per
process and its rows fetched once per state, by one read at a time (the others answer from what is
kept meanwhile); a failed rows read is not tried again for `ROWS_RETRY_SECONDS`. With the engine
unreachable, on a day before the stored snapshot's, or with `ENGINE_PRICES` off, the stored
snapshot is read as before.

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
# How long prices stay on the stored snapshot after a rows read failed, before it is tried again
ROWS_RETRY_SECONDS = 30.0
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
# The stored morning the kept rows were read beside: a new morning lands under the kept rows when it
# changes, even with the run id the same (a stored snapshot with no run id, both days)
_kept_beside: Optional[date] = None
_off_reason: Optional[str] = None
# After a rows read that failed, prices read the stored snapshot until then (monotonic seconds)
_retry_at = -math.inf
# One read asks the engine at a time; the others answer from what is kept meanwhile
_refresh_lock = threading.Lock()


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
    global _look, _kept, _kept_beside, _off_reason, _retry_at
    with _served_lock:
        _look, _kept, _kept_beside, _off_reason, _retry_at = (-math.inf, None), None, None, None, -math.inf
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


def engine_day(state: Optional[Mapping[str, Any]]) -> Optional[date]:
    """The day the engine's `state` prices from; None when it names none."""
    try:
        return date.fromisoformat(str((state or {}).get("as_of")))
    except ValueError:
        return None


def why_not(state: Optional[Mapping[str, Any]], stored: live.LiveSnapshot) -> Optional[str]:
    """Why prices may not read the engine's `state` beside the `stored` snapshot; None when they may:
    the engine answers on the stored snapshot's day or a later one (the day turns at 3 AM ET, hours
    before that morning is stored). Whether its build matched the stored rows is not asked."""
    if not state:
        return "engine unreachable"
    day = engine_day(state)
    if day is None:
        return "no day"
    if day < stored.as_of:
        return "an older day"
    return None


def _fall_back(why: str, state: Optional[Mapping[str, Any]]) -> None:
    """Prices read the stored snapshot for `why` (logged when the reason changes)."""
    global _off_reason
    with _served_lock:
        changed, _off_reason = _off_reason != why, why
    if changed:
        log.info("engine_prices", source="stored", reason=why, engine_version=(state or {}).get("version"))


def snapshot_of(answer: Mapping[str, Any], stored: live.LiveSnapshot) -> Optional[live.LiveSnapshot]:
    """A snapshot from the engine's rows (`GET /v1/rows`) on the engine's day, each player as the
    stored snapshot names him (a row for a player the stored snapshot lacks is left out). None when
    the answer's own state may not be read beside `stored`."""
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
    return live.LiveSnapshot(as_of=engine_day(state), version=version or stored.version, players=players,
                             run_id=stored.run_id, engine_version=int(state["version"]))


def _from_kept(stored: live.LiveSnapshot) -> Optional[live.LiveSnapshot]:
    """The rows kept, when the last look at the engine says they may be read beside `stored` and
    they are that look's state; None otherwise. Asks nothing."""
    with _served_lock:
        (_, state), kept, beside = _look, _kept, _kept_beside
    if why_not(state, stored) is not None or kept is None:
        return None
    if kept.engine_version != int(state["version"]) or kept.run_id != stored.run_id or beside != stored.as_of:
        return None
    return kept


def _stale(stored: live.LiveSnapshot) -> bool:
    """Whether the engine must be asked again: the look has run out, or it names a state whose
    rows are not kept yet (and no failed read is being waited out)."""
    with _served_lock:
        (at, state), retry_at = _look, _retry_at
    now = time.monotonic()
    if now - at >= STATE_SECONDS:
        return True
    return why_not(state, stored) is None and _from_kept(stored) is None and now >= retry_at


def _refresh(stored: live.LiveSnapshot) -> None:
    """Look at the engine's state and fetch its rows when they may be read and are not kept.
    Called by one read at a time (`_refresh_lock`)."""
    global _look, _kept, _kept_beside, _off_reason, _retry_at
    state = _look_at_state()
    why = why_not(state, stored)
    if why is not None:
        _fall_back(why, state)
        return
    if _from_kept(stored) is not None:
        return
    with _served_lock:
        if time.monotonic() < _retry_at:
            return
    try:
        answer = request_rows()
        snapshot = snapshot_of(answer, stored)
    except Exception as exc:
        answer, snapshot = None, None
        why = f"rows read failed: {type(exc).__name__}"
    else:
        why = "the rows answered from another state" if snapshot is None else None
    if snapshot is None:
        with _served_lock:
            _retry_at = time.monotonic() + ROWS_RETRY_SECONDS
        _fall_back(why, (answer or {}).get("state") or state)
        return
    with _served_lock:
        # the rows may stand on a newer state than the look (a rerun between the two calls)
        _look = (_look[0], answer["state"])
        _kept, _kept_beside, _off_reason, _retry_at = snapshot, stored.as_of, None, -math.inf
    log.info("engine_prices", source="engine", engine_version=snapshot.engine_version,
             basis=answer["state"].get("basis"), players=len(snapshot.players), as_of=snapshot.as_of.isoformat(),
             stored_as_of=stored.as_of.isoformat())


def served(stored: live.LiveSnapshot) -> live.LiveSnapshot:
    """The snapshot prices read beside the `stored` one: the engine's rows when `why_not` says they
    may be read, else `stored`. One read at a time asks the engine (its state at most every
    `STATE_SECONDS`, its rows once per state, a failed rows read not again for `ROWS_RETRY_SECONDS`);
    the others answer at once from what is kept. Never raises."""
    try:
        if not settings.engine_prices or not optimizer_client.enabled():
            return stored
        if _stale(stored) and _refresh_lock.acquire(blocking=False):
            try:
                _refresh(stored)
            finally:
                _refresh_lock.release()
        return _from_kept(stored) or stored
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
    """Why the engine's answer can't be compared with `snapshot`'s nights, or None. Rows served from
    the engine are compared with the state that built them, named by its version alone: the morning
    it was built beside says nothing about them."""
    if snapshot.engine_version is not None:
        return None if state.get("version") == snapshot.engine_version else "another engine state"
    if state.get("as_of") != snapshot.as_of.isoformat() or (
            snapshot.run_id is not None and state.get("stored_run") is not None
            and state.get("stored_run") != snapshot.run_id):
        return "another morning"
    if state.get("basis") == "rerun":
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
