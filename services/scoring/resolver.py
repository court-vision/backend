"""Resolve a league (or its absence) into concrete scoring strategies."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from functools import cached_property
from types import SimpleNamespace
from typing import TYPE_CHECKING, Optional

from cv_core.league_scoring import resolve_league_scoring
from cv_core.sports import NBA, Sport, SportKey, get_sport, sport_of

from services.scoring.categories import CategoryScoring
from services.scoring.points import PointsScoring

if TYPE_CHECKING:  # pragma: no cover
    from cv_core.db.models.leagues import League
    from schemas.common import LeagueInfo
    from schemas.league import LeagueDetail


@dataclass
class ResolvedScoring:
    format: str                                 # points | categories
    league: "League | LeagueDetail | None"
    settings_synced: bool
    point_weights: dict[str, float]             # league weights for points leagues; DEFAULT otherwise
    category_scoring: Optional[CategoryScoring] = None
    sport: Sport = NBA
    # What a position is paid in place of `point_weights` (football's defenses)
    position_weights: dict[str, dict[str, float]] = field(default_factory=dict)

    @cached_property
    def points(self) -> PointsScoring:
        """Always available: the scalar strategy (a proxy for category leagues)."""
        return PointsScoring(self.point_weights, self.sport, self.position_weights)

    @property
    def categories(self) -> Optional[CategoryScoring]:
        return self.category_scoring

    @property
    def is_categories(self) -> bool:
        return self.format == "categories"

    @property
    def fingerprint(self) -> tuple:
        """Stable identity of what this scoring computes.

        Two resolutions with the same fingerprint produce the same numbers for
        the same player pool, so a cached response may be shared between them --
        every team in a league, and every league that happens to score alike.
        It changes the moment a re-sync changes the weights or the categories,
        which is what keeps cached rankings from outliving the settings they
        were computed from.
        """
        if self.is_categories and self.category_scoring is not None:
            own = (self.sport.key,) if self.sport is not NBA else ()
            return ("categories", tuple(self.category_scoring.keys), self.category_scoring.win_mode, *own)
        by_position = tuple((p, tuple(sorted(w.items()))) for p, w in sorted(self.points.position_weights.items()))
        own = (self.sport.key, by_position) if self.sport is not NBA or by_position else ()
        return ("points", tuple(sorted(self.points.weights.items())), *own)


def resolve_scoring(
    league: "League | LeagueDetail | None", preview: Optional[str] = None, roto: bool = False
) -> ResolvedScoring:
    """Resolve the league's scoring, or the team's `scoring_preview` override.

    `league` is anything carrying the league's scoring fields: a `League` row, or
    the `LeagueDetail` that `get_owned_team` has already loaded. Pure either way --
    no database access -- so the result is safe to hand to `run_cpu`. Note that a
    `LeagueDetail` has already had its team's preview applied by
    `LeagueService.to_detail`; do not pass `preview` again for one.

    A preview renders the team as the requested format regardless of what the
    league actually uses: `categories` on a points league uses the standard
    9-cat (ESPN/Yahoo payloads carry per-stat totals either way), `points` on
    a category league uses the league's weights or the defaults.

    `roto` resolves a roto league as the category league it is (see
    `cv_core.league_scoring.league_categories`); only the draft room passes it.
    Without it a roto league reads as points, as the rankings, matchups,
    streamers and lineup tools (and the frontend's `toScoringFormat`) show it.

    The rules themselves live in cv-core (`cv_core.league_scoring`), shared with
    the data platform's move ledger (Rust plan step 3b); this wraps its answer in
    the backend's scoring strategies.
    """
    resolved = resolve_league_scoring(league, preview, roto)
    cats = None
    if resolved.categories is not None:
        cats = CategoryScoring(list(resolved.categories), resolved.win_mode)
    return ResolvedScoring(resolved.format, league, resolved.settings_synced, resolved.point_weights, cats,
                           sport_of(league), resolved.position_weights)


def _preview_of(league_info_json: Optional[str]) -> Optional[str]:
    """`scoring_preview` from a team's serialized league_info, tolerant of old rows."""
    from services.leagues.league_service import LeagueService

    return LeagueService.preview_of(league_info_json)


def resolve_scoring_for_room(
    league: Optional["League"], room_format: Optional[str] = None, sport: Optional[SportKey] = None,
) -> ResolvedScoring:
    """Scoring for a draft room.

    A room with a league takes that league's format -- the team's
    `scoring_preview` included, already applied by whoever loaded the league
    (`get_owned_session`, `resolve_scoring_for_team`). A room with no league has
    nothing to inherit, so it uses the format it was created with, as its
    `sport` scores it: `points` unless it asked for the standard categories. The
    two are exclusive by database constraint, which is what keeps a room from
    having two answers.

    A roto league's room drafts it as roto: the board values season totals
    against the league's own categories, with no weeks and no playoffs.
    """
    if league is not None:
        return resolve_scoring(league, roto=True)
    return replace(resolve_scoring(SimpleNamespace(sport=get_sport(sport).key), room_format), league=None)


def resolve_scoring_for_team(team_id: int | None, roto: bool = False) -> ResolvedScoring:
    if team_id is None:
        return resolve_scoring(None)
    from cv_core.db.models.teams import Team

    team = Team.get_or_none(Team.team_id == team_id)
    league = team.league if (team is not None and team.league_id is not None) else None
    preview = _preview_of(team.league_info) if team is not None else None
    return resolve_scoring(league, preview, roto)


def resolve_scoring_for_league_info(league_info: "LeagueInfo") -> ResolvedScoring:
    from services.leagues.league_service import LeagueService

    preview = getattr(league_info, "scoring_preview", None)
    return resolve_scoring(LeagueService.get_league_for_league_info(league_info), preview)
