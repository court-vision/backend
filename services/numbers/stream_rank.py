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
- A question the service can't answer (not set up, a failure, an answer it can't use)
  raises `fantasy_client.unavailable()` (503; logged and a `failed` row on the Latency page). The
  Python order, swap and season prices that answered before are gone (step 7c). A timeout pauses
  the asks for a minute, as `services.moves.day_plan` does.
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Callable, Collection, Iterable, Mapping, Optional, Sequence, TypedDict

from typestry import Route, features

from cv_core.logging import get_logger
from db.base import run_db
from schemas.lineup_editor import LineupState
from schemas.streamer import StreamerData, StreamerMode, StreamerPlayerResp
from services.numbers import fantasy_client
from services.scoring.limits import board_limit
from services.sports import facts_for, facts_of
from services.moves.daily_actions_service import (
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

KIND = features.STREAMERS_RANK.name
SEASON_KIND = features.PLAYERS_SEASON.name
BASES = (SEASON, AVERAGE)
# How far ahead the service prices a day (its `stream::REACH_DAYS`): a later day is never priced, so
# it isn't asked for
REACH_DAYS = 21


@dataclass(frozen=True)
class Ranked:
    """A list as the service ordered it."""

    streamers: list[StreamerPlayerResp]
    as_of: Optional[date]      # the engine's day, when it priced anyone


def _scoring(league_info: Any, team_id: Optional[int]) -> fantasy_client.Scoring:
    """The league's scoring as the service takes it (points weights, or a category league's
    categories), the one the boards' figures are priced under. Sync."""
    return fantasy_client.board_scoring(league_info, team_id)


def _fits(scoring: fantasy_client.Scoring, value_kind: str) -> bool:
    """Whether the scoring read for the service is the one the figures sent were priced under (a
    category league's category value, else points). A team whose scoring changed between the two
    reads is a failed call, so one request never mixes the two scales."""
    return ("categories" in scoring) == (value_kind == "cat_value")


def _players(streamers: Sequence[StreamerPlayerResp]) -> list[features.StreamFreeAgent]:
    return [{"espn_id": s.player_id, "nba_id": s.nba_player_id, "game_days": list(s.game_days),
             "value": None, "free_agent": s.acquisition_status == "free_agent",
             "default_position": s.default_position_id} for s in streamers]


class _Limited(TypedDict, total=False):
    limit: Optional[features.LimitAhead]
    staff: list[features.StaffIn]


def _staff(state: Any) -> list[features.StaffIn]:
    """Whose starts a team's limit is kept for: everybody on its board, and whether his game has begun."""
    ids = facts_of(state).player_ids([p.player_id for p in state.players])
    return [{"nba_id": ids[p.player_id], "begun": bool(p.game_started)} for p in state.players if p.player_id in ids]


def _limited(state: Optional[LineupState]) -> _Limited:
    """The league's limit and whose starts it is kept for; nothing where it has none."""
    limit = board_limit(state) if state is not None else None
    return {} if limit is None else {"limit": limit, "staff": _staff(state)}


# A free agent as the service listed him
_Row = tuple[StreamerPlayerResp, features.Streamer]


def read_list(answer: features.StreamAnswer, streamers: Sequence[StreamerPlayerResp]) -> list[_Row]:
    """The service's list in its order. Raises (ValueError, KeyError) unless it is every free agent
    sent, once each, a projected one priced on each of his game days."""
    by_id = {s.player_id: s for s in streamers}
    found = answer["players"]
    if len(found) != len(streamers) or {r["espn_id"] for r in found} != set(by_id) or len(by_id) != len(streamers):
        raise ValueError("a list that isn't the free agents sent")
    out = [(by_id[r["espn_id"]], r) for r in found]
    for s, r in out:
        values = r["live_values"]
        if values is not None and len(values) != len(s.game_days):
            raise ValueError(f"free agent {s.player_id} priced on other nights than his games")
        if r["projected"] != (values is not None):
            raise ValueError(f"free agent {s.player_id} is projected without his nights, or the reverse")
    if answer["engine"] is None and any(r["projected"] for r in found):
        raise ValueError("prices without the engine state they came from")
    return out


def _as_of(answer: features.StreamAnswer) -> Optional[date]:
    engine = answer["engine"]
    if engine is None or not any(r["projected"] for r in answer["players"]):
        return None
    return date.fromisoformat(engine["as_of"])


def _apply(rows: Sequence[_Row]) -> list[StreamerPlayerResp]:
    """The free agents in the list's order, each with the prices the service answered (in place)."""
    for s, r in rows:
        s.live_values, s.live_week, s.live_day = r["live_values"], r["live_week"], r["live_day"]
        s.streamer_score = r["score"]
    return [s for s, _ in rows]


# A service that times out is not asked again for a while (the daily actions answer their teams one
# after another); a refused list or any other failure doesn't pause the asks.
PAUSE_AFTER_TIMEOUT_S = 60.0
_paused_until = 0.0


def _pause_on_timeout(exc: Exception) -> None:
    global _paused_until
    if isinstance(exc, fantasy_client.TimedOut):
        _paused_until = time.monotonic() + PAUSE_AFTER_TIMEOUT_S
        log.warning("stream_rank_paused", seconds=PAUSE_AFTER_TIMEOUT_S, error=type(exc).__name__)


def _check_paused(kind: str, ctx: Mapping[str, Any]) -> None:
    """Turned away unasked while paused; recorded like any failure."""
    if time.monotonic() < _paused_until:
        raise fantasy_client.failed(kind, fantasy_client.Paused("a timeout within the last minute"), ctx)


async def _ask[Takes, Answers](route: Route[Takes, Answers], body: Takes, ctx: Mapping[str, Any],
                               check: Callable[[Answers], object]) -> Answers:
    return await asyncio.to_thread(fantasy_client.answer, route, body, ctx, check=check, on_failure=_pause_on_timeout)


async def _league_scoring(league_info: Any, team_id: Optional[int], ctx: Mapping[str, Any], kind: str = KIND,
                          value_kind: Optional[str] = None) -> fantasy_client.Scoring:
    """The league's scoring as the service takes it, checked against `value_kind` (what the figures
    sent measure) when given. Raises `unavailable()` when it can't be read (a failed call)."""
    try:
        scoring = await run_db("stream_rank.scoring", _scoring, league_info, team_id)
    except Exception as exc:
        raise fantasy_client.failed_here(kind, exc, ctx) from None
    if value_kind is not None and not _fits(scoring, value_kind):
        raise fantasy_client.failed_here(kind, ValueError("the league's scoring changed between two reads"), ctx)
    return scoring


async def rank(streamers: list[StreamerPlayerResp], league_info: Any, *, team_id: Optional[int], mode: StreamerMode,
               start: date, today: date, on_day: date, target_day: Optional[int], value_kind: str,
               state: Optional[LineupState] = None, context: Optional[Mapping[str, Any]] = None) -> Ranked:
    """The list priced and ordered by the service (see the module docstring).
    `on_day` is the day the list is for (a day's list: `start` + `target_day`); `value_kind` what the
    list's stored values measure. `state` is the team's board in a league that limits a stat, where a pickup
    is worth what he adds to the best use of what is left of it."""
    if not streamers:
        return Ranked([], None)
    ctx = {"players": len(streamers), "mode": mode.value, "team_id": team_id, **(context or {})}
    _check_paused(KIND, ctx)
    scoring = await _league_scoring(league_info, team_id, ctx, value_kind=value_kind)
    daily = mode == StreamerMode.DAILY
    body: features.StreamRequest = {
        "mode": "daily" if daily else "week", "start": start.isoformat(), "today": today.isoformat(),
        "on_day": on_day.isoformat(), "target_day": target_day if daily else None, **scoring,
        "players": _players(streamers), "swap": None, **_limited(state)}
    answer = await _ask(features.STREAMERS_RANK, body, ctx, lambda a: read_list(a, streamers))
    return Ranked(_apply(read_list(answer, streamers)), _as_of(answer))


# ------------------------------- the swap ------------------------------- #


def swap_ask(state: LineupState, *, ir_eligible: Mapping[int, bool], evidence: Optional[DropEvidence],
             protected: Collection[int], ratio: float) -> features.SwapAsk:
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


def read_swap(answer: features.StreamAnswer, pool: Sequence[StreamerPlayerResp], state: LineupState,
              ask: features.SwapAsk, season: Mapping[int, float] = {}) -> Optional[TransactionSuggestion]:
    """The service's swap in the backend's types. Raises unless it was priced on the engine's state,
    the pickup is a free agent in
    the pool off the roster, and the drop one of the candidates sent (none with a seat open), weighed
    on a basis the backend knows, and at his rest-of-season price whenever the backend holds one
    (`season`, `DropEvidence.season`): a drop weighed lower would let a pickup through that the
    known price refuses. With the evidence asked, only that price counts (step 7e)."""
    read_list(answer, pool)
    if answer["engine"] is None:
        raise ValueError("a swap without the engine's prices")
    found = answer["swap"]
    if found is None:
        return None
    pickup = {s.player_id: s for s in pool}[found["pickup"]]
    roster = {p.player_id: p for p in state.players}
    if pickup.acquisition_status != "free_agent" or pickup.player_id in roster:
        raise ValueError(f"a pickup ({pickup.player_id}) who can't be added")
    drop_id = found["drop"]
    if drop_id is None:
        if not ask["open_seat"]:
            raise ValueError("a pickup with no drop on a full roster")
        return TransactionSuggestion(pickup, None)
    if ask["open_seat"] or drop_id not in {d["espn_id"] for d in ask["drops"]}:
        raise ValueError(f"a drop ({drop_id}) that isn't a candidate")
    basis, value = found["drop_basis"], found["drop_value"]
    if basis not in BASES or value is None:
        raise ValueError(f"a drop weighed on {basis!r}, at {value}")
    if drop_id in season and basis != SEASON:
        raise ValueError(f"a drop ({drop_id}) weighed on {basis!r} though his rest-of-season price is known")
    if ask["evidence"] and basis != SEASON:
        # with the evidence asked, a drop the engine has no rest-of-season price for is never the drop
        raise ValueError(f"a drop ({drop_id}) weighed on {basis!r} though only his rest-of-season price counts")
    return TransactionSuggestion(pickup, roster[drop_id], DropValue(value, basis == SEASON))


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
    body: features.StreamRequest = {
        "mode": "daily", "start": pool.start_date.isoformat(), "today": facts_of(league_info).today().isoformat(),
        "on_day": on_day.isoformat(), "target_day": pool.target_day, **scoring,
        "players": _players(pool.streamers), "swap": ask, **_limited(state)}
    season = evidence.season if evidence is not None else {}
    answer = await _ask(features.STREAMERS_RANK, body, ctx, lambda a: read_swap(a, pool.streamers, state, ask, season))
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
    # in a sport whose players take turns, what he is on each of `nights`
    nights_as: Optional[tuple[Optional[features.NightAs], ...]] = None

    def on(self, i: int) -> Optional[float]:
        """His expected points on the `i`th day asked for."""
        return self.nights[i] if self.nights is not None and 0 <= i < len(self.nights) else None


def read_prices(answer: features.SeasonAnswer, asked: Sequence[int], days: Sequence[date] = ()
                ) -> dict[int, PlayerPrices]:
    """The priced players by NBA id. Raises ValueError unless it is every player asked, in order, and
    his nights one for each day asked (none when no day was). A player priced with no nights when days
    were asked is a service that didn't read them (one from before step 7d): an error, not a player
    with no nights. The service prices nights for every player it prices (one with no team or no night
    left is unpriced)."""
    rows = answer["players"]
    if [r["nba_id"] for r in rows] != list(asked):
        raise ValueError("prices for other players than the ones asked")
    out: dict[int, PlayerPrices] = {}
    for r in rows:
        per_game, nights, turns = r["per_game"], r.get("nights"), r.get("nights_as")
        if any(each is not None and len(each) != len(days) for each in (nights, turns)):
            raise ValueError(f"player {r['nba_id']} priced on other days than the ones asked")
        if nights is None and days and per_game is not None:
            raise ValueError(f"player {r['nba_id']} priced but not on the days asked")
        if per_game is not None or nights is not None:
            out[r["nba_id"]] = PlayerPrices(per_game, tuple(nights) if nights is not None else None,
                                            tuple(turns) if turns is not None else None)
    return out


async def player_prices(league_info: Any, nba_ids: Iterable[Optional[int]], *, team_id: Optional[int] = None,
                        days: Sequence[date] = (), today: Optional[date] = None, points_only: bool = False,
                        context: Optional[Mapping[str, Any]] = None,
                        scoring: Optional[fantasy_client.Scoring] = None) -> dict[int, PlayerPrices]:
    """Each player the service prices, by NBA id, under the scoring the team's board values are
    under (category value in a category league): his rest-of-season price and, for each of `days`,
    his expected points (`nights`, in the order of `days`). Only the days from the fantasy day to the
    service's reach are asked; the rest are None. `points_only`: none in a category league (nothing
    asked). `scoring`: the league's, already read (`_scoring`). Raises `unavailable()` when the service
    can't answer."""
    asked = sorted({int(i) for i in nba_ids if i is not None})
    if not asked:
        return {}
    facts = facts_of(league_info) if scoring is None else facts_for(scoring.get("sport"))
    today = today or facts.today()
    priceable = sorted({d for d in days if today <= d <= today + timedelta(days=REACH_DAYS)})
    ctx = {"players": len(asked), **({"days": len(priceable)} if days else {}), **(context or {})}
    _check_paused(SEASON_KIND, ctx)
    if scoring is None:
        scoring = await _league_scoring(league_info, team_id, ctx, SEASON_KIND)
    if points_only and "categories" in scoring:
        return {}
    body: features.SeasonRequest = {"today": today.isoformat(), **scoring, "players": asked}
    if priceable:
        body["days"] = [d.isoformat() for d in priceable]
    answer = await _ask(features.PLAYERS_SEASON, body, ctx, lambda a: read_prices(a, asked, priceable))
    priced = read_prices(answer, asked, priceable)
    if not days:
        return priced
    # back onto the days asked for, in their order (`read_prices` checked one night a day asked)
    at = {d: i for i, d in enumerate(priceable)}

    def spread[Night](nights: Optional[tuple[Optional[Night], ...]]) -> Optional[tuple[Optional[Night], ...]]:
        return None if nights is None else tuple(nights[at[d]] if d in at else None for d in days)

    return {nba: PlayerPrices(found.per_game, spread(found.nights), spread(found.nights_as))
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
                     resolved: Any = None) -> tuple[dict[int, int], fantasy_client.Scoring]:
    scoring = fantasy_client.scoring_body(resolved) if resolved is not None else _scoring(league_info, team_id)
    return facts_for(scoring.get("sport")).player_ids(espn_ids), scoring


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
        raise fantasy_client.failed_here(SEASON_KIND, exc, ctx) from None
    found = await player_prices(league_info, nba_ids.values(), team_id=team_id, days=days, today=today,
                                context=context, scoring=scoring)
    value_kind = "cat_value" if "categories" in scoring else "fpts"
    return RosterPrices(value_kind, nba_ids, {e: found[n] for e, n in nba_ids.items() if n in found})


def _name_ids_and_scoring(players: list[tuple[str, Optional[str]]], resolved: Any
                          ) -> tuple[dict[str, int], fantasy_client.Scoring]:
    from services.leagues.providers.identity import nba_ids_by_name_and_team

    return nba_ids_by_name_and_team(players), fantasy_client.scoring_body(resolved)


async def name_prices(players: Iterable[tuple[str, Optional[str]]], resolved: Any, *, days: Sequence[date] = (),
                      today: Optional[date] = None,
                      context: Optional[Mapping[str, Any]] = None) -> RosterPrices:
    """`roster_prices` for a provider with no ESPN ids (Yahoo): players by normalized name
    (`cv_core.transformers.normalize_name`) with their NBA team, under the league's resolved scoring,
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
        raise fantasy_client.failed_here(SEASON_KIND, exc, ctx) from None
    found = await player_prices(None, nba_ids.values(), days=days, today=today, context=context,
                                scoring=scoring)
    value_kind = "cat_value" if "categories" in scoring else "fpts"
    return RosterPrices(value_kind, nba_ids, {k: found[n] for k, n in nba_ids.items() if n in found})
