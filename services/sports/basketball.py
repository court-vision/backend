"""Basketball: a lineup a day, and the facts in `nba.*`."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from datetime import date, time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Optional

from core.settings import settings
from cv_core import schedule_service
from cv_core.espn_vocab import POSITION_MAP, UTIL_SLOT_ID, normalize_nba_abbrev
from cv_core.season import current_season
from cv_core.season_calendar import Calendar
from cv_core.sports import NBA
from services.scoring.models import Line, StatLine
from services.sports.base import GameOn, Known, Resolve, SportFacts

if TYPE_CHECKING:
    from services.scoring.resolver import ResolvedScoring

STAT_FIELDS = ("pts", "reb", "ast", "stl", "blk", "tov", "min", "fgm", "fga", "fg3m", "fg3a", "ftm", "fta")

SEATS = frozenset({"PG", "SG", "SF", "PF", "C", "G", "F"})
#: ESPN's slots for two positions: SG/SF, G/F, PF/C and F/C
PAIRED = {7: {"SG", "SF"}, 8: {"PG", "SG", "SF", "PF", "G", "F"}, 9: {"PF", "C"}, 10: {"SF", "PF", "C", "F"}}


def _live(stat: Any) -> SimpleNamespace:
    """A live row read whole, so nothing is read off it outside the database's threads."""
    return SimpleNamespace(
        player_id=stat.player_id, name_normalized=stat.player.name_normalized,
        **{k: getattr(stat, k) for k in ("game_status", "game_clock", "on_court", "last_updated", "period", "fpts",
                                         *STAT_FIELDS)},
    )


