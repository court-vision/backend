import math
import threading
import time
import unicodedata
from typing import Optional
from datetime import date, timedelta
from peewee import fn, Case
from schemas.player import (
    PlayerStatsResp,
    PlayerStats,
    AvgStats,
    AdvancedStatsData,
    GameLog,
    PercentileData,
    PlayerPercentilesResp,
    PlayerStatusData,
    PlayerStatusResp,
)
from core.errors import BadRequestError, NotFoundError
from services.game_context import GameContext
from core.nba_calendar import nba_date_et
from schemas.common import ApiStatus
from db.models.nba.players import Player
from db.models.nba.player_game_stats import PlayerGameStats
from db.models.nba.player_rolling_stats import PlayerRollingStats
from db.models.nba.player_advanced_stats import PlayerAdvancedStats
from db.models.nba.player_injuries import PlayerInjury
from db.base import db_operation
from core.season import previous_season
from core.settings import settings
from services.schedule_service import get_season_bounds


def _parse_window_size(window: str) -> int | None:
    """Parse a window string into a game count. Returns None for full season."""
    if window == "season":
        return None
    if window.startswith("l") and window[1:].isdigit():
        return int(window[1:])
    return None


def _normalize_name(name: str) -> str:
    """Normalize a name by removing diacritics and converting to lowercase."""
    normalized = unicodedata.normalize("NFD", name)
    ascii_name = "".join(c for c in normalized if unicodedata.category(c) != "Mn")
    return ascii_name.lower().strip()


def _compute_avg_stats(game_logs_list: list) -> AvgStats:
    """Compute average stats from a list of game log records."""
    games = len(game_logs_list)
    if games == 0:
        return AvgStats(
            avg_fpts=0, avg_points=0, avg_rebounds=0, avg_assists=0,
            avg_steals=0, avg_blocks=0, avg_turnovers=0, avg_minutes=0,
            avg_fg_pct=0, avg_fg3_pct=0, avg_ft_pct=0,
            avg_ts_pct=0, avg_efg_pct=0, avg_three_rate=0, avg_ft_rate=0,
            avg_fgm=0, avg_fga=0, avg_fg3m=0, avg_fg3a=0, avg_ftm=0, avg_fta=0,
        )

    total_fpts = sum(g.fpts for g in game_logs_list)
    total_pts = sum(g.pts for g in game_logs_list)
    total_reb = sum(g.reb for g in game_logs_list)
    total_ast = sum(g.ast for g in game_logs_list)
    total_stl = sum(g.stl for g in game_logs_list)
    total_blk = sum(g.blk for g in game_logs_list)
    total_tov = sum(g.tov for g in game_logs_list)
    total_min = sum(g.min for g in game_logs_list)
    total_fgm = sum(g.fgm for g in game_logs_list)
    total_fga = sum(g.fga for g in game_logs_list)
    total_fg3m = sum(g.fg3m for g in game_logs_list)
    total_fg3a = sum(g.fg3a for g in game_logs_list)
    total_ftm = sum(g.ftm for g in game_logs_list)
    total_fta = sum(g.fta for g in game_logs_list)

    # Basic shooting percentages
    avg_fg_pct = round((total_fgm / total_fga) * 100, 1) if total_fga > 0 else 0.0
    avg_fg3_pct = round((total_fg3m / total_fg3a) * 100, 1) if total_fg3a > 0 else 0.0
    avg_ft_pct = round((total_ftm / total_fta) * 100, 1) if total_fta > 0 else 0.0

    # Advanced shooting efficiency
    # TS% = PTS / (2 * (FGA + 0.44 * FTA))
    tsa = total_fga + 0.44 * total_fta
    avg_ts_pct = round((total_pts / (2 * tsa)) * 100, 1) if tsa > 0 else 0.0

    # EFG% = (FGM + 0.5 * 3PM) / FGA
    avg_efg_pct = round(((total_fgm + 0.5 * total_fg3m) / total_fga) * 100, 1) if total_fga > 0 else 0.0

    # 3P Rate = 3PA / FGA
    avg_three_rate = round((total_fg3a / total_fga) * 100, 1) if total_fga > 0 else 0.0

    # FT Rate = FTA / FGA
    avg_ft_rate = round((total_fta / total_fga) * 100, 1) if total_fga > 0 else 0.0

    return AvgStats(
        avg_fpts=round(total_fpts / games, 1),
        avg_points=round(total_pts / games, 1),
        avg_rebounds=round(total_reb / games, 1),
        avg_assists=round(total_ast / games, 1),
        avg_steals=round(total_stl / games, 1),
        avg_blocks=round(total_blk / games, 1),
        avg_turnovers=round(total_tov / games, 1),
        avg_minutes=round(total_min / games, 1),
        avg_fg_pct=avg_fg_pct,
        avg_fg3_pct=avg_fg3_pct,
        avg_ft_pct=avg_ft_pct,
        avg_ts_pct=avg_ts_pct,
        avg_efg_pct=avg_efg_pct,
        avg_three_rate=avg_three_rate,
        avg_ft_rate=avg_ft_rate,
        avg_fgm=round(total_fgm / games, 1),
        avg_fga=round(total_fga / games, 1),
        avg_fg3m=round(total_fg3m / games, 1),
        avg_fg3a=round(total_fg3a / games, 1),
        avg_ftm=round(total_ftm / games, 1),
        avg_fta=round(total_fta / games, 1),
    )


