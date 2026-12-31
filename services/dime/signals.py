"""
Three reads of what Court Vision already stores that Dime could not see (the "Dime's new
tools and data" audit, rows 5, 6 and 9; James picked them 2026-12-08):

- `get_ownership_trends`: who ESPN managers are adding and dropping across all ESPN
  leagues, from the nightly roster % snapshots (nba.player_ownership,
  `OwnershipService.get_trending`, Scout's market). A player's own roster % and its change
  also ride on get_player_status and get_free_agents (`roster_pct`, `roster_pct_change`).
- `get_injury_beneficiaries`: who gains minutes while a regular is out, from the morning's
  live projection (`BreakoutService`, `services.numbers.breakouts`).
- `get_bench_points`: points the team left on its bench, by day and by week, from the
  stored lineups and ESPN's own points (`services.numbers.bench_points`).

Nothing new is computed here: each read is an existing service, narrowed to what the model
needs, and NBA player ids only. The three definitions come after the league engine at the
end of the AI desk's chat list (agent.TOOLS): check-ins and draft notes keep the prefix they
had, so a check-in's cost per run is unchanged.
"""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from cv_core.errors import AppError
from cv_core.logging import get_logger
from services.numbers import bench_points
from services.numbers.breakout_service import BreakoutService
from services.nba.ownership_service import OwnershipService

GET_OWNERSHIP_TRENDS_NAME = "get_ownership_trends"
GET_INJURY_BENEFICIARIES_NAME = "get_injury_beneficiaries"
GET_BENCH_POINTS_NAME = "get_bench_points"
SIGNAL_TOOL_NAMES = frozenset({GET_OWNERSHIP_TRENDS_NAME, GET_INJURY_BENEFICIARIES_NAME, GET_BENCH_POINTS_NAME})

TRENDS_SHOWN = 10
TRENDS_MAX = 25
BENEFICIARIES_SHOWN = 10
BENEFICIARIES_READ = 50          # BreakoutService's own cap: a player filter looks through all of them
DAY_ROWS_SHOWN = 4               # players named on each side of a day's swap


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OwnershipTrendsInput(_Input):
    direction: Literal["rising", "falling", "both"] = "both"
    days: int = Field(7, ge=1, le=30)
    limit: int = Field(TRENDS_SHOWN, ge=1, le=TRENDS_MAX)


class InjuryBeneficiariesInput(_Input):
    team: Optional[str] = Field(None, pattern=r"^[A-Za-z]{2,4}$")
    player_id: Optional[int] = Field(None, gt=0, lt=2**31)
    limit: int = Field(BENEFICIARIES_SHOWN, ge=1, le=BENEFICIARIES_READ)


class BenchPointsInput(_Input):
    team_id: int = Field(..., gt=0, lt=2**31)
    week: Optional[int] = Field(None, ge=1, le=30)


GET_OWNERSHIP_TRENDS: dict[str, Any] = {
    "name": GET_OWNERSHIP_TRENDS_NAME,
    "description": (
        "The players ESPN fantasy managers are adding and dropping, across all ESPN leagues and not "
        "only the user's: each one's roster_pct now, was (at the start of the window), the change in "
        "percentage points, and relative_change (that change as a percent of where he started), "
        "sorted by relative_change, biggest first. From the nightly roster snapshots (as_of). Players "
        "under three percent rostered at both ends, and moves under three points, are left out. It is the crowd's read, not a "
        "projection: use it for who is catching on before the user's league notices and who the "
        "market is giving up on, and weigh it with his own numbers. A single player's roster_pct "
        "and its weekly change are on get_player_status."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "direction": {"type": "string", "enum": ["rising", "falling", "both"]},
            "days": {"type": "integer", "description": "The window in days, one to thirty (default seven)"},
            "limit": {"type": "integer", "description": "Players per direction (default ten)"},
        },
        "additionalProperties": False,
    },
}

