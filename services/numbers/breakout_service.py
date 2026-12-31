"""
Breakout Streamer Service

Who is expected to gain minutes while a regular is out (`services.numbers.breakouts`):
the players expected to play, on a team with a prominent regular out, whose
minutes in their next game are above their season's. The Week desk's Breakouts
view, the public Analytics route and Dime's injury beneficiaries tool all read
this one function.

The players are the morning's stored live projection (`services.numbers.live_projection`:
their teams and season minutes). Each one's next game (the chance he plays it and
his minutes in it) is the pricing engine's (one `lines` call for the league, kept a
minute), so the list moves as soon as the engine has rerun on a verdict, and carries
the engine's split of his minutes by absent teammate. An out standing on his next
game caps it at nothing (`out_caps`), so a player ruled out leaves the list, and
counts as absent, within a minute. Every other status is in the engine's chance
itself (pricing step 8b).

The engine is the only source of the nights ("Facts in Python, processing in Rust",
step 7d): when it isn't set up, fails, or answers from a morning before the stored
snapshot's, the list is an error (503 `PRICING_UNAVAILABLE`), as every other priced
read is since step 7c. A player it has no night for (one on no team's roster), or a
night on another date than his team's next game on our schedule, is left out.

Until 2026-12 it read nba.breakout_candidates, which the data platform's
breakout detection still writes; nothing here reads that table any more.
"""

import time
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Iterable, Mapping, Optional

from cv_core.availability import chance_cap, game_caps, verdict_game
from typestry import features

from cv_core.logging import get_logger
from core.settings import settings
from core.sync_cache import SyncTTLCache
from db.base import db_operation
from cv_core.db.models.nba import PlayerSeasonStats
from schemas.breakout import (
    BreakoutData,
    BreakoutResp,
    BreakoutCandidateResp,
    BreakoutBeneficiary,
    BreakoutInjuredPlayer,
    BreakoutSignals,
)
from schemas.common import ApiStatus
from cv_core import schedule_service
from services.numbers import breakouts, live_projection, optimizer_client
from cv_core.schedule_service import (
    get_remaining_games,
    has_remaining_b2b,
)
from cv_core.espn_vocab import normalize_nba_abbrev

log = get_logger("breakouts")

MAX_CANDIDATES = 50
# What a failed ask of the engine's nights is recorded as (`optimizer_client.failed`)
ENDPOINT = "breakouts"
# How far ahead the engine is asked for a next game (the All-Star break is the longest gap)
ENGINE_REACH_DAYS = 10
# A list is read on a click, so the engine gets little time
ENGINE_TIMEOUT = optimizer_client.Timeout(2.0, connect=0.5)
# The engine's answer, or its failure, kept this long per process: every open of the list
# within it reads the same nights, and a slow engine is waited on once, not on every open.
ENGINE_TTL_SECONDS = 60.0
_ENGINE = SyncTTLCache("breakout_engine_nights", ttl_seconds=ENGINE_TTL_SECONDS, max_entries=4)

# Each team's game days move rarely: a few minutes is as stale as a list may read them (the
# stored projection is kept as long, `live_projection.kept`)
READS_TTL_SECONDS = 300.0
_READS = SyncTTLCache("breakout_game_days", ttl_seconds=READS_TTL_SECONDS, max_entries=4)
# The availability job writes a verdict every two minutes at most: a minute is as stale as
# a verdict may be read
VERDICT_TTL_SECONDS = 60.0
_VERDICTS = SyncTTLCache("breakout_verdicts", ttl_seconds=VERDICT_TTL_SECONDS, max_entries=4)
# A verdict older than this says nothing about his next game (as the morning's build reads them)
VERDICT_FRESH = timedelta(days=2)
# The verdicts that cap a next game here: an out is a certain miss whichever way it is read
CAPPING = frozenset({"out"})

Standing = Mapping[int, tuple[tuple[date, str], ...]]