def _to_pct(value) -> Optional[float]:
    """Convert a decimal value (0.234) to a percentage (23.4) for API response."""
    if value is None:
        return None
    return round(float(value) * 100, 1)


def _fetch_advanced_stats(player_id: int) -> Optional[AdvancedStatsData]:
    """Fetch the latest advanced stats for a player from the pipeline table.

    The NBA API stores percentage stats as decimals (e.g., USG_PCT=0.234).
    This function converts them to human-readable percentages (23.4) for the API response.
    """
    record = PlayerAdvancedStats.get_latest_for_player(player_id)
    if not record:
        return None

    return AdvancedStatsData(
        off_rating=float(record.off_rating) if record.off_rating is not None else None,
        def_rating=float(record.def_rating) if record.def_rating is not None else None,
        net_rating=float(record.net_rating) if record.net_rating is not None else None,
        usg_pct=_to_pct(record.usg_pct),
        ast_pct=_to_pct(record.ast_pct),
        ast_to_tov=float(record.ast_to_tov) if record.ast_to_tov is not None else None,
        reb_pct=_to_pct(record.reb_pct),
        oreb_pct=_to_pct(record.oreb_pct),
        dreb_pct=_to_pct(record.dreb_pct),
        tov_pct=_to_pct(record.tov_pct),
        pace=float(record.pace) if record.pace is not None else None,
        pie=_to_pct(record.pie),
        plus_minus=float(record.plus_minus) if record.plus_minus is not None else None,
    )


def _season_opening_night():
    """Opening night of the active season, or None if the calendar isn't available."""
    try:
        return get_season_bounds().opening_night
    except Exception:
        return None


def _recent_seasons(model):
    """Where-clause: rows of the active season or the one before it (or not yet tied to a game)."""
    return (model.season >= previous_season(settings.nba_season)) | model.season.is_null()


def _season_scoped_logs(all_logs: list) -> tuple[list, Optional[str]]:
    """Game logs for the active season; last season's when the season hasn't started.

    Returns (logs, note) where note explains a fallback (None when current-season data exists).
    """
    opening = _season_opening_night()
    if opening is None:
        return all_logs, None
    current = [g for g in all_logs if g.game_date >= opening]
    if current:
        return current, None
    prev_opening = date(opening.year - 1, 8, 1)
    previous = [g for g in all_logs if prev_opening <= g.game_date < opening]
    if previous:
        return previous, f"No {settings.nba_season} games yet; showing {previous_season(settings.nba_season)}"
    return all_logs, None


