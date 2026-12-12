"""
Breakout Streamer Service

Who is expected to gain minutes while a regular is out (`services.breakouts`):
the players expected to play, on a team with a prominent regular out, whose
minutes in their next game are above their season's. The Week desk's Breakouts
view, the public Analytics route and Dime's injury beneficiaries tool all read
this one function.

Each player's next game (the chance he plays it and his minutes in it) is the
pricing engine's when it answers (one `lines` call for the league, kept a
minute), so the list moves as soon as the engine has rerun on a verdict, and
carries the engine's split of his minutes by absent teammate once it serves
one. When the engine is not set up, slow, down or on an older morning, the
morning's stored snapshot is read instead, as the live prices read it
(`live_price_service.reads`): the same numbers until the engine reruns during
the day. Either way an out standing on his next game caps it at nothing
(`live_price_service.out_caps`, the same rule the prices follow), so a player
ruled out since the morning leaves the list, and counts as absent, within a
minute. Every other status is in the engine's chance itself (pricing step 8b).

Until 2026-12 it read nba.breakout_candidates, which the data platform's
breakout detection still writes; nothing here reads that table any more.
"""

from datetime import date, timedelta
from typing import Any, Mapping, Optional

import httpx
from cv_core.availability import chance_cap, verdict_game

from core.logging import get_logger
from core.settings import settings
from core.sync_cache import SyncTTLCache
from db.base import db_operation
from db.models.nba import PlayerSeasonStats
from schemas.breakout import (
    BreakoutData,
    BreakoutResp,
    BreakoutCandidateResp,
    BreakoutBeneficiary,
    BreakoutInjuredPlayer,
    BreakoutSignals,
)
from schemas.common import ApiStatus
from services import breakouts, engine_client, live_price_service, optimizer_client, schedule_service
from services.schedule_service import (
    get_remaining_games,
    has_remaining_b2b,
)
from utils.espn_helpers import normalize_nba_abbrev

log = get_logger("breakouts")

MAX_CANDIDATES = 50
# How far ahead the engine is asked for a next game (the All-Star break is the longest gap)
ENGINE_REACH_DAYS = 10
# A list is read on a click, so the engine gets far less time than its shadow's 10 s
ENGINE_TIMEOUT = httpx.Timeout(2.0, connect=0.5)
# The engine's answer, or its failure, kept this long per process: every open of the list
# within it reads the same nights, and a slow engine is waited on once, not on every open.
# A rerun the prices have picked up ends the wait early (`_engine_nights`)
ENGINE_TTL_SECONDS = 60.0
_ENGINE = SyncTTLCache("breakout_engine_nights", ttl_seconds=ENGINE_TTL_SECONDS, max_entries=4)


def _ask_engine(reads: live_price_service.LiveReads) -> Optional[dict[int, Mapping[str, Any]]]:
    """Each snapshot player's next night as the pricing engine has it now, by NBA id, or None
    when the snapshot should be read instead: the engine is not set up, did not answer in
    time, or answers from a morning before the snapshot's."""
    if not optimizer_client.enabled():
        return None
    ids = sorted(pid for pid, p in reads.snapshot.players.items() if p.team)
    payload = {"players": ids, "start": reads.today.isoformat(),
               "end": (reads.today + timedelta(days=ENGINE_REACH_DAYS)).isoformat(),
               # the split of each night's minutes by absent teammate (the engine's step 4a);
               # an engine that does not know the field leaves it out
               "owed": True}
    try:
        answer = optimizer_client.post(engine_client.LINES_PATH, payload, ENGINE_TIMEOUT)
        state = answer.get("state") or {}
        as_of = date.fromisoformat(str(state.get("as_of")))
        out: dict[int, Mapping[str, Any]] = {}
        for row in answer.get("players") or []:
            nights = row.get("nights")
            if row.get("absent") or not nights:
                continue
            out[int(row["player_id"])] = nights[0]
    except Exception as exc:
        log.warning("breakout_engine_unavailable", error=type(exc).__name__, detail=str(exc)[:200])
        return None
    if as_of < reads.snapshot.as_of:
        log.info("breakout_engine_behind", engine_as_of=as_of.isoformat(), as_of=reads.snapshot.as_of.isoformat())
        return None
    # `basis` says whether the engine has rerun since the morning ("rerun") or not ("morning")
    log.info("breakout_engine_read", players=len(out), engine_version=state.get("version"),
             basis=state.get("basis"), as_of=as_of.isoformat())
    return out