@dataclass(frozen=True)
class Reads:
    """What the list is read from: the stored projection's players, each team's game days on our
    schedule from `today` on, and the verdicts standing."""

    today: date
    snapshot: live_projection.LiveSnapshot
    game_days: Mapping[str, tuple[date, ...]]
    verdicts: Standing


def _schedule_game_days(today: date) -> dict[str, tuple[date, ...]]:
    from functools import reduce
    from operator import or_

    from cv_core.db.models.nba.games import FANTASY_SEASON_TYPES, SEASON_TYPES, Game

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


def _game_days(today: date) -> dict[str, tuple[date, ...]]:
    """Each NBA team's game days from `today` on: the schedule's (nba.games), or the season
    calendar's when the schedule holds none."""
    try:
        return _schedule_game_days(today) or _calendar_game_days(today)
    except FileNotFoundError:
        return {}


def _load_verdicts(today: date) -> Standing:
    """Each player's verdicts that can still speak for a game of his: not older than
    `VERDICT_FRESH`, and either not settled by a box score yet or on a game from today on
    (a box score's OUT before the tip). By NBA id, (date, verdict), oldest first."""
    from cv_core.db.models.nba.availability import PlayerAvailability as A

    out: dict[int, list[tuple[date, str]]] = {}
    rows = (A.select(A.player, A.game_date, A.verdict)
            .where((A.game_date >= today - VERDICT_FRESH) & ((A.final == False) | (A.game_date >= today)))  # noqa: E712
            .order_by(A.player, A.game_date)
            .tuples())
    for player_id, day, verdict in rows:
        out.setdefault(int(player_id), []).append((day, str(verdict)))
    return {pid: tuple(found) for pid, found in out.items()}


def _verdicts(today: date) -> Standing:
    """`_load_verdicts`, kept a minute; none when the read fails (the engine's chances stand)."""
    try:
        return _VERDICTS.get_or_build(today, lambda: _load_verdicts(today))
    except Exception as exc:
        log.warning("breakout_verdicts_unavailable", error=f"{type(exc).__name__}: {exc}")
        return {}


def out_caps(verdicts: Iterable[tuple[date, str]], game_days, today: date) -> dict[date, float]:
    """`cv_core.availability.game_caps` with only an out capping: the later-dated verdict on a game
    still stands, so a later tag of any other status lifts an earlier out's cap on that game."""
    return game_caps(
        [(when, verdict if str(verdict).strip().lower() in CAPPING else "available") for when, verdict in verdicts],
        game_days, today,
    )


def reads(today: Optional[date] = None) -> Optional[Reads]:
    """The stored projection, each team's game days and the standing verdicts, or None when no
    projection is fresh enough. Sync: call through `run_db`."""
    today = today or schedule_service.get_nba_today()
    snapshot = live_projection.kept(settings.nba_season, today)
    if snapshot is None:
        return None
    game_days = _READS.get_or_build((settings.nba_season, today), lambda: _game_days(today))
    return Reads(today=today, snapshot=snapshot, game_days=game_days, verdicts=_verdicts(today))


