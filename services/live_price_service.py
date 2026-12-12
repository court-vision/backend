"""
The live prices a Week desk decision reads (the Live rankings plan, step 8).

    prices(scoring, nba_ids, espn_ids=...)  ->  LivePrices, or None

One read of the morning's live projection (`services.live_projection.load`) and
each team's games left (nba.games, the schedule the lanes and the fills plan on;
the season calendar when it has none), kept a few minutes per process, then each
player asked for priced under the league's scoring (`services.live_prices.price`).

An OUT standing on one of his games when he is priced (nba.player_availability,
read every minute) caps the chance he plays it at nothing (`out_caps`). Every
other status is the projection's own since pricing step 8b (James, 2026-12-12:
drop the caps): it reads each player's standing verdicts and gives the game
each speaks for the chance behind that status, refitted from our own verdicts
and box scores every morning (data-platform `services/status_refit.py`), the
hand-set one (`cv_core.availability.NEXT_GAME_CHANCE`) where too few games fit
it. The engine reruns on every verdict, so a tag put on him since the morning
reaches the prices with it; the stored snapshot only knows the morning's.

The pricing engine on the features service prices from what the tables hold now (a game
counts as played the moment its box score is final) and rebuilds when a verdict, a note,
the schedule or a box score changes, and as the day turns. Prices read the engine's rows
in place of the stored snapshot whenever it answers on the stored snapshot's day or a
later one (`engine_client.served`); with the engine unreachable, behind the stored
snapshot, or with `ENGINE_PRICES` off, they read the stored snapshot.
The scoring and the out caps stay the backend's own either way. A sample of the
reads is still compared with the engine's own pricing of its nights (`shadow_lines`).

None means "decide as before": a league scored by categories (a stream there is
worth what the matchup's open categories make it, which no single number knows),
a league that scores double-doubles (the projection carries no such line), no
snapshot fresh enough, or no calendar. A player the snapshot does not carry is
simply absent, and his row keeps the value it had. So nothing here can fail a
board: every caller falls back to the stored averages it read before.

Sync: call through `run_db`.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import TYPE_CHECKING, Iterable, Mapping, Optional

from cv_core.availability import game_caps

from core.logging import get_logger
from core.settings import settings
from core.sync_cache import SyncTTLCache
from services import engine_client, live_projection, schedule_service
from services.live_prices import LivePrice, price
from utils.espn_helpers import normalize_nba_abbrev

if TYPE_CHECKING:
    from services.scoring.resolver import ResolvedScoring

log = get_logger("live_prices")

# The projection is written once a morning (and once more when the analyst's
# notes land), so a few minutes is as stale as a board can read it
CACHE_TTL_SECONDS = 300.0
_CACHE = SyncTTLCache("live_price_inputs", ttl_seconds=CACHE_TTL_SECONDS, max_entries=4)

# The availability job writes a verdict every two minutes at most, and a lane decides
# at the first tip-off: a minute is as stale as a verdict may be read
VERDICT_TTL_SECONDS = 60.0
_VERDICTS = SyncTTLCache("live_price_verdicts", ttl_seconds=VERDICT_TTL_SECONDS, max_entries=4)
# A verdict older than this says nothing about his next game (as the morning's build reads them)
VERDICT_FRESH = timedelta(days=2)

# How far ahead a player is priced day by day: past the longest matchup a league
# plays (a two-week playoff round, the merged All-Star week)
REACH_DAYS = 21


@dataclass(frozen=True)
class _Inputs:
    """What every league's prices are built from, for one fantasy day."""

    snapshot: Optional[live_projection.LiveSnapshot]
    game_days: Mapping[str, tuple[date, ...]]      # each NBA team's game days from the day on
    nba_of: Mapping[int, int] = field(default_factory=dict)   # ESPN id -> NBA id, the snapshot's players


@dataclass(frozen=True)
class LivePrices:
    """The players asked for, priced from `today` on, by NBA id."""

    as_of: date                                    # the morning the projection was built
    today: date
    by_id: Mapping[int, LivePrice] = field(default_factory=dict)
    nba_of: Mapping[int, int] = field(default_factory=dict)   # the ESPN ids asked for -> NBA id

    def get(self, nba_id: Optional[int]) -> Optional[LivePrice]:
        return self.by_id.get(nba_id) if nba_id is not None else None

    def of_espn(self, espn_id: Optional[int]) -> Optional[LivePrice]:
        return self.get(self.nba_of.get(espn_id)) if espn_id is not None else None

    def season_by_espn_id(self) -> dict[int, float]:
        """Each ESPN id's rest-of-season price: expected points per game on his team's schedule."""
        out: dict[int, float] = {}
        for espn_id, nba_id in self.nba_of.items():
            found = self.by_id.get(nba_id)
            if found is not None and found.season.per_game is not None:
                out[espn_id] = found.season.per_game
        return out