def _engine_nights(reads: live_price_service.LiveReads) -> Optional[dict[int, Mapping[str, Any]]]:
    # `engine_version` is the engine state the prices read (None on a morning they read the
    # stored rows): a rerun moves it, so the list asks again with the prices and does not wait
    # out the minute behind them
    key = (reads.today, reads.snapshot.as_of, reads.snapshot.run_id, reads.snapshot.engine_version)
    return _ENGINE.get_or_build(key, lambda: _ask_engine(reads))


def _engine_next(night: Mapping[str, Any], caps: Mapping[date, float]) -> Optional[breakouts.Next]:
    """A night of the engine's answer as a `Next`, under the backend's verdict caps; None when
    it cannot be read (the snapshot's then stands for him)."""
    try:
        day = date.fromisoformat(str(night["date"]))
        chance, minutes = float(night["chance"]), float(night["minutes"])
        owed = tuple((int(o["player_id"]), float(o["minutes"])) for o in night.get("owed") or ())
    except (KeyError, TypeError, ValueError):
        return None
    if not (0.0 <= chance <= 1.0) or not minutes >= 0.0:
        return None
    return breakouts.Next(day=day, chance=min(chance, caps.get(day, 1.0)), minutes=minutes, owed=owed)


def _nexts(reads: live_price_service.LiveReads) -> tuple[dict[int, breakouts.Next], str]:
    """Every snapshot player's next game under the verdicts standing on it, and where it was
    read from ("engine" or "snapshot"). A player whose engine night is missing, unreadable or
    on another date than his team's next game here keeps his snapshot night."""
    engine = _engine_nights(reads)
    out: dict[int, breakouts.Next] = {}
    for pid, player in reads.snapshot.players.items():
        if not player.team:
            continue
        days = reads.game_days.get(normalize_nba_abbrev(player.team), ())
        caps = live_price_service.out_caps(reads.verdicts.get(pid, ()), days, reads.today)
        night = engine.get(pid) if engine is not None else None
        found = _engine_next(night, caps) if night is not None else None
        # The engine's night stands only when it is the game this schedule says is next: the
        # verdict caps are read off these game days, so a night on another date would go uncapped
        if found is not None and (not days or found.day != days[0]):
            found = None
        out[pid] = found or breakouts.next_game(player, days, reads.today, caps)
    return out, "engine" if engine is not None else "snapshot"


def clear_cache() -> None:
    _ENGINE.clear()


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
        reads = live_price_service.reads()
        if reads is None:
            return BreakoutResp(
                status=ApiStatus.SUCCESS,
                message="No breakout candidates: no live projection has been built in the last two days.",
                data=BreakoutData(as_of_date=schedule_service.get_nba_today(), candidates=[]),
            )

        nexts, source = _nexts(reads)
        wanted = normalize_nba_abbrev(team_filter) if team_filter else None
        team = next((p.team for p in reads.snapshot.players.values()
                     if p.team and normalize_nba_abbrev(p.team) == wanted), wanted) if wanted else None
        picked = breakouts.pick(reads.snapshot, nexts, reads.today, min(limit, MAX_CANDIDATES), team=team)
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
                        status=_status(reads.verdicts.get(hurt.player_id, ()), nexts[hurt.player_id],
                                       reads.game_days.get(abbrev, ()), reads.today),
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

        log.info("breakout_candidates", source=source, candidates=len(candidates), as_of=reads.snapshot.as_of.isoformat(),
                 team=team_filter)
        return BreakoutResp(
            status=ApiStatus.SUCCESS,
            message=f"Found {len(candidates)} breakout candidates",
            data=BreakoutData(
                as_of_date=reads.snapshot.as_of,
                candidates=candidates,
            ),
        )
