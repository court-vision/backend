"""
The streamer list and the day's swap from the features service ("Facts in Python, processing in
Rust", step 4b): the Week desk's market (the week's list and a day's list), Dime's streamer tool
and the daily actions' pickup and drop, priced and ordered by the pricing engine
(`POST /v1/streamers/rank`, the features repo's `fantasy/src/stream.rs`).

The service prices each free agent on his game days in the matchup (our calendar's) at the
engine's expected points: his line under the league's weights times the chance he plays. One it
doesn't price on every game day counts his stored average for each. The list is ordered by what one
pickup is expected to score: every game he has left in the week's list; that day, and the next too
on a back-to-back, in a day's list. `streamer_score` carries that figure. The swap is
`daily_actions_service.suggest_transaction` on the same prices, a drop weighed at his
rest-of-season price per game when the engine prices him (`weigh_drop`).

The backend keeps what is a fact or a rule: the free agents and their status from ESPN, the
calendar's game days, our stored averages, who may be dropped (`drop_candidates`), the open seat,
the position limits and the evidence behind a drop.

- `rank` prices and orders a list in place. None when the service can't (not set up, a failure:
  logged and a `failed` row on the Latency page): the caller orders it as before, by the old score on
  the stored averages with the live prices read in Python. A category league is priced at the
  category value of the engine's line (step 7b), the scale of its stored category values, and a
  league that scores double-doubles at the line's chance of one.
- `swap` answers the day's swap, or `suggest_transaction`'s when the service can't. Each Rust swap
  is logged `stream_swap_compared` beside Python's, so the first days show where the prices changed
  the pick.
- `season_prices` prices a board's players over the rest of the season (`POST /v1/players/season`):
  the Week grid's figure beside each roster player (`LineupPlayer.live_season`), the one a drop is
  weighed at. None when the service can't: the board reads them from `live_price_service` as before.
- A timeout pauses the asks for a minute, as `services.day_plan` does.
- The Python order, swap and season prices stay as the fallback until the plan's step 7.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Collection, Mapping, Optional, Sequence

import httpx

from core.errors import BadRequestError
from core.logging import get_logger
from db.base import run_db
from schemas.lineup_editor import LineupPlayer, LineupState
from schemas.streamer import StreamerData, StreamerMode, StreamerPlayerResp
from services import fantasy_client, optimizer_client
from services.schedule_service import get_nba_today
from services.daily_actions_service import (
    MIN_SAMPLE_GAMES,
    PROJECTION,
    SEASON,
    AVERAGE,
    DropEvidence,
    DropValue,
    TransactionSuggestion,
    drop_candidates,
    has_open_seat,
    suggest_transaction,
)

log = get_logger("stream_rank")

KIND = "streamers_rank"
SEASON_KIND = "players_season"
BASES = (SEASON, PROJECTION, AVERAGE)


@dataclass(frozen=True)
class Ranked:
    """A list as the service ordered it."""

    streamers: list[StreamerPlayerResp]
    as_of: Optional[date]      # the engine's day, when it priced anyone


def _scoring(league_info: Any, team_id: Optional[int]) -> dict[str, Any]:
    """The scoring the list's stored averages are under, as the service takes it (points weights,
    or a category league's categories). Sync."""
    return fantasy_client.board_scoring(league_info, team_id)


def _fits(scoring: Mapping[str, Any], value_kind: str) -> bool:
    """Whether the scoring read for the service is the one the stored values were read under (a
    category league's category value, else points). A team whose scoring changed between the two
    reads keeps Python's answer, so one request never mixes the two scales."""
    return ("categories" in scoring) == (value_kind == "cat_value")


def _players(streamers: Sequence[StreamerPlayerResp]) -> list[dict[str, Any]]:
    return [{"espn_id": s.player_id, "nba_id": s.nba_player_id, "game_days": list(s.game_days),
             "value": s.avg_points_last_n, "free_agent": s.acquisition_status == "free_agent",
             "default_position": s.default_position_id} for s in streamers]