def _ask_engine(reads: Reads) -> Optional[dict[int, features.ProjectedNight]]:
    """Each snapshot player's next night as the pricing engine has it now, by NBA id; None when
    it can't be read (not set up, no answer in time, or from a morning before the stored
    snapshot's), recorded as a failed ask."""
    ids = sorted(pid for pid, p in reads.snapshot.players.items() if p.team)
    ctx = {"players": len(ids)}
    ask: features.LinesRequest = {
        "players": ids, "start": reads.today.isoformat(),
        "end": (reads.today + timedelta(days=ENGINE_REACH_DAYS)).isoformat(),
        # the split of each night's minutes by absent teammate (the engine's step 4a)
        "owed": True,
    }
    started = time.perf_counter()
    try:
        if not optimizer_client.enabled():
            raise RuntimeError("the features service is not set up")
        answer = optimizer_client.post(features.LINES, ask, ENGINE_TIMEOUT)
        state = answer["state"]
        as_of = date.fromisoformat(state["as_of"])
        if as_of < reads.snapshot.as_of:
            raise ValueError(f"the engine's morning ({as_of}) is before the stored snapshot's "
                             f"({reads.snapshot.as_of})")
        # a player with no estimate (`absent`) has no nights
        out = {row["player_id"]: row["nights"][0] for row in answer["players"]
               if row["nights"] and not row.get("absent")}
    except Exception as exc:
        optimizer_client.answer_failed(ENDPOINT, exc, ctx, optimizer_client.since(started))
        return None
    optimizer_client.answered(ENDPOINT, optimizer_client.since(started), optimizer_client.own_ms(answer))
    # `basis` says whether the engine has rerun since the morning ("rerun") or not ("morning")
    log.info("breakout_engine_read", players=len(out), engine_version=state["version"],
             basis=state["basis"], as_of=as_of.isoformat())
    return out


def _engine_nights(reads: Reads) -> dict[int, features.ProjectedNight]:
    """`_ask_engine`, kept a minute. Raises `unavailable()` when the engine can't be read."""
    key = (reads.today, reads.snapshot.as_of, reads.snapshot.run_id)
    found = _ENGINE.get_or_build(key, lambda: _ask_engine(reads))
    if found is None:
        raise optimizer_client.unavailable()
    return found


def _engine_next(night: features.ProjectedNight, caps: Mapping[date, float]) -> Optional[breakouts.Next]:
    """A night of the engine's answer as a `Next`, under the backend's out caps; None when its chance
    is no chance or its minutes are below nothing (he is left out)."""
    day, chance, minutes = date.fromisoformat(night["date"]), night["chance"], night["minutes"]
    owed = tuple((o["player_id"], o["minutes"]) for o in night.get("owed") or ())
    if not (0.0 <= chance <= 1.0) or not minutes >= 0.0:
        return None
    return breakouts.Next(day=day, chance=min(chance, caps.get(day, 1.0)), minutes=minutes, owed=owed)


def _nexts(reads: Reads) -> dict[int, breakouts.Next]:
    """Every snapshot player's next game under the verdicts standing on it, off the engine. A
    player whose engine night is missing, unreadable or on another date than his team's next game
    here is left out, unless an out stands on that game: his absence is a fact the engine's night
    isn't needed for, and his team's other players are priced on it. Raises `unavailable()` when
    the engine can't be read."""
    engine = _engine_nights(reads)
    out: dict[int, breakouts.Next] = {}
    for pid, player in reads.snapshot.players.items():
        if not player.team:
            continue
        days = reads.game_days.get(normalize_nba_abbrev(player.team), ())
        caps = out_caps(reads.verdicts.get(pid, ()), days, reads.today)
        night = engine.get(pid)
        found = _engine_next(night, caps) if night is not None else None
        # The engine's night stands only when it is the game this schedule says is next: the
        # verdict caps are read off these game days, so a night on another date would go uncapped
        if found is not None and days and found.day == days[0]:
            out[pid] = found
        elif days and caps.get(days[0], 1.0) <= 0.0:
            out[pid] = breakouts.Next(day=days[0], chance=0.0, minutes=None)
    return out


def clear_cache() -> None:
    _ENGINE.clear()
    _READS.clear()
    _VERDICTS.clear()
    live_projection.forget()


def _status(verdicts, nxt: breakouts.Next, game_days, today: date) -> str:
    """How the absent player is listed: Doubtful when that is the verdict standing on his
    next game (the later-dated one where two speak for it), Out otherwise."""
    standing: Optional[tuple[date, str]] = None
    for when, verdict in verdicts:
        if nxt.day is None or verdict_game(when, game_days, today) != nxt.day or chance_cap(verdict) is None:
            continue
        if standing is None or when >= standing[0]:
            standing = (when, verdict)
    return "Doubtful" if standing is not None and standing[1].strip().lower() == "doubtful" else "Out"


