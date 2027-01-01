"""
Service for ownership trend operations.
"""

from datetime import date, datetime, timedelta, timezone
from typing import Optional

from cv_core.logging import get_logger
from cv_core.season import previous_season
from core.settings import settings
from cv_core.db.models.nba.players import Player
from cv_core.db.models.nba.player_ownership import PlayerOwnership
from cv_core.db.models.nba.player_season_stats import PlayerSeasonStats
from cv_core.db.models.nba.player_game_stats import PlayerGameStats
from db.base import DB_RUNTIME_ERRORS, db_operation
from schemas.common import ApiStatus
from schemas.ownership import (
    OwnershipTrendingResp,
    OwnershipTrendingData,
    TrendingPlayer,
)
from schemas.player import OwnershipDay, PlayerOwnershipData, PlayerOwnershipResp
from services.sports.basketball_totals import season_opening_night, season_start


# How far before the baseline snapshot a player's own reading may come from
# when that snapshot is missing him.
BASELINE_FILL_DAYS = 7


def _baseline_fill(player_ids: list[int], baseline_date) -> dict[int, float]:
    """Each player's newest reading in the week before `baseline_date`.

    A snapshot can be partial: the run for 2026-11-14 matched 594 of the usual
    ~620 players, and the 7-day lists then compared Donovan Mitchell's 99.9%
    against nothing. Those players have readings the day before, which is the
    same stand-in the snapshot lookup already uses when a whole night is missing.
    A player with no reading in that week stays out of the result (unknown).
    """
    if not player_ids:
        return {}
    rows = (
        PlayerOwnership.select(PlayerOwnership.player, PlayerOwnership.rost_pct)
        .where(
            PlayerOwnership.player.in_(player_ids)
            & (PlayerOwnership.snapshot_date < baseline_date)
            & (PlayerOwnership.snapshot_date >= baseline_date - timedelta(days=BASELINE_FILL_DAYS))
        )
        .distinct([PlayerOwnership.player])
        .order_by(PlayerOwnership.player, PlayerOwnership.snapshot_date.desc())
    )
    return {row.player_id: float(row.rost_pct) for row in rows}


def newest_snapshot_date():
    """The newest ownership snapshot that exists (the pipeline lands overnight; see `get_trending`)."""
    return (
        PlayerOwnership.select(PlayerOwnership.snapshot_date)
        .order_by(PlayerOwnership.snapshot_date.desc())
        .limit(1)
        .scalar()
    )


def roster_pcts(player_ids: list[int], days: int = 7) -> tuple[Optional[date], dict[int, tuple[float, Optional[float]]]]:
    """ESPN's roster % for these players on the newest snapshot, and each one's change over the
    `days` before it, by the same rules as `get_trending`: the baseline is the newest snapshot at
    or before the window's start, a player it lacks falls back to his own reading in the week
    before (`_baseline_fill`), and a player with no baseline has no change (unknown, not 0).

    Returns (the snapshot's date, {player_id: (roster %, change in points or None)}). A player
    the newest snapshot lacks (outside the few hundred ESPN reports) is left out. Sync: call
    through run_db."""
    ids = sorted({int(p) for p in player_ids if p})
    current_date = newest_snapshot_date()
    if not ids or current_date is None:
        return current_date, {}
    now = {
        row.player_id: float(row.rost_pct)
        for row in PlayerOwnership.select(PlayerOwnership.player, PlayerOwnership.rost_pct).where(
            (PlayerOwnership.snapshot_date == current_date) & PlayerOwnership.player.in_(ids)
        )
    }
    past_date = (
        PlayerOwnership.select(PlayerOwnership.snapshot_date)
        .where(PlayerOwnership.snapshot_date <= current_date - timedelta(days=days))
        .order_by(PlayerOwnership.snapshot_date.desc())
        .limit(1)
        .scalar()
    )
    past: dict[int, float] = {}
    if past_date is not None and now:
        past = {
            row.player_id: float(row.rost_pct)
            for row in PlayerOwnership.select(PlayerOwnership.player, PlayerOwnership.rost_pct).where(
                (PlayerOwnership.snapshot_date == past_date) & PlayerOwnership.player.in_(list(now))
            )
        }
        past.update(_baseline_fill([pid for pid in now if pid not in past], past_date))
    return current_date, {
        pid: (round(pct, 1), round(pct - past[pid], 1) if pid in past else None)
        for pid, pct in now.items()
    }