# The league pool behind percentiles: one GROUP BY over every fantasy box score
# in the season scope (20.8-27.8 ms mean in production's pg_stat_statements,
# 2026-10-13). It is the same for every player and only the post-game pipeline
# changes it, so it is computed once per scope per ten-minute window and each
# call looks its player up in memory. No single-flight: concurrent misses each
# run the query, exactly as every call did before, and nobody holds a database
# permit waiting on another thread's query.
#
# Windows are fixed slices of the monotonic clock rather than ten minutes from
# each build, so anything derived from a pool knows when it expires without
# being told which pool it came from: the percentile route keys its cached
# bodies by the window and caps the client's max-age at the window's end
# (api/v1/public/players.py), so a body never outlives its pool.
PERCENTILE_POOL_WINDOW_SECONDS = 600.0
_percentile_pools: dict[tuple, tuple[int, list[dict]]] = {}
_percentile_pools_lock = threading.Lock()


def reset_percentile_pool_cache() -> None:
    """Drop the cached percentile pools: the cache kill switch does it on every request, and tests between cases."""
    with _percentile_pools_lock:
        _percentile_pools.clear()


def scaled_min_games(requested: int, max_games: int) -> int:
    """A games-played floor that scales with the season: never more than half the max, at least 1."""
    if max_games <= 0:
        return 1
    return max(1, min(requested, math.ceil(0.5 * max_games)))