GET_INJURY_BENEFICIARIES: dict[str, Any] = {
    "name": GET_INJURY_BENEFICIARIES_NAME,
    "description": (
        "Who is projected to gain minutes while a prominent teammate is out or doubtful, from Court "
        "Vision's live projection, built every morning (as_of): the beneficiary (rotation_rank: his "
        "place by season minutes among his team's players expected to play; season avg_min and "
        "avg_fpts; games_left and back_to_back in the current matchup week), minutes_boost (his "
        "projected_min in his next game above avg_min), and fills_in_for (the absent regular most of "
        "it is owed to: status, expected_return, his avg_min), most minutes gained first. Only players "
        "expected to play are listed. A teammate ruled out since the morning counts as absent at once. "
        "The boosts are read from the morning's build, or from a rerun after an injury change when "
        "there is one and it can be read; they are kept about a minute, so a boost can trail a fresh "
        "ruling, and stays the morning's when no rerun can be read. fpts here is "
        "Court Vision's default points, not the league's scoring. Filter by NBA team (its "
        "abbreviation) or by player_id, which matches either the beneficiary or the absent player. "
        "It names candidates, not free agents: check get_free_agents for who the user can add."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "team": {"type": "string", "description": "An NBA team's abbreviation, e.g. 'SAS'"},
            "player_id": {"type": "integer", "description": "NBA player_id: the beneficiary or the absent player"},
            "limit": {"type": "integer", "description": "How many to return (default ten)"},
        },
        "additionalProperties": False,
    },
}

GET_BENCH_POINTS: dict[str, Any] = {
    "name": GET_BENCH_POINTS_NAME,
    "description": (
        "Points the team left on its bench, in hindsight, from the lineups ESPN counted on every "
        "finished day and ESPN's own points for each player under the league's scoring. weeks lists "
        "the season so far, a row per matchup week: counted (what the starters scored), best (the "
        "same roster seated for the most points) and left_on_bench (best less counted). days is one "
        "week day by day (the week asked for, by default the newest): the same three, and on a day "
        "with points left, should_have_started (bench players in the best lineup, with their points) "
        "and started_instead (starters who played and scored less). IR players are never seated, "
        "and game times are ignored, so a swap may not have been possible once games began: say "
        "'in hindsight'. ESPN points leagues only."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "team_id": {"type": "integer", "description": "One of the user's team_ids"},
            "week": {"type": "integer", "description": "The matchup week to show day by day (default: the newest)"},
        },
        "required": ["team_id"],
        "additionalProperties": False,
    },
}

SIGNAL_TOOLS: list[dict[str, Any]] = [GET_OWNERSHIP_TRENDS, GET_INJURY_BENEFICIARIES, GET_BENCH_POINTS]


# ------------------------------- shapers (pure) ------------------------------- #


def _trend_row(p: Any) -> dict[str, Any]:
    return {"player_id": p.player_id, "name": p.player_name, "team": p.team, "roster_pct": p.current_ownership,
            "was": p.previous_ownership, "change": p.change, "relative_change": p.velocity}


def trends(data: Any, direction: str, as_of: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"days": data.days, "as_of": as_of.isoformat() if as_of is not None else None}
    if direction in ("rising", "both"):
        out["rising"] = [_trend_row(p) for p in data.trending_up]
    if direction in ("falling", "both"):
        out["falling"] = [_trend_row(p) for p in data.trending_down]
    return out


def _beneficiary_row(c: Any) -> dict[str, Any]:
    b, hurt, sig = c.beneficiary, c.injured_player, c.signals
    return {
        "player_id": b.nba_player_id, "name": b.name, "team": b.team, "position": b.position,
        "rotation_rank": b.depth_rank, "avg_min": b.avg_min, "avg_fpts": b.avg_fpts,
        "games_left": b.games_remaining, "back_to_back": b.has_b2b,
        "minutes_boost": sig.projected_min_boost,
        "projected_min": round(b.avg_min + sig.projected_min_boost, 1),
        "fills_in_for": {"player_id": hurt.player_id, "name": hurt.name, "status": hurt.status,
                         "expected_return": hurt.expected_return.isoformat() if hurt.expected_return else None,
                         "avg_min": hurt.avg_min},
    }


def beneficiaries(data: Any, player_id: Optional[int], limit: int) -> dict[str, Any]:
    rows = list(data.candidates)
    if player_id is not None:
        rows = [c for c in rows if player_id in (c.beneficiary.nba_player_id, c.injured_player.player_id)]
    return {"as_of": data.as_of_date.isoformat(), "candidates": [_beneficiary_row(c) for c in rows[:limit]],
            "found": len(rows)}