class OwnershipService:
    """Service for retrieving ownership trends."""

    @staticmethod
    @db_operation("ownership.trending")
    def get_trending(
        days: int = 7,
        min_change: float = 3.0,
        min_ownership: float = 3.0,
        sort_by: str = "velocity",
        direction: str = "both",
        limit: int = 20,
    ) -> OwnershipTrendingResp:
        """
        Get players with trending ownership using velocity-based ranking.

        Velocity measures relative change: (current - past) / past * 100
        This surfaces breakout players better than absolute change alone.
        Example: 5% -> 15% = +200% velocity (breakout) vs 60% -> 65% = +8% (meh)

        Args:
            days: Lookback period in days
            min_change: Minimum ownership change in percentage points
            min_ownership: Minimum current ownership % to filter noise (default 3%)
            sort_by: 'velocity' (relative change) or 'change' (absolute change)
            direction: 'up', 'down', or 'both'
            limit: Maximum players per direction

        Returns:
            OwnershipTrendingResp with trending players sorted by velocity
        """
        log = get_logger()

        try:
            # "Current" is the newest snapshot that exists, full stop -- not a
            # computed date. The pipeline stamps snapshot_date on the game-date
            # rule and lands overnight (~1-4 AM ET), so any wall-clock formula
            # here has a window where it is wrong: the old Central-calendar
            # read pointed at a not-yet-written row until the pipeline landed,
            # and a game-date read (nba_date_et() - 1) stays a day behind from
            # the moment it lands until 6 AM ET. Selecting the max, the way the
            # past-date lookup below already handles gaps, is right at every
            # hour and survives a night the pipeline misses entirely.
            current_date = (
                PlayerOwnership.select(PlayerOwnership.snapshot_date)
                .order_by(PlayerOwnership.snapshot_date.desc())
                .limit(1)
                .scalar()
            )
            if current_date is None:
                return OwnershipTrendingResp(
                    status=ApiStatus.SUCCESS,
                    message="No ownership snapshots yet",
                    data=OwnershipTrendingData(
                        days=days,
                        min_ownership=min_ownership,
                        sort_by=sort_by,
                    ),
                )
            # The lookback is measured from the snapshot we are actually
            # serving, so the window stays `days` long even while a wall-clock
            # anchor would disagree with it.
            past_date = current_date - timedelta(days=days)

            # Get current and past ownership data
            current_data = {
                row.player_id: float(row.rost_pct)
                for row in PlayerOwnership.select().where(
                    PlayerOwnership.snapshot_date == current_date
                )
            }
            # Find the closest available snapshot at or before past_date to handle
            # gaps where the pipeline didn't run on the exact target date
            actual_past_date = (
                PlayerOwnership.select(PlayerOwnership.snapshot_date)
                .where(PlayerOwnership.snapshot_date <= past_date)
                .order_by(PlayerOwnership.snapshot_date.desc())
                .limit(1)
                .scalar()
            )
            past_data = {}
            if actual_past_date:
                past_data = {
                    row.player_id: float(row.rost_pct)
                    for row in PlayerOwnership.select().where(
                        PlayerOwnership.snapshot_date == actual_past_date
                    )
                }
                past_data.update(
                    _baseline_fill(
                        [pid for pid in current_data if pid not in past_data],
                        actual_past_date,
                    )
                )

            # Calculate changes with velocity
            changes = []
            for player_id in current_data:
                current = current_data[player_id]
                past = past_data.get(player_id)
                if past is None:
                    # No reading to compare against. That is unknown, not 0%:
                    # reading it as 0 ranked a 99.9%-owned star as the week's
                    # top add. A list ranked by change has no place for him.
                    continue
                change = current - past

                # Apply minimum ownership filter to reduce noise from deep roster players
                if current < min_ownership and past < min_ownership:
                    continue

                # Calculate velocity (relative change as percentage)
                # For rising: use past as baseline (how much did they grow from baseline)
                # For falling: use current as baseline (how much did they shrink to)
                if change > 0:
                    # Rising: velocity = how much they grew relative to starting point
                    velocity = (change / past * 100) if past > 0 else 100.0
                else:
                    # Falling: velocity = how much they shrank relative to peak
                    velocity = (change / past * 100) if past > 0 else -100.0

                if abs(change) >= min_change:
                    changes.append({
                        "player_id": player_id,
                        "current": current,
                        "past": past,
                        "change": change,
                        "velocity": velocity,
                    })

            # Get player info for trending players
            player_ids = [c["player_id"] for c in changes]
            player_info = {
                p.id: p for p in Player.select().where(Player.id.in_(player_ids))
            }

            # Get team info from latest season stats, falling back to most recent game
            team_info = {}
            if player_ids:
                latest_date = (
                    PlayerSeasonStats.select(PlayerSeasonStats.as_of_date)
                    .order_by(PlayerSeasonStats.as_of_date.desc())
                    .limit(1)
                    .scalar()
                )
                if latest_date:
                    for stats in (
                        PlayerSeasonStats.select()
                        .where(
                            (PlayerSeasonStats.player_id.in_(player_ids))
                            & (PlayerSeasonStats.as_of_date == latest_date)
                        )
                    ):
                        if stats.team_id:
                            team_info[stats.player_id] = stats.team_id

                # Fill missing teams from most recent game stats
                missing_ids = [pid for pid in player_ids if pid not in team_info]
                if missing_ids:
                    for pid in missing_ids:
                        latest_game = (
                            PlayerGameStats.select(PlayerGameStats.team)
                            .where(
                                (PlayerGameStats.player_id == pid)
                                & (PlayerGameStats.team.is_null(False))
                                # Not a team from his history (migration 0031)
                                & (
                                    (PlayerGameStats.season >= previous_season(settings.nba_season))
                                    | PlayerGameStats.season.is_null()
                                )
                            )
                            .order_by(PlayerGameStats.game_date.desc())
                            .first()
                        )
                        if latest_game and latest_game.team_id:
                            team_info[pid] = latest_game.team_id

            # Build trending lists
            trending_up = []
            trending_down = []

            for c in changes:
                player = player_info.get(c["player_id"])
                if not player:
                    continue

                trending_player = TrendingPlayer(
                    player_id=c["player_id"],
                    player_name=player.name,
                    team=team_info.get(c["player_id"]),
                    current_ownership=round(c["current"], 1),
                    previous_ownership=round(c["past"], 1),
                    change=round(c["change"], 1),
                    velocity=round(c["velocity"], 1),
                )

                if c["change"] > 0:
                    trending_up.append(trending_player)
                else:
                    trending_down.append(trending_player)

            # Sort by velocity (default) or absolute change
            sort_key = "velocity" if sort_by == "velocity" else "change"
            trending_up.sort(key=lambda x: getattr(x, sort_key), reverse=True)
            trending_down.sort(key=lambda x: getattr(x, sort_key))

            trending_up = trending_up[:limit]
            trending_down = trending_down[:limit]

            # Filter by direction
            if direction == "up":
                trending_down = []
            elif direction == "down":
                trending_up = []

            return OwnershipTrendingResp(
                status=ApiStatus.SUCCESS,
                message=f"Trending players over {days} days (sorted by {sort_by})",
                data=OwnershipTrendingData(
                    days=days,
                    min_ownership=min_ownership,
                    sort_by=sort_by,
                    trending_up=trending_up,
                    trending_down=trending_down,
                ),
            )

        except DB_RUNTIME_ERRORS:
            raise
        except Exception as e:
            log.error("ownership_trending_error", error=str(e))
            return OwnershipTrendingResp(
                status=ApiStatus.ERROR,
                message="Failed to fetch trending players",
                data=None,
            )

    @staticmethod
    @db_operation("ownership.player_history")
    def get_player_ownership(player_id: int, days: int = 14) -> PlayerOwnershipResp:
        """
        Get current ownership percentage for a player, and his readings of this season.

        Args:
            player_id: NBA player ID
            days: Lookback window in days to find previous snapshot. The history doesn't go by it

        Returns:
            PlayerOwnershipResp with current and previous ownership data and the season's history
        """
        log = get_logger()
        try:
            window_start = datetime.now(timezone.utc).date() - timedelta(days=days)
            opening = season_opening_night() or season_start(settings.nba_season)
            # One read for both. Early in the season the window starts before opening night.
            rows = list(
                PlayerOwnership.select(PlayerOwnership.snapshot_date, PlayerOwnership.rost_pct)
                .where(
                    (PlayerOwnership.player_id == player_id)
                    & (PlayerOwnership.snapshot_date >= min(window_start, opening))
                )
                .order_by(PlayerOwnership.snapshot_date.asc())
            )
            trend = [row for row in rows if row.snapshot_date >= window_start]
            if not trend:
                return PlayerOwnershipResp(
                    status=ApiStatus.SUCCESS,
                    message="No ownership data found",
                    data=None,
                )

            latest = trend[-1]
            current_ownership = round(float(latest.rost_pct), 1)
            snapshot_date = str(latest.snapshot_date)

            prev_ownership = None
            change = None
            if len(trend) > 1:
                prev = trend[0]
                prev_ownership = round(float(prev.rost_pct), 1)
                change = round(current_ownership - prev_ownership, 1)

            return PlayerOwnershipResp(
                status=ApiStatus.SUCCESS,
                message="Player ownership fetched successfully",
                data=PlayerOwnershipData(
                    current_ownership=current_ownership,
                    prev_ownership=prev_ownership,
                    change=change,
                    snapshot_date=snapshot_date,
                    history=[
                        OwnershipDay(day=row.snapshot_date, pct=round(float(row.rost_pct), 1))
                        for row in rows if row.snapshot_date >= opening
                    ],
                ),
            )

        except DB_RUNTIME_ERRORS:
            raise
        except Exception as e:
            log.error("get_player_ownership_error", error=str(e), player_id=player_id)
            return PlayerOwnershipResp(
                status=ApiStatus.ERROR,
                message="Internal server error",
                data=None,
            )