def _game_days(today: date) -> dict[str, tuple[date, ...]]:
    """Each NBA team's game days from `today` on: the schedule's (nba.games), so a price
    is dated on the nights the lanes and the fills plan, or the season calendar's when the
    schedule holds none."""
    return _schedule_game_days(today) or _calendar_game_days(today)


def _schedule_game_days(today: date) -> dict[str, tuple[date, ...]]:
    from functools import reduce
    from operator import or_

    from db.models.nba.games import FANTASY_SEASON_TYPES, SEASON_TYPES, Game

    # the games fantasy counts, by the id's own prefix (the season type every writer derives from it)
    counted = reduce(or_, (Game.game_id.startswith(prefix) for prefix, kind in SEASON_TYPES.items()
                           if kind in FANTASY_SEASON_TYPES))
    out: dict[str, set[date]] = {}
    rows = (Game.select(Game.game_date, Game.home_team, Game.away_team)
            .where((Game.season == settings.nba_season) & (Game.game_date >= today) & counted)
            .tuples())
    for day, home, away in rows:
        for team in (home, away):
            if team:
                out.setdefault(normalize_nba_abbrev(str(team)), set()).add(day)
    return {team: tuple(sorted(days)) for team, days in out.items()}


def _calendar_game_days(today: date) -> dict[str, tuple[date, ...]]:
    out: dict[str, list[date]] = {}
    for week in schedule_service.iter_weeks():
        start, span = week["start_date"], int(week["game_span"])
        for team, played in (week["games"] or {}).items():
            for key, on in (played or {}).items():
                if not on or int(key) >= span:
                    continue
                day = start + timedelta(days=int(key))
                if day >= today:
                    out.setdefault(normalize_nba_abbrev(str(team)), []).append(day)
    return {team: tuple(sorted(set(days))) for team, days in out.items()}


def _load(today: date) -> _Inputs:
    try:
        game_days = _game_days(today)
    except FileNotFoundError:
        return _Inputs(None, {})
    snapshot = live_projection.load(settings.nba_season, today)
    nba_of = {p.espn_id: pid for pid, p in snapshot.players.items() if p.espn_id is not None} if snapshot else {}
    return _Inputs(snapshot, game_days, nba_of)


def _inputs(today: date) -> _Inputs:
    return _CACHE.get_or_build((settings.nba_season, today), lambda: _load(today))


Standing = Mapping[int, tuple[tuple[date, str], ...]]


def _load_verdicts(today: date) -> Standing:
    """Each player's verdicts that can still speak for a game of his: not older than
    `VERDICT_FRESH`, and either not settled by a box score yet or on a game from today on
    (a box score's OUT before the tip). By NBA id, (date, verdict), oldest first."""
    from db.models.nba.availability import PlayerAvailability as A

    out: dict[int, list[tuple[date, str]]] = {}
    rows = (A.select(A.player, A.game_date, A.verdict)
            .where((A.game_date >= today - VERDICT_FRESH) & ((A.final == False) | (A.game_date >= today)))  # noqa: E712
            .order_by(A.player, A.game_date)
            .tuples())
    for player_id, day, verdict in rows:
        out.setdefault(int(player_id), []).append((day, str(verdict)))
    return {pid: tuple(found) for pid, found in out.items()}


# The verdicts that still cap a price here: an out is a certain miss whichever way it is read, and
# the cap catches the outs the projection does not read yet (one the report wrote for tomorrow while
# his team still plays today, and any since the stored snapshot when prices read that)
CAPPING = frozenset({"out"})


def out_caps(verdicts: Iterable[tuple[date, str]], game_days, today: date) -> dict[date, float]:
    """`cv_core.availability.game_caps` with only an out capping: the later-dated verdict on a game
    still stands, so a later tag of any other status lifts an earlier out's cap on that game."""
    return game_caps(
        [(when, verdict if str(verdict).strip().lower() in CAPPING else "available") for when, verdict in verdicts],
        game_days, today,
    )


def _verdicts(today: date) -> Standing:
    """`_load_verdicts`, kept a minute; none when the read fails (the morning's chances stand)."""
    try:
        return _VERDICTS.get_or_build(today, lambda: _load_verdicts(today))
    except Exception as exc:
        log.warning("live_price_verdicts_unavailable", error=f"{type(exc).__name__}: {exc}")
        return {}