def _season_rows(player_ids: list[int]) -> Mapping[int, tuple[float, str]]:
    """Each player's fantasy points a game this season (Court Vision's default points) and
    his position, from his newest season row."""
    if not player_ids:
        return {}
    rows = (PlayerSeasonStats.latest_per_player(settings.nba_season)
            .where(PlayerSeasonStats.player.in_(player_ids)))
    return {row.player_id: (row.fpts_per_game, row.player.position or "") for row in rows}


class BreakoutService:
    """Service for surfacing breakout streamer candidates."""

    @staticmethod
    @db_operation("breakout.candidates")
    def get_breakout_candidates(
        limit: int = 20,
        team_filter: str | None = None,
    ) -> BreakoutResp:
        """
        Return the morning's breakout candidates, enriched with schedule data.

        Args:
            limit: Maximum number of candidates to return (default 20, max 50)
            team_filter: Optional NBA team abbreviation to filter by (e.g. "LAL")

        Returns:
            BreakoutResp with candidates sorted by minutes gained, most first
        """
        found = reads()
        if found is None:
            return BreakoutResp(
                status=ApiStatus.SUCCESS,
                message="No breakout candidates: no live projection has been built in the last two days.",
                data=BreakoutData(as_of_date=schedule_service.get_nba_today(), candidates=[]),
            )

        nexts = _nexts(found)
        wanted = normalize_nba_abbrev(team_filter) if team_filter else None
        team = next((p.team for p in found.snapshot.players.values()
                     if p.team and normalize_nba_abbrev(p.team) == wanted), wanted) if wanted else None
        picked = breakouts.pick(found.snapshot, nexts, found.today, min(limit, MAX_CANDIDATES), team=team)
        season = _season_rows([c.player.player_id for c in picked])

        candidates = []
        for c in picked:
            abbrev = normalize_nba_abbrev(c.team)
            hurt = c.absent.player
            avg_fpts, position = season.get(c.player.player_id, (0.0, ""))
            candidates.append(
                BreakoutCandidateResp(
                    beneficiary=BreakoutBeneficiary(
                        player_id=c.player.espn_id or c.player.player_id,
                        nba_player_id=c.player.player_id,
                        name=c.player.name,
                        team=c.team,
                        position=position,
                        depth_rank=c.rank,
                        avg_min=round(c.season_minutes, 1),
                        avg_fpts=avg_fpts,
                        games_remaining=get_remaining_games(abbrev),
                        has_b2b=has_remaining_b2b(abbrev),
                    ),
                    injured_player=BreakoutInjuredPlayer(
                        player_id=hurt.player_id,
                        name=hurt.name,
                        avg_min=round(c.absent.season_minutes, 1),
                        status=_status(found.verdicts.get(hurt.player_id, ()), nexts[hurt.player_id],
                                       found.game_days.get(abbrev, ()), found.today),
                        expected_return=c.absent.return_date,
                    ),
                    signals=BreakoutSignals(
                        depth_rank=c.rank,
                        projected_min_boost=round(c.gain, 1),
                        # his games without the absent player are no longer read: the old list
                        # chose them by how he played, which made every one a good night
                        opp_min_avg=None,
                        opp_fpts_avg=None,
                        opp_game_count=0,
                        breakout_score=round(c.gain, 1),
                    ),
                )
            )

        log.info("breakout_candidates", candidates=len(candidates), as_of=found.snapshot.as_of.isoformat(),
                 team=team_filter)
        return BreakoutResp(
            status=ApiStatus.SUCCESS,
            message=f"Found {len(candidates)} breakout candidates",
            data=BreakoutData(
                as_of_date=found.snapshot.as_of,
                candidates=candidates,
            ),
        )
