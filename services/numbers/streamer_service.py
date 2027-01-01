from typing import TYPE_CHECKING, Optional
from datetime import date, timedelta

from schemas.streamer import (
    StreamerResp,
    StreamerData,
    StreamerPlayerResp,
    StreamerMode
)
from cv_core.errors import BadRequestError
from schemas.common import ApiStatus, LeagueInfo
from services.leagues.providers import get_provider_adapter
from services.scoring.player_value_service import PlayerValueService
from db.base import run_db
from services.scoring.limits import most_of
from services.sports import BASKETBALL, facts_of
from cv_core.season_calendar import back_to_back_pairs

if TYPE_CHECKING:
    from schemas.lineup_editor import LineupState
    from services.leagues.league_reader import LeagueNow


class StreamerService:
    """Service for finding and ranking streaming candidates."""

    @staticmethod
    def _stored_values(league_info, team_id, free_agents, avg_days, adapter):
        """The league's scoring and our values for the pool, keyed the way the provider keys
        players (`adapter.player_value_key`): ESPN id, or normalized name for Yahoo. A category
        league's values are None here: the features service scores its pool (`_values`), and no
        database thread waits on that."""
        scoring = PlayerValueService.scoring_for(league_info, team_id)
        if facts_of(league_info) is not BASKETBALL:
            return scoring, {}          # no averages of our own
        if scoring.is_categories:
            return scoring, None
        return scoring, PlayerValueService.avg_points_for(
            scoring, **adapter.player_value_keys(free_agents), days=avg_days
        )

    @staticmethod
    async def _values(league_info, team_id, free_agents, avg_days, adapter):
        """What `avg_points_last_n` measures for this league, and each free agent's: fantasy points
        under its weights, or the category value of the rolling pool, scored by the features
        service since Rust plan step 5c (`PlayerValueService.category_values_for`)."""
        scoring, values = await run_db(
            "streamers.values", StreamerService._stored_values,
            league_info, team_id, free_agents, avg_days, adapter,
        )
        if values is None:
            values = await PlayerValueService.category_values_for(
                scoring, **adapter.player_value_keys(free_agents), days=avg_days, caller="streamers"
            )
        return PlayerValueService.value_kind_for(scoring), values

    @staticmethod
    async def _limited_board(league_info, team_id, league_now) -> "Optional[LineupState]":
        """The team's own board, read only where the league limits a stat: a pickup's starts are worth what
        they add to the team's own."""
        from services.leagues.league_service import LeagueService
        from services.leagues.lineup_read_service import LineupReadService

        sport = facts_of(league_info).sport
        if team_id is None or not sport.player_kinds:
            return None
        league = await run_db("streamers.league", LeagueService.get_league_for_league_info, league_info)
        if league is None or most_of(league.raw_settings, sport) is None:
            return None
        return await LineupReadService.read(team_id, league_info, with_values=False, league_now=league_now)

    @staticmethod
    def _get_daily_b2b_metrics(game_days: list[int], pickup_day: int) -> tuple[bool, int]:
        """
        In daily mode, only count B2Bs that include the pickup day itself.

        Example:
        - pickup_day=0 with games [0, 3, 4] => no daily-relevant B2B
        - pickup_day=0 with games [0, 1, 4] => daily-relevant B2B
        """
        has_pickup_day_b2b = pickup_day in game_days and (pickup_day + 1) in game_days
        return has_pickup_day_b2b, (2 if has_pickup_day_b2b else 0)

    @staticmethod
    async def find_streamers(
        league_info: LeagueInfo,
        fa_count: int = 300,
        exclude_injured: bool = True,
        b2b_only: bool = False,
        mode: StreamerMode = StreamerMode.WEEK,
        target_day: Optional[int] = None,
        avg_days: int = 7,
        team_id: Optional[int] = None,
        league_now: Optional["LeagueNow"] = None,
    ) -> StreamerResp:
        """
        Find and rank the best streaming candidates from free agents. The order and each
        `streamer_score` are the pricing engine's (`stream_rank.rank`): what one pickup is
        expected to score.

        Supports two modes:
        - week: Rank by what one pickup adds over the rest of the week.
        - daily: Rank by what one pickup adds from the target day.
                 Only returns players with a game on the target day.
                 B2B only applies when target day and next day are both games.

        Args:
            league_info: ESPN/Yahoo league credentials and team info.
            fa_count: Number of free agents to fetch (default 50).
            exclude_injured: Whether to exclude injured players (default True).
            b2b_only: Only show B2B players (week: any remaining B2B, daily: target day + next day).
            mode: Scoring mode - 'week' or 'daily'.
            target_day: Day index for daily mode (0-indexed). If None, uses current day.
            avg_days: Number of days for rolling average calculation (default 7).
            league_now: The league from our own copy (services/leagues/league_reader.py): its free agents, not ESPN's.

        Returns:
            StreamerResp with ranked list of streaming candidates; SUCCESS with data=None
            when there is no matchup on the calendar (offseason / All-Star break). Before
            opening night the picks are for week 1 (`upcoming=True`).

        Raises:
            BadRequestError (TARGET_DAY_OUT_OF_RANGE / LEAGUE_VALIDATION_FAILED), the provider
            services' typed AppErrors, and ServiceUnavailableError (PRICING_UNAVAILABLE) when the
            pricing engine can't answer.
        """
        # The week we are picking for: the current matchup, or week 1 before opening night
        facts = facts_of(league_info)
        today = facts.today()
        matchup = facts.streaming_week()
        if not matchup:
            # An empty state, not a failure (offseason / All-Star break): 200 with data: null
            return StreamerResp(
                status=ApiStatus.SUCCESS,
                message="No matchup on the calendar — streaming picks return with the new season",
                data=None
            )

        matchup_number = matchup["matchup_number"]
        game_span = matchup["game_span"]
        start_date = matchup["start_date"]
        end_date = matchup["end_date"]
        current_day_index = matchup["current_day_index"]
        upcoming = bool(matchup.get("upcoming", False))

        # Determine effective date based on mode
        if mode == StreamerMode.DAILY and target_day is not None:
            # Validate target_day is within matchup bounds
            if target_day >= game_span:
                raise BadRequestError(
                    "TARGET_DAY_OUT_OF_RANGE",
                    f"Day {target_day} is out of bounds. Matchup has {game_span} days (0-{game_span - 1}).",
                )
            effective_date = start_date + timedelta(days=target_day)
        else:
            if mode == StreamerMode.DAILY:
                # Default to current day; derive effective_date from start_date+index
                # so game_days filtering is consistent with the explicit targetDay path.
                # Using date.today() (UTC) would drift from the ET fantasy day after
                # ~7 PM ET (midnight UTC), causing target_day to fall outside game_days.
                target_day = current_day_index
                effective_date = start_date + timedelta(days=target_day)
            else:
                # ET fantasy day, consistent with streaming_week() above
                # (date.today() is UTC on Railway and drifts after ~7 PM ET) — never
                # before the week starts, so pre-season values the whole of week 1.
                effective_date = max(today, start_date)

        # Get teams with B2B games.
        # Daily mode only considers B2Bs that include the pickup day itself.
        if mode == StreamerMode.DAILY:
            teams_with_b2b = sorted(
                team
                for team, team_games in matchup["games"].items()
                if str(target_day) in team_games and str(target_day + 1) in team_games
            )
        else:
            teams_with_b2b = sorted(
                team for team in matchup["games"] if back_to_back_pairs(facts.days_left(team, effective_date)))

        adapter = get_provider_adapter(league_info.provider)
        fa_response = await adapter.get_free_agents(league_info, fa_count, team_id=team_id, league_now=league_now)

        # Provider failures raise (403/400/502/504) before we get here; a non-success envelope is a
        # league configuration problem, and an empty free-agent pool is simply zero candidates.
        if fa_response.status != ApiStatus.SUCCESS:
            raise BadRequestError(fa_response.error_code or "LEAGUE_VALIDATION_FAILED",
                                  fa_response.message or "Could not fetch free agents")

        free_agents = fa_response.data or []

        # Value free agents from our stored stats under this league's scoring:
        # fantasy points under its weights, or the category value for H2H-category
        # leagues (rolling window, then last season's baseline).
        value_kind, last_n_values = await StreamerService._values(
            league_info, team_id, free_agents, avg_days, adapter,
        )

        # Build streamer list
        streamers: list[StreamerPlayerResp] = []

        for fa in free_agents:
            # Skip injured players if requested
            if exclude_injured and fa.injured:
                continue

            # Get team schedule info
            team = fa.team
            game_days = facts.days_left(team, effective_date)
            games_remaining = len(game_days)

            # Skip players with no remaining games
            if games_remaining == 0:
                continue

            # In daily mode, only include players with a game on the target day
            if mode == StreamerMode.DAILY and target_day not in game_days:
                continue

            if mode == StreamerMode.DAILY:
                team_has_b2b, b2b_game_count = StreamerService._get_daily_b2b_metrics(
                    game_days=game_days,
                    pickup_day=target_day
                )
            else:
                b2b_days = {day for pair in back_to_back_pairs(game_days) for day in pair}
                team_has_b2b, b2b_game_count = bool(b2b_days), len(b2b_days)

            # Skip non-B2B teams if b2b_only is set
            if b2b_only and not team_has_b2b:
                continue

            # Our value for the player, keyed the way the provider keys players
            valued = last_n_values.get(adapter.player_value_key(fa))
            avg_points_last_n = valued.value if valued is not None else None
            avg_source = valued.source if valued is not None else None

            streamers.append(StreamerPlayerResp(
                player_id=fa.player_id,
                name=fa.name,
                team=team,
                valid_positions=fa.valid_positions,
                avg_points_last_n=avg_points_last_n,
                avg_points_season=fa.avg_points,
                avg_source=avg_source,
                games_remaining=games_remaining,
                has_b2b=team_has_b2b,
                b2b_game_count=b2b_game_count,
                game_days=game_days,
                streamer_score=0.0,   # the pricing engine's figure (`stream_rank.rank`)
                injured=fa.injured,
                injury_status=None,  # Could be enhanced later
                acquisition_status=fa.acquisition_status,
                waivers_until=fa.waivers_until,
                default_position_id=fa.default_position_id,
            ))

        # Batch-resolve provider ids -> NBA player ids for terminal navigation
        live_as_of: Optional[date] = None
        if streamers:
            from services.numbers import stream_rank# here: it reads daily_actions_service, which reads this module

            nba_id_map = await run_db("streamers.nba_ids", adapter.nba_ids, streamers, facts)
            for s in streamers:
                s.nba_player_id = nba_id_map.get(adapter.player_value_key(s))
            # The list priced and ordered by the pricing engine, on the features service: what one
            # pickup is expected to score ("Facts in Python, processing in Rust", step 4b;
            # services/numbers/stream_rank.py). Raises when the service can't answer (step 7c)
            state = await StreamerService._limited_board(league_info, team_id, league_now)
            ranked = await stream_rank.rank(
                streamers, league_info, team_id=team_id, mode=mode, start=start_date, today=today,
                on_day=effective_date, target_day=target_day if mode == StreamerMode.DAILY else None,
                value_kind=value_kind, state=state, context={"caller": "streamers"},
            )
            streamers, live_as_of = ranked.streamers, ranked.as_of

        return StreamerResp(
            status=ApiStatus.SUCCESS,
            message=f"Found {len(streamers)} streaming candidates",
            data=StreamerData(
                matchup_number=matchup_number,
                current_day_index=current_day_index,
                game_span=game_span,
                start_date=start_date,
                end_date=end_date,
                upcoming=upcoming,
                avg_days=avg_days,
                mode=mode,
                target_day=target_day if mode == StreamerMode.DAILY else None,
                teams_with_b2b=teams_with_b2b,
                streamers=streamers,
                value_kind=value_kind,
                live_as_of=live_as_of,
            )
        )