def _number(value: Any, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise TypeError(f"{what} is not a number")
    return float(value)


def _maybe(value: Any, what: str) -> Optional[float]:
    return None if value is None else _number(value, what)


def _list(value: Any, what: str) -> list[Any]:
    if not isinstance(value, list):
        raise TypeError(f"{what} is not a list")
    return value


@dataclass(frozen=True)
class _Row:
    streamer: StreamerPlayerResp
    projected: bool
    live_values: Optional[list[float]]
    live_week: Optional[float]
    live_day: Optional[float]
    score: float


def read_list(answer: Mapping[str, Any], streamers: Sequence[StreamerPlayerResp]) -> list[_Row]:
    """The service's list in its order. Raises (ValueError, KeyError, TypeError) unless it is every
    free agent sent, once each, with figures that read back."""
    by_id = {s.player_id: s for s in streamers}
    rows = _list(answer["players"], "the list")
    if len(rows) != len(by_id) or len(by_id) != len(streamers):
        raise ValueError("a list that isn't the free agents sent")
    out: list[_Row] = []
    seen: set[int] = set()
    for r in rows:
        s = by_id[int(r["espn_id"])]
        if s.player_id in seen:
            raise ValueError(f"free agent {s.player_id} listed twice")
        seen.add(s.player_id)
        projected = r["projected"]
        if not isinstance(projected, bool):
            raise TypeError("projected is not true or false")
        values = r["live_values"]
        if values is not None:
            values = [_number(v, "a night's price") for v in _list(values, "the nights' prices")]
            if len(values) != len(s.game_days):
                raise ValueError(f"free agent {s.player_id} priced on other nights than his games")
        if projected != (values is not None):
            raise ValueError(f"free agent {s.player_id} is projected without his nights, or the reverse")
        out.append(_Row(s, projected, values, _maybe(r["live_week"], "a week's price"),
                        _maybe(r["live_day"], "a day's price"), _number(r["score"], "a score")))
    if answer.get("engine") is None and any(r.projected for r in out):
        raise ValueError("prices without the engine state they came from")
    return out


def _as_of(answer: Mapping[str, Any], rows: Sequence[_Row]) -> Optional[date]:
    engine = answer.get("engine")
    as_of = engine.get("as_of") if isinstance(engine, dict) else None
    if not isinstance(as_of, str) or not any(r.projected for r in rows):
        return None
    return date.fromisoformat(as_of)


def _apply(rows: Sequence[_Row]) -> Sequence[_Row]:
    """Each free agent carries the prices the service answered on (in place)."""
    for r in rows:
        s = r.streamer
        s.live_values, s.live_week, s.live_day = r.live_values, r.live_week, r.live_day
        s.streamer_score = r.score
    return rows


# A service that times out is not asked again for a while (the daily actions answer their teams one
# after another); a refused list or any other failure doesn't pause the asks.
PAUSE_AFTER_TIMEOUT_S = 60.0
_paused_until = 0.0


def _pause_on_timeout(exc: Exception) -> None:
    global _paused_until
    if isinstance(exc, httpx.TimeoutException):
        _paused_until = time.monotonic() + PAUSE_AFTER_TIMEOUT_S
        log.warning("stream_rank_paused", seconds=PAUSE_AFTER_TIMEOUT_S, error=type(exc).__name__)


def _askable(kind: str = KIND) -> bool:
    return kind in fantasy_client.RUST_ANSWERS and optimizer_client.enabled() and time.monotonic() >= _paused_until


async def _ask(body: Mapping[str, Any], ctx: Mapping[str, Any], check, kind: str = KIND) -> Optional[dict[str, Any]]:
    try:
        return await asyncio.to_thread(fantasy_client.answer, kind, body, ctx, check=check,
                                       on_failure=_pause_on_timeout)
    except BadRequestError as exc:   # a refusal with a code: Python answers it as before
        optimizer_client.answer_failed(kind, exc, ctx)
        return None


async def _league_scoring(league_info: Any, team_id: Optional[int], ctx: Mapping[str, Any],
                          kind: str = KIND) -> Optional[dict[str, Any]]:
    """The league's scoring as the service takes it; None when it can't be read (a failed call)."""
    try:
        return await run_db("stream_rank.scoring", _scoring, league_info, team_id)
    except Exception as exc:
        optimizer_client.answer_failed(kind, exc, ctx)
        return None


async def rank(streamers: list[StreamerPlayerResp], league_info: Any, *, team_id: Optional[int], mode: StreamerMode,
               start: date, today: date, on_day: date, target_day: Optional[int], value_kind: str,
               context: Optional[Mapping[str, Any]] = None) -> Optional[Ranked]:
    """The list priced and ordered by the service (see the module docstring); None: order it in Python.
    `on_day` is the day the list is for (a day's list: `start` + `target_day`); `value_kind` what the
    list's stored values measure."""
    if not streamers or not _askable():
        return None
    ctx = {"players": len(streamers), "mode": mode.value, "team_id": team_id, **(context or {})}
    scoring = await _league_scoring(league_info, team_id, ctx)
    if scoring is None or not _fits(scoring, value_kind):
        return None
    body = {"mode": mode.value, "start": start.isoformat(), "today": today.isoformat(), "on_day": on_day.isoformat(),
            "target_day": target_day if mode == StreamerMode.DAILY else None, **scoring,
            "players": _players(streamers), "swap": None}
    answer = await _ask(body, ctx, lambda a: read_list(a, streamers))
    if answer is None:
        return None
    rows = _apply(read_list(answer, streamers))
    return Ranked([r.streamer for r in rows], _as_of(answer, rows))


# ------------------------------- the swap ------------------------------- #


def swap_ask(state: LineupState, *, ir_eligible: Mapping[int, bool], evidence: Optional[DropEvidence],
             protected: Collection[int], ratio: float) -> dict[str, Any]:
    """The board's side of the swap as the service takes it: the rules stay ours."""
    open_seat = has_open_seat(state)
    drops = [] if open_seat else drop_candidates(state, ir_eligible, protected)
    return {
        "open_seat": open_seat,
        "drops": [{"espn_id": p.player_id, "nba_id": p.nba_player_id, "name": p.name, "value": p.avg_points,
                   "source": p.value_source,
                   "games": evidence.games.get(p.player_id) if evidence is not None else None,
                   "projected": evidence.projected.get(p.player_id) if evidence is not None else None,
                   "default_position": p.default_position_id} for p in drops],
        "roster": [p.player_id for p in state.players],
        "limits": {str(int(k)): int(v) for k, v in state.position_limits.items() if int(v) > 0},
        "held": {str(k): n for k, n in Counter(p.default_position_id for p in state.players
                                                if p.default_position_id is not None).items()},
        "ratio": ratio,
        "evidence": evidence is not None,
        "min_games": MIN_SAMPLE_GAMES,
    }


def read_swap(answer: Mapping[str, Any], pool: Sequence[StreamerPlayerResp], state: LineupState,
              ask: Mapping[str, Any], season: Mapping[int, float] = {}) -> Optional[TransactionSuggestion]:
    """The service's swap in the backend's types. Raises unless it was priced on the engine's state
    (without it Python's swap, on its own prices, is the better one), the pickup is a free agent in
    the pool off the roster, and the drop one of the candidates sent (none with a seat open), weighed
    on a basis the backend knows, and at his rest-of-season price whenever the backend holds one
    (`season`, `DropEvidence.season`): a drop weighed lower would let a pickup Python refuses through."""
    read_list(answer, pool)
    if answer.get("engine") is None:
        raise ValueError("a swap without the engine's prices")
    found = answer["swap"]
    if found is None:
        return None
    pickup = {s.player_id: s for s in pool}[int(found["pickup"])]
    roster = {p.player_id: p for p in state.players}
    if pickup.acquisition_status != "free_agent" or pickup.player_id in roster:
        raise ValueError(f"a pickup ({pickup.player_id}) who can't be added")
    drop_id = found["drop"]
    if drop_id is None:
        if not ask["open_seat"]:
            raise ValueError("a pickup with no drop on a full roster")
        return TransactionSuggestion(pickup, None)
    if ask["open_seat"] or int(drop_id) not in {d["espn_id"] for d in ask["drops"]}:
        raise ValueError(f"a drop ({drop_id}) that isn't a candidate")
    basis = found["drop_basis"]
    if basis not in BASES:
        raise ValueError(f"a drop weighed on {basis!r}")
    if int(drop_id) in season and basis != SEASON:
        raise ValueError(f"a drop ({drop_id}) weighed on {basis!r} though his rest-of-season price is known")
    value = DropValue(_number(found["drop_value"], "the drop's value"), basis == PROJECTION, basis == SEASON)
    return TransactionSuggestion(pickup, roster[int(drop_id)], value)


def _ids(s: Optional[TransactionSuggestion]) -> tuple[Optional[int], Optional[int]]:
    if s is None:
        return None, None
    return s.pickup.player_id, s.drop.player_id if s.drop is not None else None


async def swap(state: LineupState, pool: StreamerData, league_info: Any, *, team_id: Optional[int],
               ir_eligible: Mapping[int, bool], evidence: Optional[DropEvidence], protected: Collection[int],
               ratio: float, context: Optional[Mapping[str, Any]] = None) -> Optional[TransactionSuggestion]:
    """The day's swap from the service on `pool` (a day's list); `suggest_transaction`'s when it can't."""
    python = suggest_transaction(state, pool.streamers, ir_eligible=ir_eligible, ratio=ratio, evidence=evidence,
                                 protected=protected, day=pool.target_day)
    if not pool.streamers or pool.target_day is None or not _askable():
        return python
    ctx = {"players": len(pool.streamers), "mode": "daily", "team_id": team_id, **(context or {})}
    scoring = await _league_scoring(league_info, team_id, ctx)
    if scoring is None or not _fits(scoring, pool.value_kind):
        return python
    ask = swap_ask(state, ir_eligible=ir_eligible, evidence=evidence, protected=protected, ratio=ratio)
    on_day = pool.start_date + timedelta(days=pool.target_day)
    body = {"mode": "daily", "start": pool.start_date.isoformat(), "today": get_nba_today().isoformat(),
            "on_day": on_day.isoformat(), "target_day": pool.target_day, **scoring,
            "players": _players(pool.streamers), "swap": ask}
    season = evidence.season if evidence is not None else {}
    answer = await _ask(body, ctx, lambda a: read_swap(a, pool.streamers, state, ask, season))
    if answer is None:
        return python
    rust = read_swap(answer, pool.streamers, state, ask, season)
    # The pool carries the prices the swap was picked on (the rows' figures and the pickup's copy say
    # them), even when they moved since the list was ranked or the list was ranked in Python
    _apply(read_list(answer, pool.streamers))
    try:
        (pickup, drop), (py_pickup, py_drop) = _ids(rust), _ids(python)
        log.info("stream_swap_compared", pickup=pickup, drop=drop, python_pickup=py_pickup, python_drop=py_drop,
                 same=(pickup, drop) == (py_pickup, py_drop), **ctx)
    except Exception as exc:   # the comparison only reports
        log.warning("stream_swap_compare_failed", error=f"{type(exc).__name__}: {exc}", **ctx)
    return rust


# --------------------------- a board's season prices --------------------------- #


def read_season(answer: Mapping[str, Any], asked: Sequence[int]) -> dict[int, float]:
    """The priced players' rest-of-season prices by NBA id. Raises unless it is every player asked,
    in order, each price a number or none."""
    rows = _list(answer["players"], "the players")
    if [int(r["nba_id"]) for r in rows] != list(asked):
        raise ValueError("prices for other players than the board's")
    return {int(r["nba_id"]): v for r in rows if (v := _maybe(r["per_game"], "a season price")) is not None}


async def season_prices(league_info: Any, nba_ids: Mapping[int, int], *, today: Optional[date] = None,
                        context: Optional[Mapping[str, Any]] = None) -> Optional[dict[int, float]]:
    """Each board player's rest-of-season price per game by ESPN id (`nba_ids`: ESPN id -> NBA id),
    under the scoring the board's values are under (category value in a category league); only the
    ones the engine prices. None: read them in Python (no service, a failure)."""
    asked = sorted(set(nba_ids.values()))
    if not asked or not _askable(SEASON_KIND):
        return None
    ctx = {"players": len(asked), **(context or {})}
    scoring = await _league_scoring(league_info, None, ctx, SEASON_KIND)
    if scoring is None:
        return None
    body = {"today": (today or get_nba_today()).isoformat(), **scoring, "players": asked}
    answer = await _ask(body, ctx, lambda a: read_season(a, asked), SEASON_KIND)
    if answer is None:
        return None
    priced = read_season(answer, asked)
    return {espn: priced[nba] for espn, nba in nba_ids.items() if nba in priced}