def percentile_pool_window() -> tuple[int, int]:
    """The percentile pool's current window, and whole seconds left in it (at least 1)."""
    now = time.monotonic()
    window = int(now // PERCENTILE_POOL_WINDOW_SECONDS)
    left = (window + 1) * PERCENTILE_POOL_WINDOW_SECONDS - now
    return window, max(1, int(left))


def _cached_percentile_pool(compute) -> list[dict]:
    """The scoped percentile pool, from the cache when it was built in this window.

    Keyed by what picks the scope: the active season and its opening night.
    The fallback to last season's pool turns on the data (no box scores yet),
    so a fallback pool also lasts at most one window once the first ones land.
    """
    if not settings.public_read_cache_enabled:
        # The kill switch (PUBLIC_READ_CACHE_ENABLED=false) restores the
        # uncached route exactly: the aggregate on every call, so a pipeline
        # write shows at once. Anything held from before is dropped, so it
        # cannot answer later calls if caching comes back on.
        reset_percentile_pool_cache()
        return compute()
    key = (settings.nba_season, _season_opening_night())
    # Taken before the query: a pool whose query straddles a window's end is
    # filed under the earlier window and rebuilt in the next, never the reverse.
    window, _ = percentile_pool_window()
    with _percentile_pools_lock:
        hit = _percentile_pools.get(key)
    if hit is not None and hit[0] == window:
        return hit[1]
    rows = compute()
    with _percentile_pools_lock:
        _percentile_pools[key] = (window, rows)
    return rows


class PlayerService:

    @staticmethod
    @db_operation("players.stats")
    def get_player_stats(
        espn_id: Optional[int] = None,
        player_id: Optional[int] = None,
        name: Optional[str] = None,
        team: Optional[str] = None,
        window: str = "season",
    ) -> PlayerStatsResp:
        """Stats for one player. Raises BadRequestError without an identifier, NotFoundError
        (PLAYER_NOT_FOUND / PLAYER_STATS_NOT_FOUND) for an unknown player or one with no games."""
        # Step 1: Resolve player from the Player dimension table
        player = None
        if espn_id is not None:
            player = Player.get_or_none(Player.espn_id == espn_id)
        elif player_id is not None:
            player = Player.get_or_none(Player.id == player_id)
        elif name is not None:
            normalized_name = _normalize_name(name)
            # One player in play with the name, or none: never a guess between namesakes
            matches = list(
                Player.select()
                .where((fn.unaccent(Player.name_normalized) == normalized_name) & Player.in_play())
                .limit(2)
            )
            player = matches[0] if len(matches) == 1 else None
        else:
            raise BadRequestError("PLAYER_LOOKUP_REQUIRED", "Provide espn_id, player_id, or name")

        if not player:
            raise NotFoundError("PLAYER_NOT_FOUND", "Player not found")

        # Step 2: Get the player's game logs from PlayerGameStats: fantasy rows
        # of this season and last (the scope below picks one), never the
        # playoffs or the history loaded for the Ask desk (migration 0031).
        game_logs_query = (
            PlayerGameStats.select()
            .where(
                (PlayerGameStats.player_id == player.id)
                & PlayerGameStats.for_fantasy()
                & _recent_seasons(PlayerGameStats)
            )
            .order_by(PlayerGameStats.game_date.asc())
        )

        # If team filter is provided, apply it
        if team is not None:
            game_logs_query = game_logs_query.where(PlayerGameStats.team_id == team.strip().upper())

        all_logs = list(game_logs_query)

        if not all_logs:
            raise NotFoundError("PLAYER_STATS_NOT_FOUND", "No game stats found for player")

        # Season scope: player_game_stats has no season column, so slice by the
        # calendar's opening night. Before the first game of the season, fall
        # back to last season's games so the panels aren't empty.
        game_logs_list, season_note = _season_scoped_logs(all_logs)

        # Get player info from Player dimension and most recent game
        latest_game = game_logs_list[-1]
        player_name = player.name
        player_team = latest_game.team_id
        games_played = len(game_logs_list)

        # Step 3: Apply window to compute averages
        window_size = _parse_window_size(window)
        if window_size is not None:
            windowed_logs = game_logs_list[-window_size:]
        else:
            windowed_logs = game_logs_list

        window_games = len(windowed_logs)
        avg_stats = _compute_avg_stats(windowed_logs)

        # Step 4: Fetch advanced stats from pipeline
        advanced_stats = _fetch_advanced_stats(player.id)

        # Step 5: Build full game logs (always return all for charts/tables)
        fixtures = GameContext.for_rows(game_logs_list)
        game_logs = [
            GameLog(
                date=str(g.game_date),
                **fixtures.of(g),
                **fixtures.score(g),
                fpts=g.fpts,
                pts=g.pts,
                reb=g.reb,
                ast=g.ast,
                stl=g.stl,
                blk=g.blk,
                tov=g.tov,
                min=g.min,
                fgm=g.fgm,
                fga=g.fga,
                fg3m=g.fg3m,
                fg3a=g.fg3a,
                ftm=g.ftm,
                fta=g.fta,
            )
            for g in game_logs_list
        ]

        resolved_player_id = player.id

        player_stats = PlayerStats(
            id=resolved_player_id,
            name=player_name,
            team=player_team,
            games_played=games_played,
            window=window,
            window_games=window_games,
            avg_stats=avg_stats,
            advanced_stats=advanced_stats,
            game_logs=game_logs,
        )

        return PlayerStatsResp(
            status=ApiStatus.SUCCESS,
            message=season_note or "Player stats fetched successfully",
            data=player_stats
        )


    @staticmethod
    @db_operation("players.status")
    def get_player_status(player_id: int) -> PlayerStatusResp:
        today = nba_date_et()
        injury = PlayerInjury.get_current_status(player_id, as_of=today)
        if not injury:
            # Includes a player whose latest report is too old to be current.
            return PlayerStatusResp(
                status=ApiStatus.SUCCESS,
                message="No current injury report",
                data=None,
            )
        return PlayerStatusResp(
            status=ApiStatus.SUCCESS,
            message="Player status fetched successfully",
            data=PlayerStatusData(
                status=injury.status,
                injury_type=injury.injury_type,
                injury_detail=injury.injury_detail,
                expected_return=str(injury.expected_return) if injury.expected_return else None,
                report_date=str(injury.report_date),
                report_age_days=(today - injury.report_date).days,
            ),
        )

    @staticmethod
    def get_last_n_day_avg(player_id: int, days: int = 7) -> Optional[float]:
        """
        Get average fantasy points over the last N days for a player.

        Args:
            player_id: The player's NBA ID.
            days: Number of days to look back (default 7).

        Returns:
            Average fantasy points per game, or None if no games found.
        """
        if days in (7, 14, 30):
            latest_date = PlayerRollingStats.latest_fresh_date(days)
            if latest_date is None:
                return None
            record = (
                PlayerRollingStats.select()
                .where(
                    (PlayerRollingStats.player == player_id)
                    & (PlayerRollingStats.window_days == days)
                    & (PlayerRollingStats.as_of_date == latest_date)
                )
                .order_by(PlayerRollingStats.as_of_date.desc())
                .first()
            )
            return round(float(record.fpts), 1) if record else None

        # Fallback for non-standard windows
        cutoff_date = nba_date_et() - timedelta(days=days)
        games = list(
            PlayerGameStats.select().where(
                (PlayerGameStats.player_id == player_id)
                & (PlayerGameStats.game_date >= cutoff_date)
                & PlayerGameStats.for_fantasy()
            )
        )
        if not games:
            return None
        return round(sum(g.fpts for g in games) / len(games), 1)

    @staticmethod
    def get_last_n_day_avg_batch(
        espn_ids: list[int],
        days: int = 7
    ) -> dict[int, Optional[float]]:
        """Last-N-day average fantasy points under the DEFAULT weights (stored fpts)."""
        from services.player_value_service import PlayerValueService
        return PlayerValueService.rolling_avg_by_espn_id(espn_ids, days)

    @staticmethod
    def _stored_last_n_day_avg_batch(
        espn_ids: list[int],
        days: int = 7
    ) -> dict[int, Optional[float]]:
        """
        Get last N day averages for multiple players efficiently.

        Args:
            espn_ids: List of ESPN player IDs.
            days: Number of days to look back (default 7).

        Returns:
            Dict mapping espn_id to their average fantasy points (or None).
        """
        if not espn_ids:
            return {}

        if days in (7, 14, 30):
            latest_date = PlayerRollingStats.latest_fresh_date(days)
            if not latest_date:
                return {eid: None for eid in espn_ids}

            records = list(
                PlayerRollingStats.select(PlayerRollingStats, Player.espn_id)
                .join(Player)
                .where(
                    (Player.espn_id.in_(espn_ids))
                    & (PlayerRollingStats.window_days == days)
                    & (PlayerRollingStats.as_of_date == latest_date)
                )
            )
            result = {eid: None for eid in espn_ids}
            for rec in records:
                result[rec.player.espn_id] = round(float(rec.fpts), 1)
            return result

        # Fallback for non-standard windows
        cutoff_date = nba_date_et() - timedelta(days=days)
        query = (
            PlayerGameStats.select(PlayerGameStats, Player.espn_id)
            .join(Player, on=(PlayerGameStats.player_id == Player.id))
            .where(
                (Player.espn_id.in_(espn_ids)) &
                (PlayerGameStats.game_date >= cutoff_date)
                & PlayerGameStats.for_fantasy()
            )
        )
        player_games: dict[int, list] = {eid: [] for eid in espn_ids}
        for game in query:
            espn_id = game.player.espn_id
            if espn_id in player_games:
                player_games[espn_id].append(game)
        result = {}
        for espn_id in espn_ids:
            games = player_games[espn_id]
            if games:
                result[espn_id] = round(sum(g.fpts for g in games) / len(games), 1)
            else:
                result[espn_id] = None
        return result

    @staticmethod
    def get_recent_weighted_avg_batch(
        espn_ids: list[int],
        days: int = 14,
        half_life: int = 7
    ) -> dict[int, Optional[float]]:
        """
        Get exponentially decay-weighted recent FPTS averages for multiple players.

        More recent games are weighted higher than older ones. A game played
        `half_life` days ago receives half the weight of a game played today.

        Args:
            espn_ids: List of ESPN player IDs.
            days: Lookback window in days (default 14).
            half_life: Decay half-life in days (default 7 — week-old game = 0.5x weight).

        Returns:
            Dict mapping espn_id to weighted average FPTS (or None if no recent games).
        """
        if not espn_ids:
            return {}

        today = nba_date_et()
        cutoff_date = today - timedelta(days=days)
        decay_rate = math.log(2) / half_life

        query = (
            PlayerGameStats.select(PlayerGameStats, Player.espn_id)
            .join(Player, on=(PlayerGameStats.player_id == Player.id))
            .where(
                (Player.espn_id.in_(espn_ids)) &
                (PlayerGameStats.game_date >= cutoff_date)
                & PlayerGameStats.for_fantasy()
            )
        )

        player_games: dict[int, list] = {eid: [] for eid in espn_ids}
        for game in query:
            espn_id = game.player.espn_id
            if espn_id in player_games:
                player_games[espn_id].append(game)

        result = {}
        for espn_id in espn_ids:
            games = player_games[espn_id]
            if not games:
                result[espn_id] = None
                continue
            weighted_sum = 0.0
            weight_total = 0.0
            for g in games:
                days_ago = (today - g.game_date).days
                weight = math.exp(-decay_rate * days_ago)
                weighted_sum += g.fpts * weight
                weight_total += weight
            result[espn_id] = round(weighted_sum / weight_total, 1) if weight_total > 0 else None

        return result

    @staticmethod
    def get_last_n_day_avg_batch_by_name(
        players: list[tuple[str, str]],
        days: int = 7
    ) -> dict[str, float | None]:
        """Last-N-day average fantasy points by name under the DEFAULT weights (stored fpts)."""
        from services.player_value_service import PlayerValueService
        return PlayerValueService.rolling_avg_by_name(players, days)

    @staticmethod
    def _stored_last_n_day_avg_batch_by_name(
        players: list[tuple[str, str]],
        days: int = 7
    ) -> dict[str, float | None]:
        """
        Get last N day averages for multiple players by name (for Yahoo).

        Args:
            players: List of (name, team) tuples.
            days: Number of days to look back (default 7).

        Returns:
            Dict mapping normalized_name to their average fantasy points (or None).
        """
        if not players:
            return {}

        # Build normalized name → team mapping
        name_team_map = {}
        normalized_names = []
        for name, team in players:
            normalized = _normalize_name(name)
            name_team_map[normalized] = team
            normalized_names.append(normalized)

        if days in (7, 14, 30):
            latest_date = PlayerRollingStats.latest_fresh_date(days)
            if not latest_date:
                return {name: None for name in normalized_names}

            records = list(
                PlayerRollingStats.select(PlayerRollingStats, Player)
                .join(Player)
                .where(
                    (Player.name_normalized.in_(normalized_names))
                    & (PlayerRollingStats.window_days == days)
                    & (PlayerRollingStats.as_of_date == latest_date)
                )
            )
            result = {name: None for name in normalized_names}
            for rec in records:
                name_norm = rec.player.name_normalized
                expected_team = name_team_map.get(name_norm)
                # Team-match for same-name disambiguation
                if expected_team is None or rec.team_id == expected_team:
                    result[name_norm] = round(float(rec.fpts), 1)
            return result

        # Fallback for non-standard windows
        cutoff_date = nba_date_et() - timedelta(days=days)
        query = (
            PlayerGameStats.select(PlayerGameStats, Player.name_normalized)
            .join(Player, on=(PlayerGameStats.player_id == Player.id))
            .where(
                (Player.name_normalized.in_(normalized_names)) &
                (PlayerGameStats.game_date >= cutoff_date)
                & PlayerGameStats.for_fantasy()
            )
        )
        player_games: dict[str, list] = {name: [] for name in normalized_names}
        for game in query:
            game_name_norm = game.player.name_normalized
            expected_team = name_team_map.get(game_name_norm)
            if expected_team and game.team_id == expected_team:
                if game_name_norm in player_games:
                    player_games[game_name_norm].append(game)
        result = {}
        for name in normalized_names:
            games = player_games[name]
            if games:
                result[name] = round(sum(g.fpts for g in games) / len(games), 1)
            else:
                result[name] = None
        return result

    @staticmethod
    @db_operation("players.percentiles")
    def get_player_percentiles(player_id: int, min_games: int = 20) -> PlayerPercentilesResp:
        # Verify player exists
        player = Player.get_or_none(Player.id == player_id)
        if not player:
            raise NotFoundError("PLAYER_NOT_FOUND", "Player not found")

        # Get per-player season averages for all qualifying players
        stat_fields = {
            "avg_fpts": fn.AVG(PlayerGameStats.fpts),
            "avg_points": fn.AVG(PlayerGameStats.pts),
            "avg_rebounds": fn.AVG(PlayerGameStats.reb),
            "avg_assists": fn.AVG(PlayerGameStats.ast),
            "avg_steals": fn.AVG(PlayerGameStats.stl),
            "avg_blocks": fn.AVG(PlayerGameStats.blk),
            "avg_turnovers": fn.AVG(PlayerGameStats.tov),
            "avg_minutes": fn.AVG(PlayerGameStats.min),
            "avg_fg3m": fn.AVG(PlayerGameStats.fg3m),
            "avg_fg_pct": Case(
                None,
                [(fn.SUM(PlayerGameStats.fga) > 0,
                  fn.SUM(PlayerGameStats.fgm) * 100.0 / fn.SUM(PlayerGameStats.fga))],
                0.0,
            ),
            "avg_fg3_pct": Case(
                None,
                [(fn.SUM(PlayerGameStats.fg3a) > 0,
                  fn.SUM(PlayerGameStats.fg3m) * 100.0 / fn.SUM(PlayerGameStats.fg3a))],
                0.0,
            ),
            "avg_ft_pct": Case(
                None,
                [(fn.SUM(PlayerGameStats.fta) > 0,
                  fn.SUM(PlayerGameStats.ftm) * 100.0 / fn.SUM(PlayerGameStats.fta))],
                0.0,
            ),
        }

        def _pool(start, end):
            q = PlayerGameStats.select(
                PlayerGameStats.player_id,
                fn.COUNT(PlayerGameStats.id).alias("games"),
                *[expr.alias(name) for name, expr in stat_fields.items()],
            ).where(PlayerGameStats.for_fantasy() & _recent_seasons(PlayerGameStats))
            if start is not None:
                q = q.where(PlayerGameStats.game_date >= start)
            if end is not None:
                q = q.where(PlayerGameStats.game_date < end)
            # Converted once here, where the comparisons below used to convert
            # every value on every call: same floats, same ints, same results.
            return [
                {"player": r["player"], "games": int(r["games"]),
                 **{name: float(r[name]) for name in stat_fields}}
                for r in q.group_by(PlayerGameStats.player_id).dicts()
            ]

        def _scoped_pool():
            # Season-scoped pool (career-to-date otherwise); before opening night use last season.
            opening = _season_opening_night()
            rows = _pool(opening, None)
            if not rows and opening is not None:
                rows = _pool(date(opening.year - 1, 8, 1), opening)
            return rows

        all_players = _cached_percentile_pool(_scoped_pool)
        if not all_players:
            # An empty pool is an empty state (pre-season), not a failure
            return PlayerPercentilesResp(status=ApiStatus.SUCCESS, message="No qualifying players yet — percentiles start after opening night", data=None)

        # The floor scales with how far into the season we are (half the max GP, at most min_games)
        min_games = scaled_min_games(min_games, max(r["games"] for r in all_players))
        all_players = [r for r in all_players if r["games"] >= min_games]
        if not all_players:
            # An empty pool is an empty state (pre-season), not a failure
            return PlayerPercentilesResp(status=ApiStatus.SUCCESS, message="No qualifying players yet — percentiles start after opening night", data=None)

        # Find target player's row
        target_row = None
        for row in all_players:
            if row["player"] == player_id:
                target_row = row
                break

        if target_row is None:
            return PlayerPercentilesResp(status=ApiStatus.SUCCESS, message=f"Player does not meet minimum games threshold ({min_games})", data=None)

        # Compute percentile for each stat
        # Percentile = (number of players with lower average / total players) * 100
        total = len(all_players)
        invert_stats = {"avg_turnovers"}  # lower is better

        percentiles = {}
        for stat_name in stat_fields:
            target_val = target_row[stat_name]
            if stat_name in invert_stats:
                # For turnovers, fewer is better, so count players with HIGHER avg
                lower_count = sum(1 for r in all_players if r[stat_name] > target_val)
            else:
                lower_count = sum(1 for r in all_players if r[stat_name] < target_val)
            percentiles[stat_name] = round((lower_count / total) * 100)

        return PlayerPercentilesResp(
            status=ApiStatus.SUCCESS,
            message="Percentiles calculated successfully",
            data=PercentileData(**percentiles),
        )
