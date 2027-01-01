"""Persisted matchup history, daily drill-down, and season summaries."""

from datetime import date as date_type

from cv_core.errors import NotFoundError
from cv_core.logging import get_logger
from db.base import db_operation, run_db
from cv_core.db.models.stats.daily_matchup_score import DailyMatchupScore
from schemas.common import ApiStatus
from schemas.matchup import (
    DailyScorePoint,
    MatchupScoreHistory,
    MatchupScoreHistoryResp,
    SeasonSummaryData,
    SeasonSummaryResp,
    WeekResult,
    WeeklyMatchupData,
    WeeklyMatchupResp,
)
from schemas.common import FantasyProvider
from services.leagues.matchup_days import (
    DayRosters, RosterSide, build_day, fantasy_today as _fantasy_today, limits_used_up, matchup_today, used_on,
)
from services.scoring.resolver import resolve_scoring_for_team
from services.sports import BASKETBALL, facts_for, facts_of
from services.leagues.team_service import TeamService


log = get_logger("matchup_history")


def _matchup_today(md) -> date_type:
    """ESPN's own day for this matchup read, else the 3 AM ET fantasy day."""
    facts = facts_of(md)
    return matchup_today(md, _fantasy_today if facts is BASKETBALL else facts.today)


class MatchupHistoryService:
    """Mixin whose caller supplies ``get_matchup_by_team_id`` orchestration."""

    @staticmethod
    @db_operation("matchups.score_history")
    def get_score_history(team_id: int, matchup_period: int | None = None) -> MatchupScoreHistoryResp:
        query = DailyMatchupScore.select().where(DailyMatchupScore.team_id == team_id)
        if matchup_period is not None:
            query = query.where(DailyMatchupScore.matchup_period == matchup_period)
        else:
            latest = (
                DailyMatchupScore.select(DailyMatchupScore.matchup_period)
                .where(DailyMatchupScore.team_id == team_id)
                .order_by(DailyMatchupScore.matchup_period.desc())
                .limit(1)
                .first()
            )
            if not latest:
                raise NotFoundError("SCORE_HISTORY_NOT_FOUND", "No score history found for this team")
            query = query.where(DailyMatchupScore.matchup_period == latest.matchup_period)

        records = list(query.order_by(DailyMatchupScore.day_of_matchup.asc()))
        if not records:
            raise NotFoundError("SCORE_HISTORY_NOT_FOUND", "No score history found for this matchup period")

        first_record = records[0]
        history = [
            DailyScorePoint(
                date=record.date.isoformat(),
                day_of_matchup=record.day_of_matchup,
                your_score=float(record.current_score),
                opponent_score=float(record.opponent_current_score),
                your_categories=(record.category_scores or {}).get("you") if record.category_scores else None,
                opponent_categories=(record.category_scores or {}).get("opp") if record.category_scores else None,
            )
            for record in records
        ]
        return MatchupScoreHistoryResp(
            status=ApiStatus.SUCCESS,
            message="Score history retrieved successfully",
            data=MatchupScoreHistory(
                team_id=team_id,
                team_name=first_record.team_name,
                opponent_team_name=first_record.opponent_team_name,
                matchup_period=first_record.matchup_period,
                history=history,
                scoring_format="categories" if any(r.category_scores for r in records) else "points",
            ),
        )

    @staticmethod
    def _build_weekly_from_db(md, team_id: int, dates: list[date_type], period_start: date_type,
                              today: date_type, rosters_by_day: dict[date_type, DayRosters] | None = None
                              ) -> WeeklyMatchupResp:
        scoring = resolve_scoring_for_team(team_id)
        facts = facts_for(scoring.sport)
        by_day = rosters_by_day or {}
        all_roster = list(md.your_team.roster) + list(md.opponent_team.roster)
        for sides in by_day.values():
            for side in (sides.your, sides.opp):
                if side.players is not None:
                    all_roster.extend(side.players)
        resolve = facts.resolver(all_roster)
        all_nba_ids = list({nid for nid in (resolve(p) for p in all_roster) if nid is not None})
        played = [day for day in dates if day <= today]
        # What the provider's read said of its own players comes before what is stored
        stat_rows = {**facts.box_scores(all_nba_ids, played), **facts.sent(all_roster)}
        games_by_date = facts.games(dates)

        def stats_for_day(day: date_type) -> dict[int, object]:
            return {nid: stat for (nid, d), stat in stat_rows.items() if d == day}

        starters, limit = facts.starters(dates), getattr(md, "limit", None)
        used, days = [0.0, 0.0], []         # of the league's limit, before each day
        for day in dates:
            if limit is not None and day == today:
                used = [limit.you.before, limit.opponent.before]        # as ESPN has it
            built = build_day(md, day, today, period_start, stats_for_day(day), games_by_date.get(day, []), resolve,
                              scoring, rosters=by_day.get(day), starters=starters.get(day, ()),
                              used_up=limits_used_up(limit, used))
            days.append(built)
            if limit is not None and built.day_type == "past":
                used = [n + more for n, more in zip(used, used_on(built, limit.stat, scoring.sport))]
        return WeeklyMatchupResp(
            status=ApiStatus.SUCCESS,
            message="Weekly matchup data fetched successfully",
            data=WeeklyMatchupData(sport=scoring.sport.key, matchup_period=md.matchup_period, days=days),
        )

    @staticmethod
    async def _past_rosters(team_id: int, md, days: list[date_type]) -> dict[date_type, DayRosters]:
        """Both teams' rosters as they stood on finished days: the nightly
        lineup snapshots first, ESPN's own per-day history for the latest day
        when its row is not there yet, and today's roster (labelled `current`)
        as the last resort. Any failure here falls back rather than failing
        the days."""
        from services.leagues.lineup_snapshot_service import LineupSnapshotService

        if not days:
            return {}
        try:
            league_info = await TeamService.credentials_for(team_id)
            if league_info.provider != FantasyProvider.ESPN:
                return {}
            sides = {
                md.your_team.team_id: md.your_team.team_name,
                md.opponent_team.team_id: md.opponent_team.team_name,
            }
            found = await LineupSnapshotService.rosters_for_matchup_days(league_info, sides, days)
        except Exception as exc:  # the days still render on today's roster
            log.warning("matchup_past_rosters_unavailable", team_id=team_id,
                        dates=[str(d) for d in days], error=str(exc))
            return {}

        def side(snapshot):
            if snapshot is None:
                return RosterSide()
            return RosterSide(players=list(snapshot.players), source=snapshot.source, captured_at=snapshot.captured_at)

        return {
            day: DayRosters(your=side(by_team.get(md.your_team.team_id)), opp=side(by_team.get(md.opponent_team.team_id)))
            for day, by_team in found.items()
        }

    @classmethod
    async def get_weekly_matchup(cls, user_id: int, team_id: int) -> WeeklyMatchupResp:
        matchup = await cls.get_matchup_by_team_id(user_id, team_id, avg_window="season")
        if matchup.status != ApiStatus.SUCCESS or not matchup.data:
            return WeeklyMatchupResp(status=matchup.status, message=matchup.message, data=None)
        return await cls.weekly_of(team_id, matchup.data)

    @classmethod
    async def weekly_of(cls, team_id: int, md) -> WeeklyMatchupResp:
        """Every day of the matchup a provider read (`md`) is on, with no provider read of its
        own: the teams overview builds its week from the matchup it already holds."""
        if not md.matchup_period_start or not md.matchup_period_end:
            return WeeklyMatchupResp(
                status=ApiStatus.NOT_FOUND,
                message="Matchup period dates unavailable — schedule may not cover current playoff period",
                data=None,
            )
        period_start = date_type.fromisoformat(md.matchup_period_start)
        period_end = date_type.fromisoformat(md.matchup_period_end)
        dates = facts_of(md).days(period_start, period_end)
        # The same today as the team's ESPN board, and the past days on the
        # lineups that counted.
        today = _matchup_today(md)
        rosters = await cls._past_rosters(team_id, md, [d for d in dates if d < today])
        return await run_db("matchups.weekly", cls._build_weekly_from_db, md, team_id, dates, period_start,
                            today, rosters)

    @staticmethod
    @db_operation("matchups.season_summary")
    def get_season_summary(team_id: int) -> SeasonSummaryResp:
        records = list(
            DailyMatchupScore.select()
            .where(DailyMatchupScore.team_id == team_id)
            .order_by(DailyMatchupScore.matchup_period, DailyMatchupScore.date)
        )
        if not records:
            return SeasonSummaryResp(
                status=ApiStatus.NOT_FOUND,
                message=f"No season data found for team {team_id}",
                data=None,
            )

        periods: dict[int, list] = {}
        for record in records:
            periods.setdefault(record.matchup_period, []).append(record)

        wins = losses = 0
        total_pf = total_pa = 0.0
        best_week: WeekResult | None = None
        worst_week: WeekResult | None = None
        weeks: list[WeekResult] = []
        any_categories = False
        for period in sorted(periods):
            last = periods[period][-1]
            pf, pa = float(last.current_score), float(last.opponent_current_score)
            won = pf > pa
            cs = last.category_scores if isinstance(last.category_scores, dict) else None
            any_categories = any_categories or bool(cs)
            wins += int(won)
            losses += int(not won)
            total_pf += pf
            total_pa += pa
            week = WeekResult(
                matchup_period=period,
                opponent_team_name=last.opponent_team_name,
                points_for=round(pf, 2),
                points_against=round(pa, 2),
                won=won,
                categories_won=int(cs.get("wins", pf)) if cs else None,
                categories_lost=int(cs.get("losses", pa)) if cs else None,
                categories_tied=int(cs.get("ties", 0)) if cs else None,
            )
            weeks.append(week)
            margin = (pf - pa) if cs else pf
            best_margin = (best_week.points_for - best_week.points_against) if (best_week and cs) else (best_week.points_for if best_week else None)
            worst_margin = (worst_week.points_for - worst_week.points_against) if (worst_week and cs) else (worst_week.points_for if worst_week else None)
            if best_week is None or margin > best_margin:
                best_week = week
            if worst_week is None or margin < worst_margin:
                worst_week = week

        return SeasonSummaryResp(
            status=ApiStatus.SUCCESS,
            message="Season summary retrieved",
            data=SeasonSummaryData(
                team_id=team_id,
                team_name=records[0].team_name,
                wins=wins,
                losses=losses,
                total_points_for=round(total_pf, 2),
                total_points_against=round(total_pa, 2),
                best_week=best_week,
                worst_week=worst_week,
                weeks=weeks,
                scoring_format="categories" if any_categories else "points",
            ),
        )
