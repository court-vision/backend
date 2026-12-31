"""Parse ESPN Fantasy league settings and matchup category scores into canonical shapes.

Validated against a live H2H_POINTS league payload (tests/fixtures/espn_settings_h2h_points.json).
Category-league fields are parsed defensively: unknown stat ids are reported in
`unsupported`, and a missing `cumulativeScore` yields None.
"""

from collections import Counter
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from services.scoring.categories import CategoryScoring
from services.scoring.models import (
    CategoryComparisonData, CategoryDef, CategoryItemResult, CategoryTeamScoreData, LeagueSettings,
)
from cv_core.espn_vocab import ESPN_SCORING_TYPES, STATS_MAP
from cv_core.sports import NBA, Sport
from cv_core.sports.scoring import category_totals, rate_parts, read_points

# scoringType -> (format, win mode): cv-core's table, which data-platform's category scores read too.
ESPN_SCORING_TYPE_MAP: dict[str, tuple[str, str | None]] = ESPN_SCORING_TYPES


def _stat_name(sport: Sport, stat_id: int) -> str:
    return STATS_MAP.get(str(stat_id), "?") if sport is NBA else sport.unread_stats.get(stat_id, "?")


def _read_categories(sport: Sport, items: list[dict]) -> tuple[list[CategoryDef], list[int]]:
    """(the league's categories, the stat ids nothing here knows)."""
    categories: list[CategoryDef] = []
    unsupported: list[int] = []
    for item in items:
        stat_id = item.get("statId")
        if stat_id is None:
            continue
        parts = sport.espn_stats.get(int(stat_id))
        if parts is None or len(parts) != 1:
            unsupported.append(int(stat_id))
            continue
        d = sport.stats[parts[0][0]]
        # ESPN's isReverseItem is authoritative for "lower is better" (e.g. TO); fall back to our default.
        reverse = item.get("isReverseItem")
        higher = (not bool(reverse)) if reverse is not None else d.higher_is_better
        categories.append(CategoryDef.for_key(d.key, higher, sport))
    return categories, unsupported


def parse_espn_settings(payload: dict[str, Any], sport: Sport = NBA) -> LeagueSettings:
    """`payload` is the full league JSON (id, seasonId, settings) or just its `settings` dict."""
    settings = payload.get("settings", payload) or {}
    scoring = settings.get("scoringSettings", {}) or {}
    raw_type = scoring.get("scoringType") or "H2H_POINTS"
    items = scoring.get("scoringItems", []) or []
    warnings: list[str] = []

    if raw_type in ESPN_SCORING_TYPE_MAP:
        scoring_type, win_mode = ESPN_SCORING_TYPE_MAP[raw_type]
    else:
        scoring_type, win_mode = "points", None
        warnings.append(f"unknown ESPN scoringType {raw_type!r}; treated as points")
    if scoring_type != "points" and not sport.has_categories:
        warnings.append(f"{sport.name} leagues are read as points leagues, and this one is {raw_type}")
        scoring_type, win_mode = "points", None

    weights: dict[str, float] = {}
    position_weights: dict[str, dict[str, float]] = {}
    categories: list[CategoryDef] = []
    if scoring_type == "points":
        points = read_points(sport, items)
        weights, position_weights, unknown = points.weights, points.position_weights, points.unsupported
        warnings += [f"pointsOverrides ignored for {stat}" for stat in points.ignored]
    else:
        categories, unknown = _read_categories(sport, items)
    unsupported = [f"espn:{i}:{_stat_name(sport, i)}" for i in unknown]

    sched = settings.get("scheduleSettings", {}) or {}
    roster = settings.get("rosterSettings", {}) or {}
    slots: dict[str, int] = {}
    for slot_id, count in (roster.get("lineupSlotCounts") or {}).items():
        try:
            name = sport.slot_names.get(int(slot_id))
        except (TypeError, ValueError):
            name = None
        if name and count:
            slots[name] = int(count)

    limits: dict[str, int] = {}
    for pos_id, cap in (roster.get("positionLimits") or {}).items():
        try:
            name = sport.position(int(pos_id))
            cap = int(cap)
        except (TypeError, ValueError):
            continue
        # -1 = unlimited (omitted). An explicit 0 is a real "none allowed" rule and is kept.
        if name and cap >= 0:
            limits[name] = cap

    draft = settings.get("draftSettings", {}) or {}
    draft_settings = {
        "type": draft.get("type"),
        "date": draft.get("date"),
        "pick_order": draft.get("pickOrder") or [],
        "time_per_selection": draft.get("timePerSelection"),
        "keeper_count": draft.get("keeperCount"),
        "auction_budget": draft.get("auctionBudget"),
    } if draft else {}

    league_id = payload.get("id")
    season = payload.get("seasonId")
    return LeagueSettings(
        provider="espn",
        sport=sport.key,
        provider_league_id=str(league_id) if league_id is not None else "",
        season=int(season) if season is not None else 0,
        name=settings.get("name"),
        scoring_type=scoring_type,
        category_win_mode=win_mode,
        categories=categories,
        point_weights=weights,
        position_weights=position_weights,
        matchup_periods={
            "periods": sched.get("matchupPeriods", {}) or {},
            "period_count": sched.get("matchupPeriodCount"),
            "period_length": sched.get("matchupPeriodLength"),
            "playoff_period_length": sched.get("playoffMatchupPeriodLength"),
            "playoff_team_count": sched.get("playoffTeamCount"),
        },
        roster_slots=slots,
        position_limits=limits,
        draft_settings=draft_settings,
        raw_settings={
            "scoringSettings": scoring,
            "scheduleSettings": sched,
            "rosterSettings": roster,
            "draftSettings": draft,
        },
        unsupported=unsupported,
        warnings=warnings,
    )


def espn_comparison(you: Mapping[str, Any], opponent: Mapping[str, Any], categories: CategoryScoring,
                    sport: Sport) -> CategoryComparisonData:
    """A finished matchup's categories as ESPN settled them: a side short of the league's innings has lost
    its pitching whatever its totals say."""
    nothing = CategoryTeamScoreData(totals={})
    cmp = categories.compare(*((parse_espn_category_score(side, sport) or nothing).totals for side in (you, opponent)))
    sent = (you.get("cumulativeScore") or {}).get("scoreByStat") or {}

    def winner(item: CategoryItemResult) -> str:
        result = (sent.get(str(sport.stats[item.key].espn_id)) or {}).get("result")
        return {"WIN": "you", "LOSS": "opp", "TIE": "tie"}.get(result or "", item.winner)

    items = [replace(item, winner=winner(item)) for item in cmp.items]
    count = Counter(item.winner for item in items)
    return CategoryComparisonData(items=items, wins=count["you"], losses=count["opp"], ties=count["tie"])


def parse_espn_category_score(team_matchup: dict[str, Any], sport: Sport = NBA) -> CategoryTeamScoreData | None:
    """Per-team category totals from an ESPN matchup side (`schedule[].home` / `.away`).

    Expected shape: {"cumulativeScore": {"wins", "losses", "ties",
    "scoreByStat": {"<statId>": {"score": <number>, ...}}}}.
    """
    cumulative = team_matchup.get("cumulativeScore")
    if not isinstance(cumulative, dict):
        return None
    totals = category_totals(sport, cumulative.get("scoreByStat"))
    return CategoryTeamScoreData(
        totals=totals,
        raw={k: totals[k] for k in rate_parts(sport) if k in totals} or None,
        wins=int(cumulative.get("wins") or 0),
        losses=int(cumulative.get("losses") or 0),
        ties=int(cumulative.get("ties") or 0),
    )
