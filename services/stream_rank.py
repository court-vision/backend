"""
The streamer list and the day's swap from the features service ("Facts in Python, processing in
Rust", step 4b): the Week desk's market (the week's list and a day's list), Dime's streamer tool
and the daily actions' pickup and drop, priced and ordered by the pricing engine
(`POST /v1/streamers/rank`, the features repo's `fantasy/src/stream.rs`).

The service prices each free agent on his game days in the matchup (our calendar's) at the
engine's expected points: his line under the league's weights times the chance he plays. One it
doesn't price on every game day counts nothing (no stored average stands in since step 7e; the
list still shows his recent average, a stat, `avg_points_last_n`). The list is ordered by what one
pickup is expected to score: every game he has left in the week's list; that day, and the next too
on a back-to-back, in a day's list. `streamer_score` carries that figure. The swap is the daily
actions' rule on the same prices, a drop weighed at his rest-of-season price per game when the
engine prices him (`weigh_drop`).

The backend keeps what is a fact or a rule: the free agents and their status from ESPN, the
calendar's game days, who may be dropped (`drop_candidates`), the open seat and the position limits.

- `rank` prices and orders a list in place. A category league is priced at the category value of
  the engine's line (step 7b), and a league that scores double-doubles at the line's chance of one.
- `swap` answers the day's swap on the same prices.
- `season_prices` prices a board's players over the rest of the season (`POST /v1/players/season`):
  the Week grid's figure beside each roster player (`LineupPlayer.live_season`), the one a drop is
  weighed at. `player_prices` asks the same route for players by NBA id, with each one's expected
  points on given days too (`PlayerPrices.nights`): what the stream lanes price a night at, and
  Dime's roster reads (step 7d; the Python price reader, `live_price_service`, is gone).
  `roster_prices` asks it for players by ESPN id: every per-game figure a desk or Dime shows for a
  rostered player or a free agent (`avg_points`), and each Week board's night (step 7e).
- A question the service can't answer (not set up, a failure, an answer that doesn't read back)
  raises `fantasy_client.unavailable()` (503; logged and a `failed` row on the Latency page). The
  Python order, swap and season prices that answered before are gone (step 7c). A timeout pauses
  the asks for a minute, as `services.day_plan` does.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Collection, Iterable, Mapping, Optional, Sequence

import httpx

from core.logging import get_logger
from db.base import run_db
from schemas.lineup_editor import LineupState
from schemas.streamer import StreamerData, StreamerMode, StreamerPlayerResp
from services import fantasy_client
from services.schedule_service import get_nba_today
from services.daily_actions_service import (
    MIN_SAMPLE_GAMES,
    SEASON,
    AVERAGE,
    DropEvidence,
    DropValue,
    TransactionSuggestion,
    drop_candidates,
    has_open_seat,
)

log = get_logger("stream_rank")

KIND = "streamers_rank"
SEASON_KIND = "players_season"
BASES = (SEASON, AVERAGE)
# How far ahead the service prices a day (its `stream::REACH_DAYS`): a later day is never priced, so
# it isn't asked for
REACH_DAYS = 21


@dataclass(frozen=True)
class Ranked:
    """A list as the service ordered it."""

    streamers: list[StreamerPlayerResp]
    as_of: Optional[date]      # the engine's day, when it priced anyone


def _scoring(league_info: Any, team_id: Optional[int]) -> dict[str, Any]:
    """The league's scoring as the service takes it (points weights, or a category league's
    categories), the one the boards' figures are priced under. Sync."""
    return fantasy_client.board_scoring(league_info, team_id)


def _fits(scoring: Mapping[str, Any], value_kind: str) -> bool:
    """Whether the scoring read for the service is the one the figures sent were priced under (a
    category league's category value, else points). A team whose scoring changed between the two
    reads is a failed call, so one request never mixes the two scales."""
    return ("categories" in scoring) == (value_kind == "cat_value")