class Basketball(SportFacts):
    sport = NBA
    verdicts = True
    draft_seasons = "sent"

    # The configured season's calendar, through `schedule_service` as everything else basketball reads it

    @property
    def calendar(self) -> Calendar:
        return self.sport.calendar(current_season())

    def today(self) -> date:
        return schedule_service.get_nba_today()

    def period_of(self, day: date) -> Optional[int]:
        return schedule_service.season_day(day)

    def day_of(self, period: int) -> date:
        return schedule_service.date_for_espn_scoring_period(period)

    def days(self, first: date, last: date) -> list[date]:
        return [date.fromordinal(d) for d in range(first.toordinal(), last.toordinal() + 1)]

    def matchup_dates(self, periods: Optional[dict], matchup_period: int,
                      latest: Optional[int]) -> Optional[tuple[date, date]]:
        if latest is None:
            return self.calendar.matchup_dates(periods, matchup_period)
        return schedule_service.get_espn_matchup_dates(periods or {}, matchup_period, latest)

    def week_of(self, day: date) -> Optional[dict]:
        return schedule_service.get_current_matchup(day)

    def weeks(self) -> Iterator[dict]:
        return schedule_service.iter_weeks()

    def streaming_week(self) -> Optional[dict]:
        return schedule_service.get_streaming_matchup()

    def days_left(self, team: str, day: date) -> list[int]:
        return schedule_service.get_remaining_game_days(team, day)

    def games_left(self, team: str, span: Optional[tuple[date, date]], *, under_way: bool) -> int:
        """Of a matchup under way, those left in the calendar's week."""
        return schedule_service.get_remaining_games(team) if under_way else super().games_left(team, span, under_way=False)

    def seats(self, slots: Sequence[str]) -> list[str]:
        """Without the paired slots, and with each of the three UT seats, which everybody can take."""
        return [name for name in slots if name in SEATS] + ["UT1", "UT2", "UT3"]

    def start_slots(self, names: Iterable[str]) -> frozenset[int]:
        """The list has the base positions: the paired slots follow from them, and everybody can take UT."""
        his = {name.upper() for name in names}
        paired = {slot for slot, bases in PAIRED.items() if his & bases}
        return frozenset({POSITION_MAP[name] for name in SEATS & his} | paired | {UTIL_SLOT_ID})

    def team_code(self, team: str) -> str:
        return normalize_nba_abbrev(team)

    def games(self, days: Sequence[date]) -> dict[date, list[GameOn]]:
        from cv_core.db.models.nba.games import Game

        out: dict[date, list[GameOn]] = {}
        for game in Game.select().where(Game.game_date.in_(list(days))):
            out.setdefault(game.game_date, []).append(game)
        return out

    def games_on(self, day: date) -> list[GameOn]:
        from cv_core.db.models.nba.games import Game

        return list(Game.get_games_on_date(day))

    def first_start(self, day: date) -> Optional[time]:
        from cv_core.db.models.nba.games import Game

        return Game.get_earliest_game_time_on_date(day)

    def team_games(self, teams: Sequence[str], days: Sequence[date]) -> list[tuple[date, GameOn]]:
        """Those that count in fantasy."""
        from cv_core.db.models.nba.games import FANTASY_SEASON_TYPES, Game

        return [(g.game_date, g) for g in Game.get_teams_games(list(teams), min(days), max(days), FANTASY_SEASON_TYPES)]

    def resolver(self, roster: Iterable[Any]) -> Resolve:
        """ESPN id first, normalized name second."""
        from cv_core.db.models.nba.players import Player
        from cv_core.transformers import normalize_name

        players = list(roster)
        espn_ids = [p.player_id for p in players]
        by_espn: dict[int, int] = {}
        if espn_ids:
            by_espn = {p.espn_id: p.id for p in Player.select().where(Player.espn_id.in_(espn_ids))}
        unresolved = [normalize_name(p.name) for p in players if p.player_id not in by_espn]
        by_name: dict[str, int] = {}
        if unresolved:
            # Current players only: nba.players also holds retired namesakes (migration 0031)
            by_name = {
                p.name_normalized: p.id
                for p in Player.select().where(Player.name_normalized.in_(unresolved) & Player.in_play())
            }

        def resolve(player: Any) -> Optional[int]:
            return by_espn.get(player.player_id) or by_name.get(normalize_name(player.name))

        return resolve

    def player_ids(self, espn_ids: list[int]) -> dict[int, int]:
        from services.leagues.providers.identity import nba_ids_by_espn_id

        return nba_ids_by_espn_id(espn_ids)

    def named(self, espn_ids: Sequence[int]) -> dict[int, tuple[Optional[int], str]]:
        from cv_core.db.models.nba.players import Player

        if not espn_ids:
            return {}
        return {r.espn_id: (r.id, r.name)
                for r in Player.select(Player.id, Player.espn_id, Player.name).where(Player.espn_id.in_(list(espn_ids)))}

    def known(self, *, player_id: Optional[int] = None, espn_id: Optional[int] = None,
              name: Optional[str] = None) -> Optional[Known]:
        """A name means a player in play: nba.players also holds retired namesakes (migration 0031)."""
        from cv_core.db.models.nba.players import Player

        player = None
        if player_id is not None:
            player = Player.get_or_none(Player.id == player_id)
        elif espn_id is not None:
            player = Player.get_or_none(Player.espn_id == espn_id)
        elif name:
            player = Player.find_by_name(name)
        return Known(player.id, player.espn_id, player.name) if player is not None else None

    def ids_of(self, espn_ids: Collection[int], names: Collection[str]) -> tuple[dict[int, int], dict[str, int]]:
        from cv_core.db.models.nba.players import Player

        clauses = []
        if espn_ids:
            clauses.append(Player.espn_id.in_(list(espn_ids)))
        if names:
            clauses.append(Player.name_normalized.in_(list(names)) & Player.in_play())
        if not clauses:
            return {}, {}
        by_espn: dict[int, int] = {}
        by_name: dict[str, set[int]] = {}
        where = clauses[0] if len(clauses) == 1 else clauses[0] | clauses[1]
        for rec in Player.select(Player.id, Player.espn_id, Player.name_normalized).where(where):
            if rec.espn_id is not None:
                by_espn[rec.espn_id] = rec.id
            by_name.setdefault(rec.name_normalized, set()).add(rec.id)
        return by_espn, {name: next(iter(ids)) for name, ids in by_name.items() if len(ids) == 1}

    def positions(self, ids: Collection[int]) -> dict[int, str]:
        """As ESPN's draft market last had them this season."""
        from cv_core.db.models.nba.draft_market import DraftMarket

        if not ids:
            return {}
        newest = (
            DraftMarket.select(DraftMarket.player, DraftMarket.default_position_id)
            .where(DraftMarket.player.in_(set(ids)) & (DraftMarket.season == settings.nba_season)
                   & DraftMarket.default_position_id.is_null(False))
            .distinct(DraftMarket.player)
            .order_by(DraftMarket.player, DraftMarket.as_of_date.desc())
        )
        named = {row.player_id: NBA.position(row.default_position_id) for row in newest}
        return {player_id: name for player_id, name in named.items() if name}

    def box_scores(self, ids: Sequence[int], days: Sequence[date]) -> dict[tuple[int, date], Any]:
        """The post-game run's row first. A night it has not written yet (from ESPN's 3 AM ET rollover
        until that run, the day is past but its rows may not be there) keeps the live pipeline's rows,
        which stay until the next night's games start writing; today's games are only ever live rows."""
        from cv_core.db.models.nba.live_player_stats import LivePlayerStats
        from cv_core.db.models.nba.player_game_stats import PlayerGameStats

        rows: dict[tuple[int, date], Any] = {}
        if not ids or not days:
            return rows
        for table in (PlayerGameStats, LivePlayerStats):
            for stat in table.select().where(table.player_id.in_(list(ids)) & table.game_date.in_(list(days))):
                rows.setdefault((stat.player_id, stat.game_date), stat)
        return rows

    def live_rows(self, roster: Iterable[Any], day: date) -> dict[int, Any]:
        from cv_core.db.models.nba.live_player_stats import LivePlayerStats
        from cv_core.transformers import normalize_name

        players = list(roster)
        rows = {s.player.espn_id: _live(s) for s in LivePlayerStats.get_live_stats_by_espn_ids([p.player_id for p in players], day)}
        known = {row.name_normalized for row in rows.values()}
        rest = [p for p in players if normalize_name(p.name) not in known]
        by_name = {s.player.name_normalized: _live(s)
                   for s in LivePlayerStats.get_live_stats_by_names([p.name for p in rest], day)} if rest else {}
        named = {p.player_id: by_name.get(normalize_name(p.name)) for p in rest}
        return {**{i: row for i, row in named.items() if row is not None}, **rows}

    def averages(self, ids: Sequence[int], days: Optional[int] = None) -> dict[int, Line]:
        from services.sports import basketball_totals

        return dict(basketball_totals.averages(ids, days))

    def line(self, row: Any) -> Line:
        return StatLine.from_row(row)

    def points(self, row: Any, scoring: ResolvedScoring, position: Optional[str]) -> float:
        """Stored fpts when the league's weights are the default."""
        points = scoring.points
        if points.is_default and not points.uses_game_only_stats:
            return float(row.fpts)
        return round(points.score(StatLine.from_game_row(row)), 1)

    def columns(self, row: Any) -> Mapping[str, Any]:
        return {k: getattr(row, k) for k in STAT_FIELDS}

    def live_columns(self, row: Any) -> Mapping[str, Any]:
        always = {f"live_{k}": getattr(row, k) for k in ("pts", "reb", "ast", "stl", "blk", "tov", "min")}
        return always | {f"live_{k}": getattr(row, k) or 0 for k in ("fgm", "fga", "fg3m", "fg3a", "ftm", "fta")}