def _day(d: bench_points.DayBench, nba_ids: dict[int, int]) -> dict[str, Any]:
    row: dict[str, Any] = {"date": d.day.isoformat(), "counted": d.counted, "best": d.best,
                           "left_on_bench": round(d.left, 2)}
    if d.should_have_started:
        row["should_have_started"] = [bench_points.seat_view(s, nba_ids) for s in d.should_have_started[:DAY_ROWS_SHOWN]]
    if d.started_instead:
        row["started_instead"] = [bench_points.seat_view(s, nba_ids) for s in d.started_instead[:DAY_ROWS_SHOWN]]
    return row


def bench(team_id: int, season: bench_points.BenchSeason, week: Optional[int]) -> dict[str, Any]:
    weeks = [w for w in season.weeks if w.days]
    if not weeks:
        return {"team_id": team_id, "weeks": [], "note": "No finished day of this team is stored yet"}
    shown = weeks[-1] if week is None else next((w for w in weeks if w.period == week), None)
    if shown is None:
        raise AppError("BENCH_WEEK_NOT_STORED",
                       f"Week {week} has no stored day; stored weeks are {', '.join(str(w.period) for w in weeks)}")
    out: dict[str, Any] = {
        "team_id": team_id,
        "weeks": [{"week": w.period, "start": w.start.isoformat(), "end": w.end.isoformat(), "days": len(w.days),
                   "counted": round(w.counted, 2), "best": round(w.best, 2), "left_on_bench": round(w.left, 2)}
                  for w in weeks],
        "season": {"counted": round(sum(w.counted for w in weeks), 2), "best": round(sum(w.best for w in weeks), 2),
                   "left_on_bench": round(sum(w.left for w in weeks), 2)},
        "week": shown.period,
        "days": [_day(d, season.nba_ids) for d in shown.days],
    }
    if not season.slots_from_settings:
        out["note"] = "The league's lineup slots aren't synced; the slots are the most each held on a stored day"
    return out


# ------------------------------- roster % on player reads ------------------------------- #


ROSTER_DAYS = 7


async def read_roster_pcts(player_ids: list[Optional[int]]) -> dict[int, tuple[float, Optional[float]]]:
    """ESPN's roster % and its change over the last week for these players (`ownership_service.
    roster_pcts`). Raises when it can't be read."""
    from db.base import run_db
    from services.nba.ownership_service import roster_pcts as read

    ids = [int(p) for p in player_ids if p]
    if not ids:
        return {}
    _, rows = await run_db("ai.roster_pcts", read, ids, ROSTER_DAYS)
    return rows


async def roster_pcts(player_ids: list[Optional[int]]) -> dict[int, tuple[float, Optional[float]]]:
    """`read_roster_pcts`, soft: a failed read leaves the fields out rather than failing the tool."""
    try:
        return await read_roster_pcts(player_ids)
    except Exception:
        get_logger().exception("ai_roster_pcts_failed", players=len(player_ids))
        return {}


def roster_fields(pcts: dict[int, tuple[float, Optional[float]]], player_id: Optional[int]) -> dict[str, Any]:
    hit = pcts.get(player_id) if player_id else None
    if hit is None:
        return {}
    return {"roster_pct": hit[0], **({"roster_pct_change": hit[1]} if hit[1] is not None else {})}


# ------------------------------- the reads ------------------------------- #


async def get_ownership_trends(args: OwnershipTrendsInput) -> dict[str, Any]:
    from db.base import run_db
    from services.nba.ownership_service import newest_snapshot_date

    resp = await OwnershipService.get_trending(days=args.days, sort_by="velocity", direction="both", limit=args.limit)
    if resp.data is None:
        raise AppError("OWNERSHIP_TRENDS_FAILED", resp.message or "Ownership trends failed")
    return trends(resp.data, args.direction, await run_db("ai.ownership_as_of", newest_snapshot_date))


async def get_injury_beneficiaries(args: InjuryBeneficiariesInput) -> dict[str, Any]:
    resp = await BreakoutService.get_breakout_candidates(
        limit=args.limit if args.player_id is None else BENEFICIARIES_READ,
        team_filter=args.team.upper() if args.team else None,
    )
    if resp.data is None:
        raise AppError("BENEFICIARIES_FAILED", resp.message or "Injury beneficiaries failed")
    return beneficiaries(resp.data, args.player_id, args.limit)


async def get_bench_points(team: Any, args: BenchPointsInput) -> dict[str, Any]:
    return bench(args.team_id, await bench_points.bench_season(team), args.week)
