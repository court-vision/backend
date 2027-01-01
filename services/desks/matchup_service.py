from datetime import date as date_type, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Awaitable, Callable, Optional

from core.live_age import live_age_ms
from cv_core.logging import get_logger
from cv_core.sports import Sport
from cv_core.sports.scoring import rate_parts
from core.settings import settings
from services.leagues import league_reader, matchup_hold
from services.leagues.matchup_days import (
    comparison_to_schema,
    game_date as date_of_game,
    game_words,
    index_games,
    nba_today as _nba_today,
    score_stat_row,
)
from services.scoring.limits import so_far, used_in
from services.scoring.models import CategoryTeamScoreData, sum_lines
from services.scoring.resolver import resolve_scoring_for_team
from services.sports import BASKETBALL, SportFacts, facts_for, facts_of
from schemas.matchup import CategoryTeamScore
from services.leagues.providers import get_provider_adapter
from services.desks.matchup_history_service import MatchupHistoryService
from services.leagues.team_service import TeamService
from schemas.matchup import (
    MatchupLimit,
    MatchupResp,
    StatUse,
    LiveMatchupResp,
    LiveMatchupData,
    LiveMatchupTeam,
    LiveMatchupPlayer,
    PlayerLiveStats,
)
from schemas.common import ApiStatus
from cv_core.db.models.stats.daily_matchup_score import DailyMatchupScore
from db.base import run_db
from services.leagues.matchup_window import (
    DayWatermark, MatchupWindow, WatermarkSource, resolve_matchup_window,
)

if TYPE_CHECKING:
    from services.leagues.league_reader import LeagueNow

log = get_logger("matchup")