def _served(inputs: _Inputs) -> _Inputs:
    """`inputs` with the engine's rows in place of the stored snapshot when prices may read them
    (`engine_client.served`), the stored snapshot's ESPN ids kept (the same players)."""
    if inputs.snapshot is None:
        return inputs
    snapshot = engine_client.served(inputs.snapshot)
    return inputs if snapshot is inputs.snapshot else _Inputs(snapshot, inputs.game_days, inputs.nba_of)


def available(today: Optional[date] = None) -> bool:
    """Whether there is a projection fresh enough to price on. A caller that has yet to
    resolve the league's scoring asks this first, and reads nothing more when there is none."""
    return _inputs(today or schedule_service.get_nba_today()).snapshot is not None


def snapshot(today: Optional[date] = None) -> Optional[live_projection.LiveSnapshot]:
    """The live projection the prices read (kept a few minutes per process; the engine's rows
    whenever prices may read them), or None when none is fresh enough. Sync: call through
    `run_db`."""
    return _served(_inputs(today or schedule_service.get_nba_today())).snapshot


@dataclass(frozen=True)
class LiveReads:
    """What the prices are read from, for a reader that prices nothing itself (the breakout list)."""

    today: date
    snapshot: live_projection.LiveSnapshot
    game_days: Mapping[str, tuple[date, ...]]      # each NBA team's game days from `today` on
    verdicts: Standing


def reads(today: Optional[date] = None) -> Optional[LiveReads]:
    """The projection the prices read (`snapshot`, so the same rows whichever those are), each
    team's game days and the standing verdicts, kept as long as `prices` keeps them, or None
    when no projection is fresh enough. Sync: call through `run_db`."""
    today = today or schedule_service.get_nba_today()
    rows = snapshot(today)
    if rows is None:
        return None
    return LiveReads(today=today, snapshot=rows, game_days=_inputs(today).game_days, verdicts=_verdicts(today))


def supported(scoring: "ResolvedScoring") -> bool:
    """Whether a league's decisions can read the live prices (see the module docstring)."""
    return not scoring.is_categories and not scoring.points.uses_game_only_stats


def prices(scoring: "ResolvedScoring", nba_ids: Iterable[Optional[int]] = (), *,
           espn_ids: Iterable[Optional[int]] = (), today: Optional[date] = None) -> Optional[LivePrices]:
    """Each player asked for that the morning's projection carries, by NBA id or
    ESPN id, priced from `today` on (the fantasy day, by default) under
    `scoring`. None: decide as before."""
    if not supported(scoring):
        return None
    today = today or schedule_service.get_nba_today()
    inputs = _served(_inputs(today))
    snapshot = inputs.snapshot
    if snapshot is None:
        return None
    nba_of = {e: inputs.nba_of[e] for e in espn_ids if e is not None and e in inputs.nba_of}
    reach = today + timedelta(days=REACH_DAYS)
    score = scoring.points.score
    standing = _verdicts(today)
    started = time.perf_counter()
    out: dict[int, LivePrice] = {}
    for nba_id in {i for i in nba_ids if i is not None} | set(nba_of.values()):
        player = snapshot.players.get(nba_id)
        if player is None or not player.team:
            continue
        game_days = inputs.game_days.get(normalize_nba_abbrev(player.team), ())
        caps = out_caps(standing.get(nba_id, ()), game_days, today)
        found = price(player, score, game_days, reach, caps)
        if found is not None:
            out[nba_id] = found
    # the engine's own pricing of the same nights compared, now and then
    engine_client.shadow_lines(snapshot, inputs.game_days, today, reach, out,
                               (time.perf_counter() - started) * 1000)
    return LivePrices(as_of=snapshot.as_of, today=today, by_id=out, nba_of=nba_of)


def prices_soft(scoring: "ResolvedScoring", nba_ids: Iterable[Optional[int]] = (), *,
                espn_ids: Iterable[Optional[int]] = (), today: Optional[date] = None) -> Optional[LivePrices]:
    """`prices`, or None when the read fails: a board is never failed by its prices."""
    try:
        return prices(scoring, nba_ids, espn_ids=espn_ids, today=today)
    except Exception as exc:
        log.warning("live_prices_unavailable", error=f"{type(exc).__name__}: {exc}")
        return None


def clear_cache() -> None:
    _CACHE.clear()
    _VERDICTS.clear()
    engine_client.forget()