def _players(streamers: Sequence[StreamerPlayerResp]) -> list[dict[str, Any]]:
    return [{"espn_id": s.player_id, "nba_id": s.nba_player_id, "game_days": list(s.game_days),
             "value": None, "free_agent": s.acquisition_status == "free_agent",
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


def _check_paused(kind: str, ctx: Mapping[str, Any]) -> None:
    """Turned away unasked while paused; recorded like any failure."""
    if time.monotonic() < _paused_until:
        raise fantasy_client.failed(kind, fantasy_client.Paused("a timeout within the last minute"), ctx)


async def _ask(body: Mapping[str, Any], ctx: Mapping[str, Any], check, kind: str = KIND) -> dict[str, Any]:
    return await asyncio.to_thread(fantasy_client.answer, kind, body, ctx, check=check, on_failure=_pause_on_timeout)


async def _league_scoring(league_info: Any, team_id: Optional[int], ctx: Mapping[str, Any], kind: str = KIND,
                          value_kind: Optional[str] = None) -> dict[str, Any]:
    """The league's scoring as the service takes it, checked against `value_kind` (what the figures
    sent measure) when given. Raises `unavailable()` when it can't be read (a failed call)."""
    try:
        scoring = await run_db("stream_rank.scoring", _scoring, league_info, team_id)
    except Exception as exc:
        raise fantasy_client.failed(kind, exc, ctx) from None
    if value_kind is not None and not _fits(scoring, value_kind):
        raise fantasy_client.failed(kind, ValueError("the league's scoring changed between two reads"), ctx)
    return scoring


async def rank(streamers: list[StreamerPlayerResp], league_info: Any, *, team_id: Optional[int], mode: StreamerMode,
               start: date, today: date, on_day: date, target_day: Optional[int], value_kind: str,
               context: Optional[Mapping[str, Any]] = None) -> Ranked:
    """The list priced and ordered by the service (see the module docstring).
    `on_day` is the day the list is for (a day's list: `start` + `target_day`); `value_kind` what the
    list's stored values measure."""
    if not streamers:
        return Ranked([], None)
    ctx = {"players": len(streamers), "mode": mode.value, "team_id": team_id, **(context or {})}
    _check_paused(KIND, ctx)
    scoring = await _league_scoring(league_info, team_id, ctx, value_kind=value_kind)
    body = {"mode": mode.value, "start": start.isoformat(), "today": today.isoformat(), "on_day": on_day.isoformat(),
            "target_day": target_day if mode == StreamerMode.DAILY else None, **scoring,
            "players": _players(streamers), "swap": None}
    answer = await _ask(body, ctx, lambda a: read_list(a, streamers))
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
        # no sample or projection behind a drop since step 7e: the service weighs one at his
        # rest-of-season price, and one it doesn't price is never the drop
        "drops": [{"espn_id": p.player_id, "nba_id": p.nba_player_id, "name": p.name, "value": p.avg_points,
                   "source": p.value_source, "default_position": p.default_position_id} for p in drops],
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
    """The service's swap in the backend's types. Raises unless it was priced on the engine's state,
    the pickup is a free agent in
    the pool off the roster, and the drop one of the candidates sent (none with a seat open), weighed
    on a basis the backend knows, and at his rest-of-season price whenever the backend holds one
    (`season`, `DropEvidence.season`): a drop weighed lower would let a pickup through that the
    known price refuses. With the evidence asked, only that price counts (step 7e)."""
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
    if ask["evidence"] and basis != SEASON:
        # with the evidence asked, a drop the engine has no rest-of-season price for is never the drop
        raise ValueError(f"a drop ({drop_id}) weighed on {basis!r} though only his rest-of-season price counts")
    value = DropValue(_number(found["drop_value"], "the drop's value"), basis == SEASON)
    return TransactionSuggestion(pickup, roster[int(drop_id)], value)


async def swap(state: LineupState, pool: StreamerData, league_info: Any, *, team_id: Optional[int],
               ir_eligible: Mapping[int, bool], evidence: Optional[DropEvidence], protected: Collection[int],
               ratio: float, context: Optional[Mapping[str, Any]] = None) -> Optional[TransactionSuggestion]:
    """The day's swap from the service on `pool` (a day's list), or None (no pickup worth it)."""
    if not pool.streamers or pool.target_day is None:
        return None
    ctx = {"players": len(pool.streamers), "mode": "daily", "team_id": team_id, **(context or {})}
    _check_paused(KIND, ctx)
    scoring = await _league_scoring(league_info, team_id, ctx, value_kind=pool.value_kind)
    ask = swap_ask(state, ir_eligible=ir_eligible, evidence=evidence, protected=protected, ratio=ratio)
    on_day = pool.start_date + timedelta(days=pool.target_day)
    body = {"mode": "daily", "start": pool.start_date.isoformat(), "today": get_nba_today().isoformat(),
            "on_day": on_day.isoformat(), "target_day": pool.target_day, **scoring,
            "players": _players(pool.streamers), "swap": ask}
    season = evidence.season if evidence is not None else {}
    answer = await _ask(body, ctx, lambda a: read_swap(a, pool.streamers, state, ask, season))
    found = read_swap(answer, pool.streamers, state, ask, season)
    # The pool carries the prices the swap was picked on (the rows' figures and the pickup's copy say
    # them), even when they moved since the list was ranked
    _apply(read_list(answer, pool.streamers))
    return found


# --------------------------- players' prices --------------------------- #


@dataclass(frozen=True)
class PlayerPrices:
    """A player priced by the service (`POST /v1/players/season`)."""

    per_game: Optional[float]                              # rest of season: expected points a game
    # each day asked for: his expected points (the line that night times the chance he plays it),
    # None on a day his team is off or past the service's reach; None when no days were asked
    nights: Optional[tuple[Optional[float], ...]] = None

    def on(self, i: int) -> Optional[float]:
        """His expected points on the `i`th day asked for."""
        return self.nights[i] if self.nights is not None and 0 <= i < len(self.nights) else None


def read_prices(answer: Mapping[str, Any], asked: Sequence[int], days: Sequence[date] = ()) -> dict[int, PlayerPrices]:
    """The priced players by NBA id. Raises unless it is every player asked, in order, each price a
    number or none, and his nights one for each day asked (none when no day was). A player priced
    with no nights when days were asked is a service that didn't read them (one from before step
    7d): an error, not a player with no nights. The service prices nights for every player it prices
    (one with no team or no night left is unpriced)."""
    rows = _list(answer["players"], "the players")
    if [int(r["nba_id"]) for r in rows] != list(asked):
        raise ValueError("prices for other players than the ones asked")
    out: dict[int, PlayerPrices] = {}
    for r in rows:
        per_game = _maybe(r["per_game"], "a season price")
        nights = r.get("nights")
        if nights is not None:
            nights = tuple(_maybe(v, "a night's price") for v in _list(nights, "the nights"))
            if len(nights) != len(days):
                raise ValueError(f"player {r['nba_id']} priced on other days than the ones asked")
        elif days and per_game is not None:
            raise ValueError(f"player {r['nba_id']} priced but not on the days asked")
        if per_game is not None or nights is not None:
            out[int(r["nba_id"])] = PlayerPrices(per_game, nights)
    return out


async def player_prices(league_info: Any, nba_ids: Iterable[Optional[int]], *, team_id: Optional[int] = None,
                        days: Sequence[date] = (), today: Optional[date] = None, points_only: bool = False,
                        context: Optional[Mapping[str, Any]] = None,
                        scoring: Optional[Mapping[str, Any]] = None) -> dict[int, PlayerPrices]:
    """Each player the service prices, by NBA id, under the scoring the team's board values are
    under (category value in a category league): his rest-of-season price and, for each of `days`,
    his expected points (`nights`, in the order of `days`). Only the days from the fantasy day to the
    service's reach are asked; the rest are None. `points_only`: none in a category league (nothing
    asked). `scoring`: the league's, already read (`_scoring`). Raises `unavailable()` when the service
    can't answer."""
    asked = sorted({int(i) for i in nba_ids if i is not None})
    if not asked:
        return {}
    today = today or get_nba_today()
    priceable = sorted({d for d in days if today <= d <= today + timedelta(days=REACH_DAYS)})
    ctx = {"players": len(asked), **({"days": len(priceable)} if days else {}), **(context or {})}
    _check_paused(SEASON_KIND, ctx)
    if scoring is None:
        scoring = await _league_scoring(league_info, team_id, ctx, SEASON_KIND)
    if points_only and "categories" in scoring:
        return {}
    body = {"today": today.isoformat(), **scoring, "players": asked,
            **({"days": [d.isoformat() for d in priceable]} if priceable else {})}
    answer = await _ask(body, ctx, lambda a: read_prices(a, asked, priceable), SEASON_KIND)
    priced = read_prices(answer, asked, priceable)
    if not days:
        return priced
    # back onto the days asked for, in their order (`read_prices` checked one night a day asked)
    at = {d: i for i, d in enumerate(priceable)}

    def spread(nights: tuple[Optional[float], ...]) -> tuple[Optional[float], ...]:
        return tuple(nights[at[d]] if d in at else None for d in days)

    return {nba: PlayerPrices(found.per_game, spread(found.nights) if found.nights is not None else None)
            for nba, found in priced.items()}


async def season_prices(league_info: Any, nba_ids: Mapping[int, int], *, today: Optional[date] = None,
                        context: Optional[Mapping[str, Any]] = None) -> dict[int, float]:
    """Each board player's rest-of-season price per game by ESPN id (`nba_ids`: ESPN id -> NBA id),
    under the scoring the board's values are under (category value in a category league); only the
    ones the engine prices. Raises `unavailable()` when the service can't answer."""
    priced = await player_prices(league_info, nba_ids.values(), today=today, context=context)
    return {espn: found.per_game for espn, nba in nba_ids.items()
            if (found := priced.get(nba)) is not None and found.per_game is not None}


@dataclass(frozen=True)
class RosterPrices:
    """Players priced by their provider key: ESPN id (`roster_prices`) or normalized name
    (`name_prices`, Yahoo)."""

    value_kind: str                     # what the prices measure: "fpts", or "cat_value" in a category league
    nba_ids: dict[Any, int]             # key -> NBA id, for every player asked that has one
    priced: dict[Any, PlayerPrices]     # key -> his prices; absent = the engine doesn't price him

    def per_game(self, key: Any) -> Optional[float]:
        found = self.priced.get(key)
        return found.per_game if found is not None else None

    def night(self, key: Any, i: int = 0) -> Optional[float]:
        found = self.priced.get(key)
        return found.on(i) if found is not None else None

    def left(self, key: Any) -> float:
        """His expected points summed over the days asked (0 when the engine doesn't price him)."""
        found = self.priced.get(key)
        if found is None or found.nights is None:
            return 0.0
        return sum(v for v in found.nights if v is not None)


def _ids_and_scoring(league_info: Any, team_id: Optional[int], espn_ids: list[int],
                     resolved: Any = None) -> tuple[dict[int, int], dict]:
    from services.providers.identity import nba_ids_by_espn_id

    scoring = fantasy_client.scoring_body(resolved) if resolved is not None else _scoring(league_info, team_id)
    return nba_ids_by_espn_id(espn_ids), scoring


async def roster_prices(league_info: Any, espn_ids: Iterable[int], *, team_id: Optional[int] = None,
                        days: Sequence[date] = (), today: Optional[date] = None,
                        context: Optional[Mapping[str, Any]] = None, resolved: Any = None) -> RosterPrices:
    """Players by ESPN id priced by the service (`player_prices`): each one's per-game price over the
    rest of the season, and his expected points on each of `days`, under the scoring the team's
    figures are under (`value_kind`; `resolved`: a `ResolvedScoring` the caller already holds). A player with no NBA id, or one the engine doesn't price, has
    none: no stored average stands in (step 7e). Raises `unavailable()` when the service can't
    answer."""
    ids = sorted({int(e) for e in espn_ids})
    if not ids:
        return RosterPrices("fpts", {}, {})
    ctx = {"players": len(ids), **(context or {})}
    try:
        nba_ids, scoring = await run_db("prices.ids", _ids_and_scoring, league_info, team_id, ids, resolved)
    except Exception as exc:
        raise fantasy_client.failed(SEASON_KIND, exc, ctx) from None
    found = await player_prices(league_info, nba_ids.values(), team_id=team_id, days=days, today=today,
                                context=context, scoring=scoring)
    value_kind = "cat_value" if "categories" in scoring else "fpts"
    return RosterPrices(value_kind, nba_ids, {e: found[n] for e, n in nba_ids.items() if n in found})


def _name_ids_and_scoring(players: list[tuple[str, Optional[str]]], resolved: Any) -> tuple[dict[str, int], dict]:
    from services.providers.identity import nba_ids_by_name_and_team

    return nba_ids_by_name_and_team(players), fantasy_client.scoring_body(resolved)


async def name_prices(players: Iterable[tuple[str, Optional[str]]], resolved: Any, *, days: Sequence[date] = (),
                      today: Optional[date] = None,
                      context: Optional[Mapping[str, Any]] = None) -> RosterPrices:
    """`roster_prices` for a provider with no ESPN ids (Yahoo): players by normalized name
    (`player_service._normalize_name`) with their NBA team, under the league's resolved scoring,
    keyed by the name. A name shared by two players in play resolves by the team
    (`nba_ids_by_name_and_team`); one the team doesn't settle has no NBA id, so no price. Raises
    `unavailable()` when the service can't answer."""
    teams: dict[str, Optional[str]] = {}
    for name, team in players:
        if name:
            teams[name] = teams.get(name) or team
    keys = sorted(teams)
    if not keys:
        return RosterPrices("fpts", {}, {})
    ctx = {"players": len(keys), **(context or {})}
    try:
        nba_ids, scoring = await run_db("prices.name_ids", _name_ids_and_scoring,
                                        [(k, teams[k]) for k in keys], resolved)
    except Exception as exc:
        raise fantasy_client.failed(SEASON_KIND, exc, ctx) from None
    found = await player_prices(None, nba_ids.values(), days=days, today=today, context=context,
                                scoring=scoring)
    value_kind = "cat_value" if "categories" in scoring else "fpts"
    return RosterPrices(value_kind, nba_ids, {k: found[n] for k, n in nba_ids.items() if n in found})