class MatchupService(MatchupHistoryService):
    """Service for handling matchup-related operations."""

    @staticmethod
    def _baseline_snapshot(team_id: int, matchup_period: int):
        row = (
            DailyMatchupScore.select()
            .where(
                (DailyMatchupScore.team_id == team_id)
                & (DailyMatchupScore.matchup_period == matchup_period)
            )
            .order_by(DailyMatchupScore.date.desc())
            .first()
        )
        if row is None:
            return None
        return SimpleNamespace(
            date=row.date,
            current_score=row.current_score,
            opponent_current_score=row.opponent_current_score,
            category_scores=row.category_scores,
            scoring_period_id=row.scoring_period_id,
            scoring_period_source=row.scoring_period_source,
        )

    @staticmethod
    def _settled_baseline(md):
        """The matchup's score before the lineup day under way, where the provider says it by day; what
        a stored morning snapshot is for one that doesn't. None when it doesn't."""
        you, opp = md.your_team._settled, md.opponent_team._settled
        if you is None or opp is None:
            return None
        return SimpleNamespace(
            date=facts_of(md).today(), current_score=you, opponent_current_score=opp, category_scores=None,
            scoring_period_id=md.scoring_period_id, scoring_period_source=md.scoring_period_source,
        )

    @staticmethod
    def _live_rows(sport: Sport, roster: list, overlay_date) -> tuple[dict, dict[int, float]]:
        """The live line of each rostered player who has one, and the share of the day each has still to
        play (`SportFacts.work_left`), by the provider's id for him."""
        facts = facts_for(sport)
        rows = facts.live_rows(roster, overlay_date)
        return rows, facts.work_left(roster, overlay_date, rows)

    @staticmethod
    def _games_by_team(facts: SportFacts, day: date_type) -> tuple[dict, set[int]]:
        """Each team's game of a lineup day, and who is named to start one."""
        return index_games(facts.games_on(day))[1], facts.starters([day]).get(day, set())

    @staticmethod
    def _under_limit(facts: SportFacts, limit: MatchupLimit, use: StatUse, rows: list) -> tuple[list, StatUse]:
        """A side's live rows that count under its league's limit, and what they use of it: with none left
        at the day's start, a start isn't one of them."""
        if use.before >= limit.most:
            rows = [(row, position) for row, position in rows if not facts.line(row).get(limit.stat)]
        return rows, StatUse(before=use.before, today=used_in((facts.line(row) for row, _ in rows), limit.stat))

    @staticmethod
    async def get_matchup_by_team_id(
        user_id: int,
        team_id: int,
        avg_window: str = "season",
        ahead: int | None = None,
        league_now: "LeagueNow | None" = None,
    ) -> MatchupResp:
        """
        Get current matchup data for a saved team, or a later week's.

        Args:
            user_id: Not read here: the caller checks that the team is this user's
            team_id: The saved team's ID
            avg_window: Averaging window for projections
            ahead: A matchup period after the one under way (ESPN teams)
            league_now: The league from our own copy (services/leagues/league_reader.py), so ESPN isn't read

        Returns:
            MatchupResp with matchup data; SUCCESS with data=None when there is no current
            matchup (bye week / offseason). Provider failures raise typed AppErrors.
        """
        # Credentials, not the client-facing view: this goes straight to a
        # provider. Raises TEAM_NOT_FOUND for an unknown id.
        league_info = await TeamService.credentials_for(team_id)

        # Fetch matchup data using the league info - route by provider
        # Pass team_id for Yahoo so tokens can be refreshed and persisted
        scoring = await run_db("matchups.resolve_scoring", resolve_scoring_for_team, team_id)
        return await get_provider_adapter(league_info.provider).get_matchup(
            league_info, avg_window, team_id=team_id, scoring=scoring, ahead=ahead, league_now=league_now,
        )

    @staticmethod
    def _watermark_source(value) -> WatermarkSource:
        """Tolerant of legacy rows and of any value a future writer invents."""
        try:
            return WatermarkSource(value or "unknown")
        except ValueError:
            return WatermarkSource.UNKNOWN

    @staticmethod
    def _watermark_window(md, baseline) -> MatchupWindow:
        """Resolve the overlay day from the stored watermarks."""
        stored = None
        if baseline is not None:
            stored = DayWatermark(
                baseline.scoring_period_id,
                MatchupService._watermark_source(baseline.scoring_period_source),
            )
        return resolve_matchup_window(
            provider=DayWatermark(
                md.scoring_period_id,
                MatchupService._watermark_source(md.scoring_period_source),
            ),
            baseline=stored,
            period_start=date_type.fromisoformat(md.matchup_period_start) if md.matchup_period_start else None,
            period_end=date_type.fromisoformat(md.matchup_period_end) if md.matchup_period_end else None,
            day_to_date=facts_of(md).day_of,
            fallback_today=MatchupService._game_today(md),
        )

    @staticmethod
    def _game_today(md) -> date_type:
        """The day whose games are on: basketball's stays on last night until 6 AM ET."""
        facts = facts_of(md)
        return _nba_today() if facts is BASKETBALL else facts.today()

    @staticmethod
    def _legacy_window(md, baseline) -> MatchupWindow:
        """The wall-clock rule the watermark replaces, kept for shadow comparison.

        It decides from `baseline.date` -- a US/Central snapshot label written
        with no cutoff, so it rolls at 1 AM ET -- against a 6 AM ET "today".
        That five-hour disagreement is what dropped a full day off the score
        whenever ESPN's batch ran late.
        """
        today = _nba_today()
        game_date = baseline.date if (baseline is not None and baseline.date > today) else today
        excludes_today = baseline.date <= today if baseline is not None else False
        include_live = False
        if excludes_today and md.matchup_period_start and md.matchup_period_end:
            mp_start = date_type.fromisoformat(md.matchup_period_start)
            mp_end = date_type.fromisoformat(md.matchup_period_end)
            include_live = mp_start <= game_date <= mp_end
        return MatchupWindow(
            include_live=include_live,
            overlay_date=game_date if include_live else None,
            display_date=game_date,
            seed_zero_baseline=False,
            stale_days=0,
            reason="legacy_wall_clock",
        )

    @staticmethod
    async def get_live_matchup_by_team_id(
        user_id: int,
        team_id: int,
        reuse_from: int | None = None,
        read_league: "Callable[[], Awaitable[Optional[LeagueNow]]] | None" = None,
        kept: Optional[matchup_hold.Kept] = None,
    ) -> LiveMatchupResp:
        """
        Get the current matchup augmented with live in-game stats per player.

        Fetches the current matchup (ESPN/Yahoo scores + roster) then overlays
        live stats from live_player_stats for each roster player matched by name.

        `reuse_from` is the `provider_read_ms` of the answer the caller already
        holds: given, the provider read behind this answer may be one made in
        the last few seconds (services/leagues/matchup_hold.py). The box scores on top
        are read now either way. `read_league` reads the league from our own copy
        (services/leagues/league_reader.py): asked when no read is kept, and ESPN is read
        only when it has none. `kept` is the provider read to lay them on, for a
        caller that has just made it.
        """
        # Step 1: Fetch the provider — always the default (current) scoring
        # period. We trust whatever it returns as the current roster and lineup.
        mark = await league_reader.mark(team_id) if kept is None else kept.mark
        kept = kept or matchup_hold.reusable(user_id, team_id, reuse_from, mark)
        if kept is None:
            league_now = await read_league() if read_league is not None else None
            matchup = await MatchupService.get_matchup_by_team_id(user_id, team_id, avg_window="season", league_now=league_now)

            if matchup.status != ApiStatus.SUCCESS or not matchup.data:
                return LiveMatchupResp(status=matchup.status, message=matchup.message, data=None)
            kept = matchup_hold.keep(user_id, team_id, matchup, league_now.mark if league_now else mark,
                                     as_of=league_now.checked_at if league_now else None)
        matchup = kept.matchup

        espn_matchup_period = matchup.data.matchup_period

        # Step 2: Newest baseline snapshot for this matchup period. Ordering by
        # date still picks the newest row — watermarks are monotone, and
        # ordering by watermark would tie on days with no games.
        baseline = MatchupService._settled_baseline(matchup.data)
        settled = baseline is not None
        if not settled:
            baseline = await run_db(
                "matchups.live_baseline", MatchupService._baseline_snapshot, team_id, espn_matchup_period
            )

        # Step 3: Which single day of live stats belongs on top of that baseline.
        # Both rules are evaluated so disagreements surface before the flag is
        # flipped; services/leagues/matchup_window.py explains why the watermark rule
        # cannot double-count.
        window = MatchupService._watermark_window(matchup.data, baseline)
        legacy = window if settled else MatchupService._legacy_window(matchup.data, baseline)
        if (window.include_live, window.overlay_date) != (legacy.include_live, legacy.overlay_date):
            log.warning(
                "matchup_window_divergence",
                team_id=team_id,
                matchup_period=espn_matchup_period,
                watermark_include_live=window.include_live,
                watermark_overlay=str(window.overlay_date),
                watermark_reason=window.reason,
                legacy_include_live=legacy.include_live,
                legacy_overlay=str(legacy.overlay_date),
            )
        if not settings.live_window_from_watermark:
            window = legacy

        game_date = window.display_date
        overlay_date = window.overlay_date
        include_live = window.include_live

        if window.seed_zero_baseline:
            # First day of a matchup period with no snapshot yet. H2H scores
            # reset each period, so a baseline "through day 0" is exactly zero.
            your_base = opponent_base = 0.0
        elif baseline is not None:
            your_base = float(baseline.current_score)
            opponent_base = float(baseline.opponent_current_score)
        else:
            your_base = matchup.data.your_team.current_score
            opponent_base = matchup.data.opponent_team.current_score

        scoring = await run_db("matchups.resolve_live_scoring", resolve_scoring_for_team, team_id)
        sport = scoring.sport
        found, work_left = await run_db(
            "matchups.live_stats", MatchupService._live_rows, sport,
            [*matchup.data.your_team.roster, *matchup.data.opponent_team.roster], overlay_date,
        ) if include_live else ({}, {})
        facts = facts_for(sport)
        day = facts.today()
        games, starters = (await run_db("matchups.live_games", MatchupService._games_by_team, facts, day)
                           if facts is not BASKETBALL else ({}, set()))
        limit = matchup.data.limit
        live_rows: dict[int, object] = {}   # roster player_id -> live stat row (for scoring)

        def build_live_roster(roster) -> list[LiveMatchupPlayer]:
            result = []
            for p in roster:
                stat = found.get(p.player_id)
                live_overlay = None
                if stat:
                    stat = facts.counted(stat, sport.slot_ids.get(p.lineup_slot))
                    live_rows[p.player_id] = stat
                    # Read-side staleness defense: if game_status is still 2
                    # but last_updated is older than 90 minutes, treat as final.
                    # Display-level safeguard only — does not modify the DB.
                    effective_status = stat.game_status
                    effective_clock = stat.game_clock
                    if stat.game_status == 2 and stat.last_updated:
                        staleness = datetime.utcnow() - stat.last_updated
                        if staleness.total_seconds() > 90 * 60:
                            effective_status = 3
                            effective_clock = None

                    live_overlay = PlayerLiveStats(
                        nba_player_id=stat.player_id,
                        live_fpts=score_stat_row(stat, scoring, p.position),
                        **facts.live_columns(stat),
                        game_status=effective_status,
                        period=stat.period if effective_status == 2 else None,
                        game_clock=effective_clock,
                        on_court=effective_status == 2 and getattr(stat, "on_court", False),
                        last_updated=stat.last_updated.isoformat() if stat.last_updated else None,
                    )
                opponent, tip = game_words(p.team, games)
                lp = LiveMatchupPlayer(**p.model_dump(), live=live_overlay, opponent=opponent, game_time_et=tip,
                                       game_date=date_of_game(p.team, games, day),
                                       starts=p.nba_player_id in starters)
                lp._value_source, lp._sent = p._value_source, p._sent     # model_dump leaves private attributes out
                lp._left = work_left.get(p.player_id)
                result.append(lp)
            return result

        def started_rows(live_roster: list[LiveMatchupPlayer]) -> list:
            """Tonight's live rows for active (non-bench/IR) players whose game has started, each with
            its player's position."""
            return [
                (live_rows[p.player_id], p.position)
                for p in live_roster
                if p.lineup_slot not in ("BE", "IR")
                and p.live is not None
                and p.live.game_status >= 2
                and p.player_id in live_rows
            ]

        your_live_roster = build_live_roster(matchup.data.your_team.roster)
        opponent_live_roster = build_live_roster(matchup.data.opponent_team.roster)
        your_rows, opponent_rows = started_rows(your_live_roster), started_rows(opponent_live_roster)
        if limit is not None and include_live:
            your_rows, you = MatchupService._under_limit(facts, limit, limit.you, your_rows)
            opponent_rows, opp = MatchupService._under_limit(facts, limit, limit.opponent, opponent_rows)
            limit = limit.model_copy(update={"you": you, "opponent": opp})      # the kept read stays as it is

        def compute_live_score(base: float, rows: list) -> float:
            """
            Add today's live points (league weights) for active roster players on top of
            the pipeline baseline. Both in-progress and final games count because the
            baseline is a morning snapshot captured before any of today's games.
            """
            today_fpts = sum(score_stat_row(row, scoring, position) for row, position in rows)
            return round(base + today_fpts, 2)

        your_categories = opp_categories = None
        category_comparison = None
        minimum = matchup.data.minimum
        if scoring.is_categories and scoring.categories is not None:
            cats = scoring.categories

            def base_categories(side: str, provider_side) -> CategoryTeamScoreData:
                # The baseline query is scoped to this matchup period, so a
                # previous period's totals can never leak in here. On a seeded
                # period start `baseline` is None and this falls through to the
                # provider's own totals, which are zero before any game in the
                # period has been played — the category equivalent of the 0.0
                # points base above.
                snap = baseline.category_scores if (baseline is not None and baseline.category_scores) else None
                if snap and isinstance(snap.get(side), dict):
                    totals = {k: v for k, v in snap[side].items() if k in cats.keys}
                    raw = {k: snap[side][k] for k in rate_parts(scoring.sport) if k in snap[side]}
                    return CategoryTeamScoreData(totals=totals, raw=raw or None)
                if provider_side is not None:
                    raw = dict(provider_side.raw) if provider_side.raw else None
                    if raw is None and settled and not provider_side.totals:      # its first day: nothing yet
                        raw = dict.fromkeys(rate_parts(scoring.sport), 0.0)
                    return CategoryTeamScoreData(totals=dict(provider_side.totals), raw=raw)
                return CategoryTeamScoreData(totals={})

            your_base_cat = base_categories("you", matchup.data.your_team.categories)
            opp_base_cat = base_categories("opp", matchup.data.opponent_team.categories)
            if include_live:
                your_base_cat = cats.overlay(your_base_cat, sum_lines(facts.line(r) for r, _ in your_rows))
                opp_base_cat = cats.overlay(opp_base_cat, sum_lines(facts.line(r) for r, _ in opponent_rows))
            cmp = cats.compare(your_base_cat.totals, opp_base_cat.totals)
            your_base_cat.wins, your_base_cat.losses, your_base_cat.ties = cmp.wins, cmp.losses, cmp.ties
            opp_base_cat.wins, opp_base_cat.losses, opp_base_cat.ties = cmp.losses, cmp.wins, cmp.ties
            category_comparison = comparison_to_schema(cmp)
            your_categories = CategoryTeamScore(**your_base_cat.__dict__)
            opp_categories = CategoryTeamScore(**opp_base_cat.__dict__)
            your_live_score, opp_live_score = float(cmp.wins), float(cmp.losses)
            if minimum is not None:
                minimum = minimum.model_copy(update={
                    "you": so_far(your_categories, minimum.stat), "opponent": so_far(opp_categories, minimum.stat)})
        else:
            your_live_score = compute_live_score(your_base, your_rows)
            opp_live_score = compute_live_score(opponent_base, opponent_rows)

        your_team = LiveMatchupTeam(
            team_name=matchup.data.your_team.team_name,
            team_id=matchup.data.your_team.team_id,
            current_score=your_live_score,
            projected_score=matchup.data.your_team.projected_score,
            roster=your_live_roster,
            categories=your_categories,
        )
        opponent_team = LiveMatchupTeam(
            team_name=matchup.data.opponent_team.team_name,
            team_id=matchup.data.opponent_team.team_id,
            current_score=opp_live_score,
            projected_score=matchup.data.opponent_team.projected_score,
            roster=opponent_live_roster,
            categories=opp_categories,
        )

        return LiveMatchupResp(
            status=ApiStatus.SUCCESS,
            message="Live matchup data fetched successfully",
            data=LiveMatchupData(
                sport=matchup.data.sport,
                matchup_period=matchup.data.matchup_period,
                matchup_period_start=matchup.data.matchup_period_start,
                matchup_period_end=matchup.data.matchup_period_end,
                your_team=your_team,
                opponent_team=opponent_team,
                projected_winner=matchup.data.projected_winner,
                projected_margin=matchup.data.projected_margin,
                game_date=str(game_date),
                baseline_stale_days=window.stale_days,
                scoring_format=scoring.format,
                settings_synced=scoring.settings_synced,
                category_comparison=category_comparison,
                live_age_ms=live_age_ms(row.last_updated for row in live_rows.values()),
                provider_read_ms=kept.read_ms,
                projection_available=matchup.data.projection_available,
                limit=limit,
                minimum=minimum,
            ),
        )
