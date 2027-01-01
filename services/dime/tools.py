"""
The model-visible tool surface. Each tool is a thin wrapper over an existing
service: no new logic, no aggregation invented here. The service computes;
the tool only chooses which fields the model gets to see.

Two rules shape every result:

- **NBA player IDs only.** Results expose `player_id` (nba.players.id) and
  never an ESPN ID, so the model has one ID system to get right.
- **Narrow, not dumps.** `get_player_stats` drops the full game log the stats
  endpoint returns: it is the bulk of that payload, and every byte of a tool
  result is billed as input on each later model call.

Tool definitions are module-level constants in a fixed order. They render
ahead of the system prompt, so reordering them would change every request's
prefix. Each kind of conversation gets its own toolset: the agent's list
(`AGENT_TOOLS`) opens with the stats tools (`TOOLS`), a check-in and a draft
note append their own, and `run_tool` refuses anything outside the set the
caller passes as `allowed`.

Team-scoped tools check that the caller owns the team before any provider
call: a team_id the model made up is "not one of your teams", never another
user's league.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Awaitable, Callable, Collection, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from services.leagues.owned_teams import OwnedTeamContext, ensure_team_owned, load_owned_league_info, refuse_other_sports
from cv_core.errors import AppError
from cv_core.logging import get_logger
from db.base import db_operation, run_db
from cv_core.db.models.nba.games import Game
from cv_core.db.models.nba.player_game_stats import PlayerGameStats
from cv_core.db.models.nba.player_projections import PlayerProjection
from cv_core.db.models.nba.players import Player
from schemas.common import ApiStatus, FantasyProvider, LeagueInfo
from schemas.streamer import StreamerMode
from cv_core.nba_calendar import EASTERN, nba_date_et
from cv_core.sports import NBA, sport_of
from core.settings import settings
from services.drafts.draft_service import DraftService
from services.nba.game_context import GameContext
from services.leagues.league_reader import LeagueNow
from services.desks.matchup_service import MatchupService
from services.nba.public_market_service import PublicMarketService, _snapshot_date
from cv_core.schedule_service import get_matchup_by_number, get_streaming_matchup
from services.leagues import league_reader
from services.numbers import matchup_whatif
from services.moves import move_ledger, roster_protection
from services.nba import news_service
from services.dime import (
    adds,
    app_map,
    asks,
    checkin_board,
    decisions,
    draft as ai_draft,
    league,
    league_engine,
    memory,
    news as ai_news,
    pickups,
    player_cards,
    prices as ai_prices,
    signals,
    steering as ai_steering,
)
from services.moves import automations
from services.dime.fantasy import (
    AGENT_FANTASY_TOOLS,
    PlanStreamsInput,
    ProjectMatchupInput,
    plan_streams,
    project_matchup,
)
from services.dime.proposals import (
    GET_LINEUP,
    GET_LINEUP_NAME,
    PROPOSE_LINEUP,
    PROPOSE_LINEUP_NAME,
    PROPOSE_MOVE,
    PROPOSE_MOVE_NAME,
    GetLineupInput,
    ProposeLineupInput,
    ProposeMoveInput,
    get_lineup,
    propose_lineup,
    propose_move,
)
from services.dime.stats.catalog import METRIC_NAMES, describe as describe_metrics
from services.dime.stats.compiler import (
    DEFAULT_MIN_GAMES, GAME_METRICS, MAX_METRICS, MAX_PLAYERS, MAX_SEASONS, MAX_TOP, StatsSpec,
)
from services.dime.stats.query import run_query_stats
from services.nba.player_service import PlayerService
from services.moves.move_ledger_service import query_for_team as move_ledger_query
from services.moves.scheduled_pickup_service import ScheduledPickupService
from services.scoring import DEFAULT_POINT_WEIGHTS, PointsScoring
from services.numbers.streamer_service import StreamerService
from services.leagues.team_service import TeamService
from services.nba.players_list_service import PlayersListService


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchPlayersInput(_Input):
    name: str = Field(..., min_length=2, max_length=60)


class PlayerStatsInput(_Input):
    player_id: int = Field(..., gt=0)
    window: str = Field("season", pattern=r"^(season|l[1-9][0-9]?)$")


class PlayerStatusInput(_Input):
    player_id: int = Field(..., gt=0)


class MyTeamsInput(_Input):
    pass


class TeamInput(_Input):
    team_id: int = Field(..., gt=0, lt=2**31)


class MatchupInput(TeamInput):
    window: Literal["season", "last_7", "last_14", "last_30"] = "season"


class FreeAgentsInput(TeamInput):
    mode: Literal["week", "day"] = "week"
    day: Optional[int] = Field(None, ge=0, le=13)
    limit: int = Field(15, ge=1, le=30)
    include_injured: bool = False
    b2b_only: bool = False


STAT_KEYS = ("pts", "reb", "ast", "stl", "blk", "tov", "fg3m", "fgm", "fga", "ftm", "fta", "fg3a", "min", "fpts")
StatKey = Literal["pts", "reb", "ast", "stl", "blk", "tov", "fg3m", "fgm", "fga", "ftm", "fta", "fg3a", "min", "fpts"]
SEASON_PATTERN = r"^20[0-9]{2}-[0-9]{2}$"


class GameLogInput(_Input):
    player_id: int = Field(..., gt=0, lt=2**31)
    games: int = Field(5, ge=1, le=82)
    season: Optional[str] = Field(None, pattern=SEASON_PATTERN)
    season_type: Literal["regular", "playoffs", "play_in", "all"] = "regular"
    sort_by: Union[Literal["date"], StatKey] = "date"


class ProjectionsInput(_Input):
    player_ids: list[int] = Field(default_factory=list, max_length=30)
    sort_by: Optional[StatKey] = None
    limit: int = Field(15, ge=1, le=50)


class DraftMarketInput(_Input):
    player_ids: list[int] = Field(default_factory=list, max_length=30)
    sort_by: Literal["rank", "adp", "auction_value", "auction_value_avg"] = "adp"
    limit: int = Field(25, ge=1, le=60)


class MarketMovementInput(_Input):
    days: int = Field(7, ge=1, le=60)
    metric: Literal["rank", "adp", "auction_value", "auction_value_avg"] = "adp"
    direction: Literal["up", "down", "both"] = "both"
    limit: int = Field(20, ge=1, le=50)


class ScheduleInput(_Input):
    teams: list[str] = Field(default_factory=list, max_length=30)
    week: Literal["current", "next"] = "current"
    start_date: Optional[date] = None
    end_date: Optional[date] = None


class DraftRoomInput(_Input):
    room_id: int = Field(..., gt=0, lt=2**31)


class FindInAppInput(_Input):
    query: str = Field(..., min_length=1, max_length=200)
    desk: Optional[str] = Field(None, min_length=1, max_length=40)


@dataclass(frozen=True)
class ToolContext:
    """Who is asking. Team-scoped tools answer for this user and no one else;
    a proposal belongs to the conversation it was made in (None outside the agent)."""

    user_id: int
    conversation_id: Optional[int] = None
    # The frontend build the user has open: find_in_app reads that build's app map
    build: Optional[str] = None
    # The check-in this turn is (services/dime/checkins.py): its proposals are stored in shadow,
    # and only it may log decisions
    checkin_id: Optional[int] = None
    # Which run of the check-in: one that a later run has taken over logs nothing more
    checkin_run: int = 0
    # The draft note this turn writes (services/dime/draft.py): only it may set the room's plan or
    # make the user's pick in a mock seat
    draft_note_id: Optional[int] = None
    # A check-in whose proposals are live chips the user can send, not shadow ones: the one that runs
    # the user's ask (services/dime/asks.py)
    live_chips: bool = False

    @property
    def shadow(self) -> bool:
        """The proposals this turn makes are stored in shadow: a check-in's own, unless it runs an ask."""
        return self.checkin_id is not None and not self.live_chips


TOOLS: list[dict[str, Any]] = [
    {
        "name": "search_players",
        "description": (
            "Find NBA players by name, or part of a name. Returns up to 8 matches, "
            "each with the NBA player_id every other tool needs, plus team, "
            "position, games played, and fantasy rank for the season named in "
            "`season` -- last season's until the new one has games, which `note` "
            "says when it happens."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Full or partial player name, e.g. 'Sengun'"},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_player_stats",
        "description": (
            "Per-game averages for one player over a window of recent games, plus "
            "advanced stats (usage, PIE, net rating, assist rate) when available. "
            "The window applies to per_game only; advanced stats are always "
            "season-level. Shooting percentages are computed from total makes and attempts."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "player_id": {"type": "integer", "description": "NBA player_id from search_players"},
                "window": {
                    "type": "string",
                    "description": "'season' (default), or 'lN' for the last N games, e.g. 'l10'",
                },
            },
            "required": ["player_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_player_status",
        "description": (
            "A player's current injury report: status, injury, expected return, "
            "report_date, and report_age_days (never more than 7). injury=null means "
            "Court Vision has no current report, which is not proof of health: say "
            "there is no current injury information rather than calling the player healthy. "
            "availability is the verdict for his game today, or his next one, resolved from "
            "the NBA box score, ESPN's injury list and ESPN fantasy every few minutes on game "
            "days: game_date, verdict (out, doubtful, questionable, day_to_day, probable, available; "
            "day_to_day is ESPN's in-between word when no status for the game is known), "
            "final (the box score has spoken), decided_by (the source that won), reason, "
            "detail (the source's words), expected_return, previous_verdict and changed_at. "
            "It is newer than injury when they differ. latest_news is his newest news item "
            "of the last three days (get_player_news for more). projection_note, when present, is "
            "what Court Vision's projection read about him on its morning (as_of): an absence and "
            "its expected return, or a note in force on his role (a teammate out, a new job), "
            "written by hand or by the morning analyst from the news; his rank and value move on it. "
            "roster_pct is the share of ESPN leagues that roster him (all of ESPN, not the user's league, "
            "from last night's snapshot) and roster_pct_change its change in points over the past week, "
            "when ESPN reports him."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "player_id": {"type": "integer", "description": "NBA player_id from search_players"},
            },
            "required": ["player_id"],
            "additionalProperties": False,
        },
    },
]


async def _search_players(args: SearchPlayersInput, ctx: ToolContext | None) -> dict[str, Any]:
    resp = await PlayersListService.list_players(name=args.name, limit=8)
    # The service reports its own failures as an ERROR envelope with no data.
    # Read as an empty search, that would have the model tell the user no such
    # player exists; raising makes it a tool error instead.
    if resp.status != ApiStatus.SUCCESS:
        raise AppError("PLAYER_SEARCH_FAILED", resp.message or "Player search failed")
    data = resp.data
    if data is None:
        return {"players": [], "total": 0, "note": resp.message}
    return {
        "players": [
            {
                "player_id": p.id,
                "name": p.name,
                "team": p.team,
                "position": p.position,
                "games_played": p.games_played,
                "avg_fpts": p.avg_fpts,
                "rank": p.rank,
            }
            for p in data.players
        ],
        "total": data.total,
        "season": data.season,
        # Carries the service's season note ("no 2026-27 data yet; showing ...")
        "note": resp.message,
    }


async def _get_player_stats(args: PlayerStatsInput, ctx: ToolContext | None) -> dict[str, Any]:
    resp = await PlayerService.get_player_stats(player_id=args.player_id, window=args.window)
    stats = resp.data
    return {
        "player_id": stats.id,
        "name": stats.name,
        "team": stats.team,
        "games_played": stats.games_played,
        "window": stats.window,
        "window_games": stats.window_games,
        "per_game": stats.avg_stats.model_dump(),
        "advanced": stats.advanced_stats.model_dump() if stats.advanced_stats else None,
        # Carries the service's season note ("no 2026-27 games yet; showing ...")
        "note": resp.message,
    }


async def _get_player_status(args: PlayerStatusInput, ctx: ToolContext | None) -> dict[str, Any]:
    resp = await PlayerService.get_player_status(args.player_id, as_reported=True)
    # The service returns only a report from the last seven days, with its
    # age already on it; an older one comes back as no report at all.
    out: dict[str, Any] = {
        "player_id": args.player_id,
        "injury": resp.data.model_dump() if resp.data else None,
    }
    # The availability verdict and the newest news item (the news pipeline plan § 7). A failed read
    # leaves them out rather than failing the report the player had before them.
    try:
        out["availability"] = await news_service.verdict_for(args.player_id, nba_date_et())
        latest = await news_service.latest_item(args.player_id)
        out["latest_news"] = latest.view(body_chars=news_service.BODY_CHARS) if latest is not None else None
    except Exception:
        get_logger().exception("ai_player_status_news_failed", player_id=args.player_id)
    # What the morning's projection read about him (the "Dime's new tools and data" audit): soft, as above
    note = await ai_prices.projection_note(args.player_id)
    if note is not None:
        out["projection_note"] = note
    # ESPN's roster % across all its leagues, and its change over the week (the audit's row 5): soft
    out.update(signals.roster_fields(await signals.roster_pcts([args.player_id]), args.player_id))
    return out


def points_scoring(scoring: Optional[str], league: Any) -> Optional[str]:
    """For a points team, whether its league scores ESPN's default points, which is
    Court Vision's fpts ("espn_default"), or its own point values ("custom"). None
    for any other format, while the league's settings haven't been synced (the
    weights aren't known yet, so neither answer would be true), and while the team
    previews a format: `LeagueService.apply_preview` marks a previewed summary
    synced whatever the league's own state, so its weights say nothing about it."""
    if (scoring != "points" or league is None or not getattr(league, "settings_synced", False)
            or getattr(league, "scoring_preview", None)):
        return None
    weights = getattr(league, "point_weights", None) or DEFAULT_POINT_WEIGHTS
    return "espn_default" if PointsScoring(weights).is_default else "custom"


async def list_my_teams(user_id: int) -> list[dict[str, Any]]:
    """One user's fantasy teams. The tool returns all of it; the agent's header
    carries everything but the names (`agent._team_facts`)."""
    resp = await TeamService.get_teams(user_id)
    # The players each team's user protected (the roster lock): never a drop, so Dime plans around them
    protected = await roster_protection.for_teams([team.team_id for team in (resp.data or [])])
    teams = []
    for team in (resp.data or []):
        scoring = team.league.scoring_type if team.league else team.league_info.scoring_preview
        sport = sport_of(team.league or team.league_info)
        teams.append({
            "team_id": team.team_id,
            "team_name": team.league_info.team_name,
            "league_name": (team.league.name if team.league and team.league.name
                            else team.league_info.league_name),
            "provider": getattr(team.league_info.provider, "value", team.league_info.provider),
            "season": team.league_info.year,
            **({} if sport is NBA else {"sport": f"{sport.name.lower()}: none of your other lookups read this team yet"}),
            "scoring": scoring,
            "points_scoring": points_scoring(scoring, team.league),
            "protected": [{"player_id": p.nba_player_id, "name": p.name} for p in protected.get(team.team_id, [])],
        })
    return teams


async def _get_my_teams(args: MyTeamsInput, ctx: ToolContext | None) -> dict[str, Any]:
    if ctx is None:
        raise AppError("AI_NO_CALLER", "This lookup needs a signed-in user")
    return {"teams": await list_my_teams(ctx.user_id)}


async def _owned_team(ctx: ToolContext | None, team_id: int) -> OwnedTeamContext:
    if ctx is None:
        raise AppError("AI_NO_CALLER", "This lookup needs a signed-in user")
    team = await run_db("ai.owned_team", ensure_team_owned, team_id, ctx.user_id)
    if team is None:
        raise AppError("TEAM_NOT_FOUND", f"Team {team_id} is not one of the user's teams")
    refuse_other_sports(team)
    return team


async def _owned(ctx: ToolContext | None, team_id: int) -> tuple[OwnedTeamContext, LeagueInfo]:
    team = await _owned_team(ctx, team_id)
    return team, await load_owned_league_info(team)


async def _league(ctx: ToolContext | None, team_id: int) -> tuple[OwnedTeamContext, LeagueInfo, Optional[LeagueNow]]:
    """The team, how its league is read at the provider, and the league as our own copy has it now
    (services/leagues/league_reader.py): None where the lookup has to read the provider itself."""
    team, league_info = await _owned(ctx, team_id)
    return team, league_info, await league_reader.read(team)


_SLOT_PREFIXES = ("UT", "BE", "IR")


def _injury(injured: bool, status: Optional[str]) -> Optional[str]:
    return status or ("injured" if injured else None)


def _roster_row(p: Any, protected: Collection[int] = (), prices: Any = None) -> dict[str, Any]:
    """A roster player for the model; `protected` (ESPN ids) marks the ones the user protected,
    and `prices` (the pricing engine's, `services.dime.prices`) gives his rest-of-season price."""
    return ai_prices.priced({
        "player_id": p.nba_player_id,
        "name": p.name,
        "team": p.team,
        "position": p.position,
        "slot": p.lineup_slot,
        "avg_value": p.avg_points,
        "games_left": p.games_remaining,
        "injury": _injury(p.injured, p.injury_status),
        **({"protected": True} if p.player_id in protected else {}),
    }, ros_per_game=ai_prices.ros_per_game(prices, p.nba_player_id))


def _categories(md: Any) -> Optional[list[dict[str, Any]]]:
    now = {c.key: c for c in (md.category_comparison.items if md.category_comparison else [])}
    projected = {c.key: c for c in (md.projected_category_comparison.items if md.projected_category_comparison else [])}
    if not now and not projected:
        return None
    rows = []
    for key in [*now, *(k for k in projected if k not in now)]:
        c, p = now.get(key), projected.get(key)
        ref = c or p
        rows.append({
            "category": key,
            "label": ref.label,
            "you": c.you if c else None,
            "opponent": c.opp if c else None,
            "leader": c.winner if c else None,
            "projected_you": p.you if p else None,
            "projected_opponent": p.opp if p else None,
            "projected_leader": p.winner if p else None,
            "is_rate": ref.is_rate,
            "lower_is_better": not ref.higher_is_better,
        })
    return rows


async def _win_chance(md: Any, league_info: LeagueInfo, team_id: int) -> dict[str, Any]:
    """The matchup's win chance from both sides' games left priced by the pricing engine
    (`services.numbers.matchup_whatif`; a points league's finals as `win_chance_finals`, a category league's
    from its categories' races); {} when the features service can't price it (no guess from the
    read's own projections since step 7d)."""
    priced = await matchup_whatif.projection(md, league_info, team_id, caller="get_matchup")
    if priced is None or priced.chance_before is None:
        return {}
    if priced.categories is not None:
        return {"win_chance": round(priced.chance_before, 3)}
    return {"win_chance": round(priced.chance_before, 3),
            "win_chance_finals": {"you": priced.before, "opponent": priced.opponent}}


async def _get_matchup(args: MatchupInput, ctx: ToolContext | None) -> dict[str, Any]:
    _, league_info, league_now = await _league(ctx, args.team_id)
    resp = await MatchupService.get_matchup_by_team_id(ctx.user_id, args.team_id, args.window, league_now=league_now)
    md = resp.data
    if md is None:
        return {"team_id": args.team_id, "matchup": None, "note": resp.message or "No current matchup"}
    # Protections are keyed by ESPN id, which an ESPN roster's player_id is
    protected = (await roster_protection.ids_soft(args.team_id)
                 if league_info.provider == FantasyProvider.ESPN else frozenset())
    prices = await ai_prices.roster_prices(
        league_info, args.team_id, [p.nba_player_id for p in [*md.your_team.roster, *md.opponent_team.roster]])
    mine = [_roster_row(p, protected, prices) for p in md.your_team.roster]
    # A points projection the pricing engine couldn't make is no projection: not the score so far
    projected = getattr(md, "projection_available", True)
    return {
        "team_id": args.team_id,
        "matchup_period": md.matchup_period,
        "start": md.matchup_period_start,
        "end": md.matchup_period_end,
        "scoring": md.scoring_format,
        "window": args.window,
        "you": {"team_name": md.your_team.team_name, "score": md.your_team.current_score,
                "projected": md.your_team.projected_score if projected else None},
        "opponent": {"team_name": md.opponent_team.team_name, "score": md.opponent_team.current_score,
                     "projected": md.opponent_team.projected_score if projected else None},
        "projected_margin": md.projected_margin if projected else None,
        **({} if projected else {"projection_note": "The pricing engine couldn't price the rosters just now, "
                                                    "so there is no projected score; try again shortly."}),
        **(await _win_chance(md, league_info, args.team_id)),
        "categories": _categories(md),
        "your_roster": mine,
        "opponent_roster": [_roster_row(p, prices=prices) for p in md.opponent_team.roster],
        **({"notes": [roster_protection.DIME_NOTE]} if any(r.get("protected") for r in mine) else {}),
    }


async def _get_free_agents(args: FreeAgentsInput, ctx: ToolContext | None) -> dict[str, Any]:
    _, league_info, league_now = await _league(ctx, args.team_id)
    resp = await StreamerService.find_streamers(
        league_info=league_info,
        fa_count=150,
        exclude_injured=not args.include_injured,
        b2b_only=args.b2b_only,
        mode=StreamerMode.DAILY if args.mode == "day" else StreamerMode.WEEK,
        target_day=args.day,
        avg_days=7,
        team_id=args.team_id,
        league_now=league_now,
    )
    data = resp.data
    if data is None:
        return {"team_id": args.team_id, "players": [], "note": resp.message or "No matchup on the calendar"}
    shown = data.streamers[: args.limit]
    pcts = await signals.roster_pcts([p.nba_player_id for p in shown])
    return {
        "team_id": args.team_id,
        "matchup": data.matchup_number,
        "start": data.start_date,
        "end": data.end_date,
        "today_index": data.current_day_index,
        "mode": args.mode,
        "day": data.target_day,
        "upcoming": data.upcoming,
        # fpts, or the category value proxy in a categories league
        "value_kind": data.value_kind,
        "pool_size": len(data.streamers),
        "players": [
            {
                "player_id": p.nba_player_id,
                "name": p.name,
                "team": p.team,
                # Positions only: ESPN's list also names the slots (UT1, BE, IR)
                "positions": "/".join(pos for pos in p.valid_positions if not pos.startswith(_SLOT_PREFIXES)),
                "avg_value_last_7": p.avg_points_last_n,
                "avg_value_season": p.avg_points_season,
                # off the pricing engine, when it prices him (services.numbers.stream_rank)
                **({"expected_on_day": p.live_day, "expected_rest_of_matchup": p.live_week}
                   if p.live_week is not None else {}),
                "games_left": p.games_remaining,
                "game_days": p.game_days,
                "back_to_backs": p.b2b_game_count,
                "stream_score": p.streamer_score,
                "injury": _injury(p.injured, p.injury_status),
                "acquisition": getattr(p.acquisition_status, "value", p.acquisition_status),
                "waivers_until": p.waivers_until,
                **signals.roster_fields(pcts, p.nba_player_id),
            }
            for p in shown
        ],
    }


_GAME_FIELDS = ("min", "pts", "reb", "ast", "stl", "blk", "tov", "fgm", "fga", "fg3m", "fg3a", "ftm", "fta", "fpts")


@db_operation("ai.game_log")
def _game_log(player_id: int, games: int, season: Optional[str], season_type: str, sort_by: str) -> dict[str, Any]:
    player = Player.get_or_none(Player.id == player_id)
    if player is None:
        raise AppError("PLAYER_NOT_FOUND", f"No player {player_id}")
    played = (PlayerGameStats.player == player_id) & (PlayerGameStats.min > 0)
    if season_type != "all":
        played &= PlayerGameStats.season_type == season_type
    if season is None:
        # The latest season he has games in: last season's until this one starts
        season = (PlayerGameStats.select(PlayerGameStats.season).where(played)
                  .order_by(PlayerGameStats.game_date.desc()).limit(1).scalar())
        if season is None:
            return {"player_id": player_id, "name": player.name, "season": None, "games": [],
                    "note": "No games on record for this player"}
    query = PlayerGameStats.select().where(played & (PlayerGameStats.season == season))
    total = query.count()
    if sort_by == "date":
        query = query.order_by(PlayerGameStats.game_date.desc())
    else:
        query = query.order_by(getattr(PlayerGameStats, sort_by).desc(), PlayerGameStats.game_date.desc())
    rows = list(query.limit(games))
    fixtures = GameContext.for_rows(rows)
    out = []
    for r in rows:
        fx = fixtures.of(r)
        out.append({
            "date": r.game_date,
            "opponent": fx.get("opponent"),
            "home": fx.get("home"),
            "type": r.season_type,
            **{k: getattr(r, k) for k in _GAME_FIELDS},
        })
    return {
        "player_id": player_id,
        "name": player.name,
        "season": season,
        "season_type": season_type,
        "sort_by": sort_by,
        # Games played that season (sub-minute appearances left out), before the limit
        "games_played": total,
        "games": out,
    }


async def _get_game_log(args: GameLogInput, ctx: ToolContext | None) -> dict[str, Any]:
    return await _game_log(args.player_id, args.games, args.season, args.season_type, args.sort_by)


def _num(value: Any) -> Any:
    """Numeric columns come back as Decimal, which JSON would write as a string."""
    return float(value) if isinstance(value, Decimal) else value


def _projection_row(row: Any) -> dict[str, Any]:
    stats = {k: _num(getattr(row, k)) for k in PlayerProjection.STAT_KEYS}
    for rate, made, attempted in (("fg_pct", "fgm", "fga"), ("fg3_pct", "fg3m", "fg3a"), ("ft_pct", "ftm", "fta")):
        a = stats.get(attempted)
        stats[rate] = round(stats[made] / a, 3) if a and stats.get(made) is not None else None
    return {"player_id": row.player_id, "name": row.player.name, "projected_gp": row.projected_gp, **stats}


@db_operation("ai.projections")
def _projections(player_ids: list[int], sort_by: Optional[str], limit: int) -> dict[str, Any]:
    season = settings.nba_season
    snapshot = _snapshot_date(PlayerProjection, season)
    if snapshot is None:
        return {"season": season, "players": [], "note": f"No ESPN projections for {season} yet"}
    query = (PlayerProjection.select(PlayerProjection, Player).join(Player)
             .where((PlayerProjection.season == season) & (PlayerProjection.source == "espn")
                    & (PlayerProjection.as_of_date == snapshot)))
    if player_ids:
        query = query.where(PlayerProjection.player.in_(player_ids))
    if sort_by and sort_by != "fpts" and hasattr(PlayerProjection, sort_by):
        query = query.order_by(getattr(PlayerProjection, sort_by).desc(nulls="LAST"), Player.name)
    else:
        query = query.order_by(Player.name)
    rows = list(query.limit(len(player_ids) if player_ids else limit))
    return {
        "season": season,
        "source": "ESPN season projections",
        "as_of": snapshot,
        "per": "game",
        "players": [_projection_row(r) for r in rows],
    }


async def _get_projections(args: ProjectionsInput, ctx: ToolContext | None) -> dict[str, Any]:
    if not args.player_ids and not args.sort_by:
        raise AppError("AI_BAD_INPUT", "Give player_ids, or sort_by to list the top projected players")
    return await _projections(args.player_ids, args.sort_by, args.limit)


def _market_row(p: Any) -> dict[str, Any]:
    return {
        "player_id": p.player_id,
        "name": p.name,
        "espn_rank": p.overall_rank,
        "adp": p.adp,
        "auction_value": p.auction_value,
        "auction_avg": p.auction_value_avg,
        "injury": p.injury_status if p.injury_status not in (None, "ACTIVE") else None,
    }


async def _get_draft_market(args: DraftMarketInput, ctx: ToolContext | None) -> dict[str, Any]:
    # The whole board when filtering by player (ESPN lists a few hundred), the top otherwise
    resp = await PublicMarketService.get_market(sort_by=args.sort_by, limit=500 if args.player_ids else args.limit)
    data = resp.data
    if data is None or not data.players:
        return {"players": [], "note": resp.message}
    players = data.players
    if args.player_ids:
        wanted = set(args.player_ids)
        players = [p for p in players if p.player_id in wanted]
    return {
        "season": data.season,
        "source": "ESPN draft market",
        "as_of": data.as_of_date,
        "sort_by": args.sort_by,
        "players": [_market_row(p) for p in players],
    }


# How each market metric appears in a movement row: the field on the service's
# measurements, and the prefix of the row's before / after / change keys
_MOVEMENT_FIELDS: dict[str, tuple[str, str]] = {
    "rank": ("overall_rank", "rank"),
    "adp": ("adp", "adp"),
    "auction_value": ("auction_value", "auction_value"),
    "auction_value_avg": ("auction_value_avg", "auction_avg"),
}


def _movement_row(p: Any, metric: str) -> dict[str, Any]:
    """Rank and ADP always, plus the metric the movement was ranked by when it is
    an auction one, so the row always carries the numbers that explain its place."""
    def measured(field: str, prefix: str) -> dict[str, Any]:
        return {
            f"{prefix}_before": getattr(p.before, field) if p.before else None,
            f"{prefix}_after": getattr(p.after, field) if p.after else None,
            f"{prefix}_change": getattr(p.changes, field),
        }
    row = {"player_id": p.player_id, "name": p.name,
           **measured(*_MOVEMENT_FIELDS["adp"]), **measured(*_MOVEMENT_FIELDS["rank"])}
    if metric not in ("rank", "adp"):
        row.update(measured(*_MOVEMENT_FIELDS[metric]))
    return row


async def _get_market_movement(args: MarketMovementInput, ctx: ToolContext | None) -> dict[str, Any]:
    today = nba_date_et()
    resp = await PublicMarketService.get_market_movement(
        from_as_of=today - timedelta(days=args.days), to_as_of=today,
        metric=args.metric, direction=args.direction, limit=args.limit)
    data = resp.data
    if data is None:
        return {"players": [], "note": resp.message}
    return {
        "season": data.season,
        "from": data.from_as_of_date,
        "to": data.to_as_of_date,
        "metric": args.metric,
        # Positive change = rising: an earlier rank or ADP, or a higher auction value
        "players": [_movement_row(p, args.metric) for p in data.players],
        "note": resp.message,
    }


MAX_SCHEDULE_DAYS = 28


@db_operation("ai.schedule")
def _schedule(teams: list[str], start: date, end: date) -> dict[str, Any]:
    games = list(Game.select().where((Game.game_date >= start) & (Game.game_date <= end)
                                     & (Game.season_type.is_null() | (Game.season_type != "preseason")))
                 .order_by(Game.game_date, Game.start_time_et))
    per_day: dict[str, int] = {}
    by_team: dict[str, list[dict[str, Any]]] = {}
    for g in games:
        day = g.game_date.isoformat()
        per_day[day] = per_day.get(day, 0) + 1
        for team, opp, home in ((g.home_team_id, g.away_team_id, True), (g.away_team_id, g.home_team_id, False)):
            by_team.setdefault(team, []).append({"date": day, "opponent": opp, "home": home})
    wanted = [t.upper() for t in teams] or sorted(by_team)
    return {
        "start": start,
        "end": end,
        "games_per_day": [{"date": d, "games": n} for d, n in sorted(per_day.items())],
        "teams": [
            {"team": t, "games": len(by_team.get(t, [])),
             "dates": ", ".join(x["date"][5:] for x in by_team.get(t, [])), "schedule": by_team.get(t, [])}
            for t in wanted
        ],
    }


async def _get_schedule(args: ScheduleInput, ctx: ToolContext | None) -> dict[str, Any]:
    if args.start_date or args.end_date:
        start = args.start_date or nba_date_et()
        end = args.end_date or start + timedelta(days=6)
        label = "dates given"
    else:
        week = get_streaming_matchup()
        if week is not None and args.week == "next":
            week = get_matchup_by_number(int(week["matchup_number"]) + 1)
        if week is None:
            raise AppError("AI_NO_WEEK", "No fantasy week on the calendar for that")
        start, end = week["start_date"], week["end_date"]
        label = f"fantasy week {week['matchup_number']}"
    if end < start or (end - start).days >= MAX_SCHEDULE_DAYS:
        raise AppError("AI_BAD_INPUT", f"Give a range of 1-{MAX_SCHEDULE_DAYS} days")
    result = await _schedule(args.teams, start, end)
    return {"range": label, **result}


async def _get_draft_rooms(args: MyTeamsInput, ctx: ToolContext | None) -> dict[str, Any]:
    if ctx is None:
        raise AppError("AI_NO_CALLER", "This lookup needs a signed-in user")
    resp = await DraftService.list_sessions(ctx.user_id)
    return {
        "rooms": [
            {
                "room_id": r.id,
                "name": r.name,
                "kind": getattr(r.kind, "value", r.kind),
                "status": getattr(r.status, "value", r.status),
                "scoring": r.scoring_format,
                "teams": r.league_size,
                "rounds": r.rounds,
                "my_slot": r.my_slot,
                "picks_made": r.pick_count,
                "next_pick": r.next_overall_pick,
                "my_next_pick": r.my_next_pick,
                "team_id": r.team_id,
                "updated": r.updated_at,
            }
            for r in (resp.data or [])
        ]
    }


async def _get_draft_room(args: DraftRoomInput, ctx: ToolContext | None) -> dict[str, Any]:
    from services.leagues.owned_teams import _owned_session

    if ctx is None:
        raise AppError("AI_NO_CALLER", "This lookup needs a signed-in user")
    if await run_db("ai.owned_session", _owned_session, args.room_id, ctx.user_id) is None:
        raise AppError("DRAFT_NOT_FOUND", f"Draft room {args.room_id} is not one of the user's rooms")
    room = (await DraftService.get_session(args.room_id)).data
    return {
        "room_id": room.id,
        "name": room.name,
        "status": getattr(room.status, "value", room.status),
        "scoring": room.scoring_format,
        "teams": room.league_size,
        "rounds": room.rounds,
        "my_slot": room.my_slot,
        "punts": room.punts,
        "picks_made": room.pick_count,
        "my_next_pick": room.my_next_pick,
        "picks_until_my_turn": room.picks_until_my_turn,
        "picks": [
            {"pick": p.overall_pick, "round": p.round, "slot": p.slot, "player_id": p.player_id,
             "name": p.player_name, "mine": p.by_me, "keeper": getattr(p.source, "value", p.source) == "keeper"}
            for p in room.picks
        ],
    }


async def _get_scheduled_pickups(args: TeamInput, ctx: ToolContext | None) -> dict[str, Any]:
    team, _ = await _owned(ctx, args.team_id)
    data = (await ScheduledPickupService.list_for_team(team)).data

    def row(p: Any) -> dict[str, Any]:
        return {
            "pickup_id": p.id,
            "date": p.nba_date,
            "status": getattr(p.status, "value", p.status),
            "add": {"player_id": p.add.nba_player_id, "name": p.add.name, "team": p.add.team},
            "drop": ({"player_id": p.drop.nba_player_id, "name": p.drop.name, "team": p.drop.team}
                     if p.drop else None),
            "reason": p.reason,
            "from_stream_lane": p.lane_id is not None,
        }
    return {
        "team_id": args.team_id,
        "pending": [row(p) for p in (data.pending if data else [])],
        "recent": [row(p) for p in (data.recent if data else [])],
    }


async def _project_matchup(args: ProjectMatchupInput, ctx: ToolContext | None) -> dict[str, Any]:
    team, league_info, league_now = await _league(ctx, args.team_id)
    return await project_matchup(ctx.user_id, team, league_info, args, league_now=league_now)


async def _propose_move(args: ProposeMoveInput, ctx: ToolContext | None) -> dict[str, Any]:
    if ctx is None:
        raise AppError("AI_NO_CALLER", "This lookup needs a signed-in user")
    if ctx.conversation_id is None:
        raise AppError("AI_NO_CONVERSATION", "A move can only be proposed inside a conversation")
    team, league_info = await _owned(ctx, args.team_id)
    return await propose_move(ctx.user_id, ctx.conversation_id, team, league_info, args,
                              shadow=ctx.shadow, by_dime=ctx.checkin_id is not None)


async def _get_lineup(args: GetLineupInput, ctx: ToolContext | None) -> dict[str, Any]:
    team, league_info, league_now = await _league(ctx, args.team_id)
    return await get_lineup(team, league_info, args, league_now)


async def _propose_lineup(args: ProposeLineupInput, ctx: ToolContext | None) -> dict[str, Any]:
    if ctx is None:
        raise AppError("AI_NO_CALLER", "This lookup needs a signed-in user")
    if ctx.conversation_id is None:
        raise AppError("AI_NO_CONVERSATION", "A lineup can only be proposed inside a conversation")
    team, league_info = await _owned(ctx, args.team_id)
    return await propose_lineup(ctx.user_id, ctx.conversation_id, team, league_info, args,
                                shadow=ctx.shadow)


async def _plan_streams(args: PlanStreamsInput, ctx: ToolContext | None) -> dict[str, Any]:
    team, league_info, league_now = await _league(ctx, args.team_id)
    return await plan_streams(ctx.user_id, team, league_info, args, league_now=league_now)


AGENT_GET_MY_TEAMS: dict[str, Any] = {
    "name": "get_my_teams",
    "description": (
        "The user's own fantasy teams: team_id, team name, league name, provider, season and "
        "scoring format. Every team-scoped tool takes one of these team_ids."
    ),
    "input_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
}

_TEAM_ID = {"type": "integer", "description": "One of the user's team_ids"}

AGENT_READ_TOOLS: list[dict[str, Any]] = [
    {
        "name": "get_matchup",
        "description": (
            "The team's current head-to-head matchup: dates, both teams' scores and projected "
            "finals, win_chance (the chance, from zero to one, that the user wins it, guessed from the "
            "score so far and both projected finals, as the Home desk shows it; in a points league those "
            "finals price each game left at the pricing engine's expected points and are given as "
            "win_chance_finals, which can differ from `projected`), and both rosters (slot, "
            "games left this matchup, injury, avg_value: the pricing engine's expected value a game "
            "over the rest of the season, 0 for a player it doesn't price). In a points league a player "
            "also carries ros_per_game where the live projection prices him: expected points a game "
            "over the rest of the season on his team's schedule, games he is likely to miss counted "
            "against him. It is the price a drop is weighed at, in the same units as get_free_agents' "
            "expected figures, so weigh a pickup against a drop on those. In a "
            "categories league, `categories` gives each category's current and projected totals for "
            "both sides and who leads; `score` and `projected` are then categories won. avg_value is "
            "fantasy points in a points league and a category value score in a categories league."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "team_id": _TEAM_ID,
                "window": {"type": "string", "enum": ["season", "last_7", "last_14", "last_30"],
                           "description": "The window a categories league's projected totals are averaged over (default season)"},
            },
            "required": ["team_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_free_agents",
        "description": (
            "Free agents in the team's league ranked for streaming, best first: rest-of-matchup "
            "value (mode 'week') or one day's (mode 'day', with `day` the 0-based day of the "
            "matchup; today_index says which day is today). Each has games left, the matchup days "
            "they play (game_days, 0-based), back-to-backs, injury, and whether a pickup is "
            "immediate or a waiver claim. Ranked from the 150 most-owned free agents. Where a "
            "row has them, expected_on_day and expected_rest_of_matchup are the live projection's "
            "expected value on that day and over his games left in the matchup, his role those "
            "nights and his chance of playing counted: weigh a pickup on them, not on the averages. "
            "roster_pct and roster_pct_change are his roster share across all of ESPN and its change "
            "over the past week, as on get_player_status."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "team_id": _TEAM_ID,
                "mode": {"type": "string", "enum": ["week", "day"]},
                "day": {"type": "integer", "description": "Day of the matchup, 0-based; mode 'day' only"},
                "limit": {"type": "integer", "description": "How many to return, 1-30 (default 15)"},
                "include_injured": {"type": "boolean"},
                "b2b_only": {"type": "boolean", "description": "Only players with a back-to-back left"},
            },
            "required": ["team_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_game_log",
        "description": (
            "A player's box scores from Court Vision's game history (every season from "
            "2012-13). By default his latest season's most recent games, newest first; give "
            "`season` for another one, and `sort_by` a stat for his best games in it (his top 10 "
            "blocks games: sort_by 'blk', games 10). Up to 82 games. Each has date, opponent, home, "
            "minutes, points, rebounds, assists, steals, blocks, turnovers, makes and attempts, "
            "and fantasy points (fpts, ESPN's default points scoring). "
            "games_played is how many he played that season. Appearances under a minute are left out."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "player_id": {"type": "integer", "description": "NBA player_id"},
                "games": {"type": "integer", "description": "How many games, 1-82 (default 5)"},
                "season": {"type": "string", "description": "e.g. '2025-26'; default his latest season"},
                "season_type": {"type": "string", "enum": ["regular", "playoffs", "play_in", "all"]},
                "sort_by": {"type": "string", "enum": ["date", *STAT_KEYS],
                            "description": "'date' (newest first, default) or a stat (highest first)"},
            },
            "required": ["player_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_scheduled_pickups",
        "description": (
            "The team's scheduled pickups: pending ones (date, add, drop) and those settled in "
            "the last week, with how they ended."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"team_id": _TEAM_ID},
            "required": ["team_id"],
            "additionalProperties": False,
        },
    },
]

_PLAYER_IDS = {"type": "array", "items": {"type": "integer"}, "description": "NBA player_ids, at most 30"}
_MARKET_SORT = ["rank", "adp", "auction_value", "auction_value_avg"]

# Added 2026-10-15. Appended after the first set, never interleaved: the order is
# part of every request's prefix.
AGENT_MORE_TOOLS: list[dict[str, Any]] = [
    {
        "name": "get_projections",
        "description": (
            "ESPN's season projections, per game: projected games played and every stat (shooting "
            "rates from projected makes and attempts). Give player_ids, or sort_by a stat for the "
            "top projected players in it."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "player_ids": _PLAYER_IDS,
                "sort_by": {"type": "string", "enum": [k for k in STAT_KEYS if k != "fpts"]},
                "limit": {"type": "integer", "description": "1-50 (default 15), with sort_by"},
            },
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_draft_market",
        "description": (
            "ESPN's draft market, from its latest daily snapshot: editorial rank, ADP (average "
            "pick in real ESPN drafts), auction value and average auction price. Give player_ids "
            "for those players, or sort_by for the top of the board."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "player_ids": _PLAYER_IDS,
                "sort_by": {"type": "string", "enum": _MARKET_SORT},
                "limit": {"type": "integer", "description": "1-60 (default 25)"},
            },
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_market_movement",
        "description": (
            "Who rose and fell in ESPN's draft market over the last `days` days, ranked by "
            "`metric`. Rows carry rank and ADP before and after, plus the auction value or average "
            "auction price when that is the metric. A positive change means rising: an earlier "
            "rank or ADP, or a higher auction value."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "days": {"type": "integer", "description": "1-60 (default 7)"},
                "metric": {"type": "string", "enum": _MARKET_SORT},
                "direction": {"type": "string", "enum": ["up", "down", "both"]},
                "limit": {"type": "integer", "description": "1-50 (default 20)"},
            },
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_schedule",
        "description": (
            "NBA games over a fantasy week (the current one by default, or `next`) or given "
            "dates (up to 28 days): games per day league-wide, and for each team asked about "
            "(NBA abbreviations; all 30 when none) its game count, dates and opponents."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "teams": {"type": "array", "items": {"type": "string"}, "description": "e.g. ['DET', 'UTA']"},
                "week": {"type": "string", "enum": ["current", "next"]},
                "start_date": {"type": "string", "description": "YYYY-MM-DD, instead of a week"},
                "end_date": {"type": "string", "description": "YYYY-MM-DD"},
            },
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_draft_rooms",
        "description": (
            "The user's draft rooms in Court Vision's Draft desk, newest first: room_id, name, "
            "live or mock, status, scoring, teams, rounds, their slot, picks made, and their next pick."
        ),
        "input_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
    },
    {
        "name": "get_draft_room",
        "description": (
            "One of the user's draft rooms with every pick so far (pick, round, slot, player, and "
            "whether it was the user's), plus their slot, punts and next pick."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"room_id": {"type": "integer", "description": "A room_id from get_draft_rooms"}},
            "required": ["room_id"],
            "additionalProperties": False,
        },
    },
]


async def _query_stats(args: StatsSpec, ctx: ToolContext | None) -> dict[str, Any]:
    return await run_query_stats(args)


_SEASON = {"type": "string", "pattern": SEASON_PATTERN, "description": "A season, e.g. '2024-25'"}
_STAT_FILTER = {
    "type": "object",
    "properties": {
        "metric": {"type": "string", "enum": list(GAME_METRICS)},
        "op": {"type": "string", "enum": [">=", ">", "<=", "<", "=="]},
        "value": {"type": "number"},
    },
    "required": ["metric", "op", "value"],
    "additionalProperties": False,
}

# The stats query (docs/QUERY_STATS_PLAN.md): a spec the server compiles to SQL
# over the nba.ask_* views. The schema mirrors StatsSpec in services/dime/stats/compiler.py.
AGENT_STATS_TOOLS: list[dict[str, Any]] = [
    {
        "name": "query_stats",
        "description": (
            "Compute figures from Court Vision's box scores, 2012-13 to today: a player's games with a "
            "rolling or season-to-date mean, averages or totals over a stretch (last N games, last N days, "
            "a date range), per-season figures, splits (home or away, against a team, games over a "
            "threshold), and league-wide leaders. Use it whenever the question needs a number no other tool "
            "returns as it is, instead of working it out yourself. "
            f"Metrics: {describe_metrics()}. A rate is makes over attempts for the games in question. "
            "Returns rows for show_table and show_chart. Game rows carry name, season, game_no, date, "
            "opponent, home, each metric and, with transform, <metric>_rm<k> or <metric>_cum, plus `series` "
            "(chart them as a line with x game_no and series_by series). Total rows carry gp, first_date and "
            "last_date; season rows carry season and gp. `labels` names the derived columns."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "players": {
                    "type": "array", "items": {"type": "integer"}, "minItems": 1, "maxItems": MAX_PLAYERS,
                    "description": f"NBA player_ids from search_players, at most {MAX_PLAYERS}. Omit for "
                                   "league-wide leaders and give rank",
                },
                "grain": {
                    "type": "string", "enum": ["game", "total", "season"],
                    "description": "game: one row per game played, in order; total: one row per player over "
                                   "the window; season: one row per player per season",
                },
                "metrics": {
                    "type": "array", "items": {"type": "string", "enum": list(METRIC_NAMES)},
                    "minItems": 1, "maxItems": MAX_METRICS,
                    "description": f"Which stats, at most {MAX_METRICS}. gp, dd2, td3 and usg_pct are season "
                                   "figures (grain season; gp also with grain total)",
                },
                "agg": {
                    "type": "string", "enum": ["per_game", "total", "max", "count_games"],
                    "description": "For grain total or season: per_game (default), total, max (the best single "
                                   "game; a rate stays makes over attempts across the games), or count_games "
                                   "(how many games passed where, as gp; rank by gp)",
                },
                "seasons": {
                    "type": "array", "items": _SEASON, "minItems": 1, "maxItems": MAX_SEASONS,
                    "description": "Default: the current season for grain game and total, every season for "
                                   "grain season",
                },
                "season_type": {
                    "type": "string", "enum": ["regular", "playoffs", "play_in", "all"],
                    "description": "Default regular",
                },
                "window": {
                    "type": "object",
                    "description": "A stretch of games, in one of three forms",
                    "properties": {
                        "last_games": {"type": "integer", "minimum": 1, "maximum": 82,
                                       "description": "Each player's last N games played"},
                        "last_days": {"type": "integer", "minimum": 1, "maximum": 366,
                                      "description": "Games in the last N days"},
                        "from": {"type": "string", "format": "date", "description": "First date, YYYY-MM-DD"},
                        "to": {"type": "string", "format": "date", "description": "Last date, YYYY-MM-DD"},
                    },
                    "additionalProperties": False,
                },
                "where": {
                    "type": "object",
                    "description": "Which games count",
                    "properties": {
                        "stats": {
                            "type": "array", "items": _STAT_FILTER, "maxItems": 6,
                            "description": "Thresholds on the game's own line, e.g. "
                                           "[{\"metric\": \"pts\", \"op\": \">=\", \"value\": 40}]",
                        },
                        "opponent": {"type": "string", "description": "An NBA team abbreviation, e.g. 'BOS'"},
                        "home": {"type": "boolean", "description": "true for home games, false for away"},
                        "min_minutes": {"type": "integer", "minimum": 1, "maximum": 60,
                                        "description": "Fewest minutes for a game to count (default 1)"},
                    },
                    "additionalProperties": False,
                },
                "transform": {
                    "type": "object",
                    "description": "grain game only: a mean over the player's games so far that season, as a "
                                   "column <metric>_rm<k> or <metric>_cum (null until a rolling window is full). "
                                   "It runs over the whole season; window and where then pick the rows shown",
                    "properties": {
                        "rolling_mean": {"type": "integer", "minimum": 2, "maximum": 20,
                                         "description": "The window, in games"},
                        "cumulative_mean": {"type": "boolean", "description": "The season-to-date mean"},
                    },
                    "additionalProperties": False,
                },
                "rank": {
                    "type": "object",
                    "description": "Order the rows and keep the top ones; required without players",
                    "properties": {
                        "by": {"type": "string", "description": "One of the metrics, gp off grain game, or a "
                                                                "transform column such as fpts_rm5"},
                        "top": {"type": "integer", "minimum": 1, "maximum": MAX_TOP,
                                "description": "How many rows (default 10)"},
                        "order": {"type": "string", "enum": ["desc", "asc"], "description": "Default desc"},
                    },
                    "required": ["by"],
                    "additionalProperties": False,
                },
                "min_games": {
                    "type": "integer", "minimum": 1, "maximum": 82,
                    "description": f"Leaders only: fewest games to qualify (default {DEFAULT_MIN_GAMES}, or the "
                                   "window's last_games when smaller; 1 with count_games)",
                },
            },
            "required": ["grain", "metrics"],
            "additionalProperties": False,
        },
    },
]

async def _find_in_app(args: FindInAppInput, ctx: ToolContext | None) -> dict[str, Any]:
    build = ctx.build if ctx else None
    loaded = await app_map.load(build)
    if loaded is None:
        raise AppError("APP_MAP_MISSING", "Court Vision's map of the app isn't available yet, so you can't check "
                                          "where things are: say so rather than describing the app")
    if args.desk is not None and args.desk not in {d.id for d in loaded.map.desks}:
        raise AppError("APP_MAP_DESK", f"No desk '{args.desk}'. The desks are: "
                                       + ", ".join(d.id for d in loaded.map.desks))
    return loaded.find(args.query, args.desk, requested_build=build)


# The app map (docs/APP_MAP_PLAN.md § 5): where things are in the website, from
# a crawl of the build the user has open. Nothing about the app is written here
# or in the prompt by hand; the result is the crawl's.
AGENT_APP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "find_in_app",
        "description": (
            "Where things are in the Court Vision website and how to do them, from a crawl of the build "
            "the user has open. Call it whenever the user asks where something is, how to do something in "
            "the app, or whether the app can do something, and before telling them to go anywhere in the "
            "app. Query with their words and the app's likely words ('free agents market pickup "
            "waivers'). Returns every desk (its address, what it is for, what it needs, its keys), the "
            "screens that match best (the steps from the desk's front, the screen's own link when it has "
            "one, and what it shows as an accessibility tree), and the app's copy that no crawled screen "
            "showed (`not_in_demo`: the app has it, but the crawl couldn't reach it, so say less about "
            "where it appears). The crawl used sample data: names and numbers in a screen are examples, "
            "not the user's. matches_build false means the map is of another build, which may differ."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What to find, in the user's words and the app's"},
                "desk": {"type": "string", "description": "Search one desk only, by its id from an earlier result"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
]

# Dime's memory (the Dime autopilot plan, step 1): notes kept between conversations.
# A team_id the model names is checked like every team-scoped tool's.

async def _memory_caller(ctx: ToolContext | None, team_id: Optional[int]) -> memory.Caller:
    if ctx is None:
        raise AppError("AI_NO_CALLER", "This lookup needs a signed-in user")
    if team_id is not None and await run_db("ai.owned_team", ensure_team_owned, team_id, ctx.user_id) is None:
        raise AppError("TEAM_NOT_FOUND", f"Team {team_id} is not one of the user's teams")
    return memory.Caller(user_id=ctx.user_id, conversation_id=ctx.conversation_id, today=nba_date_et())


async def _recall(args: memory.RecallInput, ctx: ToolContext | None) -> dict[str, Any]:
    return await memory.recall(await _memory_caller(ctx, args.team_id), args)


async def _remember(args: memory.RememberInput, ctx: ToolContext | None) -> dict[str, Any]:
    return await memory.remember(await _memory_caller(ctx, args.team_id), args)


async def _revise(args: memory.ReviseInput, ctx: ToolContext | None) -> dict[str, Any]:
    return await memory.revise(await _memory_caller(ctx, None), args)


async def _forget(args: memory.ForgetInput, ctx: ToolContext | None) -> dict[str, Any]:
    return await memory.forget(await _memory_caller(ctx, None), args)


# The move ledger (the Dime autopilot plan, step 1): every add and drop in the user's
# leagues and what it earned, scored nightly from the box scores (services/moves/move_ledger.py).

GET_MOVE_OUTCOMES_NAME = "get_move_outcomes"
MOVE_SOURCES = ("you", "scheduled", "lane", "dime", "outside")


class MoveOutcomesInput(_Input):
    team_id: int = Field(gt=0, lt=2**31)
    scope: Literal["team", "league"] = "team"
    source: Optional[list[Literal["you", "scheduled", "lane", "dime", "outside"]]] = Field(None, min_length=1)
    player_id: Optional[int] = Field(None, gt=0, lt=2**31)
    since: Optional[date] = None
    limit: int = Field(12, ge=1, le=40)


GET_MOVE_OUTCOMES: dict[str, Any] = {
    "name": GET_MOVE_OUTCOMES_NAME,
    "description": (
        "How adds and drops went: every move a team made (read off its daily rosters, whoever made "
        "it) and what it earned afterwards in the box scores, scored with the league's scoring, over "
        "three windows from the day it counted: that day, the rest of that matchup, and two weeks. "
        "Each window has the added and the dropped player's games and points (category leagues: "
        "totals, and the categories the add won and lost against the drop), the add's counted games "
        "(in an active slot on this team), net (add minus drop, points leagues) and complete (false "
        "while the window is still being played). source says who made it: you (the user, in Court "
        "Vision), scheduled (a scheduled pickup), lane (a stream lane), dime (your proposal the user "
        "sent; its forecast and reason sit beside the result), outside (in ESPN itself, waivers, or a "
        "rival). summary totals each source over all matching moves. scope league reads every team "
        "in the league (mine false: a rival's, always outside). Rebuilt each night after the games. "
        "Read it before judging a move or writing a lesson, and cite the moves a lesson comes from."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "team_id": _TEAM_ID,
            "scope": {"type": "string", "enum": ["team", "league"],
                      "description": "team (default): this team's moves; league: every team's in its league"},
            "source": {"type": "array", "items": {"type": "string", "enum": list(MOVE_SOURCES)},
                       "description": "Only moves from these sources"},
            "player_id": {"type": "integer", "description": "Only moves that added or dropped this NBA player_id"},
            "since": {"type": "string", "format": "date", "description": "Only moves from this day on (YYYY-MM-DD)"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 40,
                      "description": "Moves to return, newest first (default 12); summary covers all"},
        },
        "required": ["team_id"],
        "additionalProperties": False,
    },
}


async def _get_move_outcomes(args: MoveOutcomesInput, ctx: ToolContext | None) -> dict[str, Any]:
    team, _ = await _owned(ctx, args.team_id)
    q = await move_ledger_query(team, scope=args.scope, sources=tuple(args.source or ()),
                                nba_player_id=args.player_id, since=args.since, limit=args.limit)
    found = await run_db("ai.move_outcomes", move_ledger.read_outcomes, q)
    return {"team_id": args.team_id, "scope": args.scope, **found}


# Dime's league knowledge (the Dime autopilot plan, step 2): the standings, schedule and
# rosters, the league's adds and drops, and a draft room's board (services/dime/league.py).

async def _get_league(args: league.GetLeagueInput, ctx: ToolContext | None) -> dict[str, Any]:
    team = await _owned_team(ctx, args.team_id)
    league.espn_league(team)  # a Yahoo team is refused before its credentials are loaded
    return await league.get_league(team, await load_owned_league_info(team), args, await league_reader.read(team))


async def _get_player_news(args: ai_news.PlayerNewsInput, ctx: ToolContext | None) -> dict[str, Any]:
    return await ai_news.get_player_news(args)


async def _get_news(args: ai_news.NewsInput, ctx: ToolContext | None) -> dict[str, Any]:
    roster: Optional[frozenset[int]] = None
    if args.team_id is not None:
        team = await _owned_team(ctx, args.team_id)
        from services.dime import events
        roster = await events.roster_ids(team.team_id, ctx.user_id)
    return await ai_news.get_news(args, roster)


async def _get_league_activity(args: league.LeagueActivityInput, ctx: ToolContext | None) -> dict[str, Any]:
    return await league.get_league_activity(await _owned_team(ctx, args.team_id), args)


async def _get_draft_board(args: league.DraftBoardInput, ctx: ToolContext | None) -> dict[str, Any]:
    from services.leagues.owned_teams import _owned_session

    if ctx is None:
        raise AppError("AI_NO_CALLER", "This lookup needs a signed-in user")
    room = await run_db("ai.owned_session", _owned_session, args.room_id, ctx.user_id)
    if room is None:
        raise AppError("DRAFT_NOT_FOUND", f"Draft room {args.room_id} is not one of the user's rooms")
    return await league.get_draft_board(room, args)


# Dime's check-ins (the Dime autopilot plan, step 3): what the automations are set to do,
# and what the check-ins decided. log_decision is a check-in's own (CHECKIN_ONLY_TOOLS).

async def _get_automations(args: automations.GetAutomationsInput, ctx: ToolContext | None) -> dict[str, Any]:
    team, league_info = await _owned(ctx, args.team_id)
    return await automations.get_automations(team, ctx.user_id, league_info=league_info)


async def _get_decisions(args: decisions.GetDecisionsInput, ctx: ToolContext | None) -> dict[str, Any]:
    if ctx is None:
        raise AppError("AI_NO_CALLER", "This lookup needs a signed-in user")
    if await run_db("ai.owned_team", ensure_team_owned, args.team_id, ctx.user_id) is None:
        raise AppError("TEAM_NOT_FOUND", f"Team {args.team_id} is not one of the user's teams")
    return await decisions.get_decisions(ctx.user_id, args)


async def _log_decision(args: decisions.LogDecisionInput, ctx: ToolContext | None) -> dict[str, Any]:
    if ctx is None:
        raise AppError("AI_NO_CALLER", "This lookup needs a signed-in user")
    return await decisions.log_decision(ctx.user_id, ctx.checkin_id, args, run=ctx.checkin_run)


# Dime's steering (the Dime autopilot plan, step 4): holds, lanes and pickups, each a chip the
# user applies. Offered only while steering is on (agent.py), so the prefix is unchanged when off.

def _chip_caller(ctx: ToolContext | None, what: str) -> ToolContext:
    if ctx is None:
        raise AppError("AI_NO_CALLER", "This lookup needs a signed-in user")
    if ctx.conversation_id is None:
        raise AppError("AI_NO_CONVERSATION", f"{what} can only be proposed inside a conversation")
    return ctx


async def _steer(args: ai_steering.SteerInput, ctx: ToolContext | None) -> dict[str, Any]:
    ctx = _chip_caller(ctx, "A hold")
    team, league_info = await _owned(ctx, args.team_id)
    return await ai_steering.steer(ctx.user_id, ctx.conversation_id, team, league_info, args,
                                   shadow=ctx.shadow)


async def _set_lane(args: ai_steering.SetLaneInput, ctx: ToolContext | None) -> dict[str, Any]:
    ctx = _chip_caller(ctx, "A lane change")
    team, league_info = await _owned(ctx, args.team_id)
    return await ai_steering.set_lane(ctx.user_id, ctx.conversation_id, team, league_info, args,
                                      shadow=ctx.shadow)


async def _cancel_pickup(args: ai_steering.CancelPickupInput, ctx: ToolContext | None) -> dict[str, Any]:
    ctx = _chip_caller(ctx, "A cancelled pickup")
    team, _ = await _owned(ctx, args.team_id)
    return await ai_steering.cancel_pickup(ctx.user_id, ctx.conversation_id, team, args,
                                           shadow=ctx.shadow)


# Dime in the Draft desk (the Dime autopilot plan, step 7): a room's recap (a read, in every
# tool list), and the plan and the mock seat's pick, which only a draft note may make.

async def _get_draft_recap(args: ai_draft.DraftRecapInput, ctx: ToolContext | None) -> dict[str, Any]:
    if ctx is None:
        raise AppError("AI_NO_CALLER", "This lookup needs a signed-in user")
    return await ai_draft.get_draft_recap(ctx.user_id, args)


async def _set_draft_plan(args: ai_draft.SetDraftPlanInput, ctx: ToolContext | None) -> dict[str, Any]:
    if ctx is None:
        raise AppError("AI_NO_CALLER", "This lookup needs a signed-in user")
    return await ai_draft.set_draft_plan(ctx.user_id, ctx.conversation_id, ctx.draft_note_id, args)


async def _draft_pick(args: ai_draft.DraftPickInput, ctx: ToolContext | None) -> dict[str, Any]:
    if ctx is None:
        raise AppError("AI_NO_CALLER", "This lookup needs a signed-in user")
    return await ai_draft.draft_pick(ctx.user_id, ctx.draft_note_id, args)


async def _recommend_pick(args: ai_draft.RecommendPickInput, ctx: ToolContext | None) -> dict[str, Any]:
    if ctx is None:
        raise AppError("AI_NO_CALLER", "This lookup needs a signed-in user")
    return await ai_draft.recommend_pick(ctx.user_id, ctx.draft_note_id, args)


# The league's add limit and the team's adds this matchup, read from ESPN (James, 2026-11-15)

async def _get_add_limits(args: adds.GetAddLimitsInput, ctx: ToolContext | None) -> dict[str, Any]:
    team, league_info = await _owned(ctx, args.team_id)
    return await adds.get_add_limits(team, league_info)


# The user's asks (the Dime desk redesign, step 2): something to do at a time, which runs as a check-in
# then. Only the user's own turns save or cancel one.

async def _schedule_ask(args: asks.ScheduleAskInput, ctx: ToolContext | None) -> dict[str, Any]:
    if args.move is None:
        team, league_info = await _owned_team(ctx, args.team_id), None
    else:
        team, league_info = await _owned(ctx, args.team_id)
    return await asks.schedule(ctx.user_id, ctx.conversation_id, ctx.checkin_id, team, args, league_info)


async def _cancel_ask(args: asks.CancelAskInput, ctx: ToolContext | None) -> dict[str, Any]:
    team = await _owned_team(ctx, args.team_id)
    return await asks.cancel_from_chat(ctx.user_id, ctx.checkin_id, team.team_id, args)


# The Team desk's league engine (the "Dime's new tools and data" audit, 2026-12-07): its odds, move tester
# and trade finder, in the AI desk's chats only (agent.py)

async def _get_league_outlook(args: league_engine.LeagueOutlookInput, ctx: ToolContext | None) -> dict[str, Any]:
    team, league_info, league_now = await _league(ctx, args.team_id)
    return await league_engine.get_league_outlook(team.team_id, league_info, league_now)


async def _test_move(args: league_engine.TestMoveInput, ctx: ToolContext | None) -> dict[str, Any]:
    team, league_info, league_now = await _league(ctx, args.team_id)
    return await league_engine.test_move(team.team_id, league_info, args, league_now)


async def _find_trades(args: league_engine.FindTradesInput, ctx: ToolContext | None) -> dict[str, Any]:
    team, league_info, league_now = await _league(ctx, args.team_id)
    return await league_engine.find_trades(team.team_id, league_info, args, league_now)


async def _get_ownership_trends(args: signals.OwnershipTrendsInput, ctx: ToolContext | None) -> dict[str, Any]:
    return await signals.get_ownership_trends(args)


async def _get_injury_beneficiaries(args: signals.InjuryBeneficiariesInput, ctx: ToolContext | None) -> dict[str, Any]:
    return await signals.get_injury_beneficiaries(args)


async def _get_bench_points(args: signals.BenchPointsInput, ctx: ToolContext | None) -> dict[str, Any]:
    team, _ = await _owned(ctx, args.team_id)
    return await signals.get_bench_points(team, args)


# Several players in one read (player_cards.py), so a check-in or a chat that weighs a handful makes one lookup

async def _get_players(args: player_cards.GetPlayersInput, ctx: ToolContext | None) -> dict[str, Any]:
    if args.team_id is None:
        return await player_cards.cards(args.player_ids, games=args.games)
    # The team must be the user's; its league is read only for the prices, which the cards can do without
    team = await _owned_team(ctx, args.team_id)
    return await player_cards.cards(args.player_ids, games=args.games, team_id=team.team_id,
                                    league_info=load_owned_league_info(team))


# What a pickup adds to the week with every lineup seated again (pickups.py): the Week desk's own market

async def _weigh_pickups(args: pickups.WeighPickupsInput, ctx: ToolContext | None) -> dict[str, Any]:
    return await pickups.weigh_pickups(await _owned_team(ctx, args.team_id), args)


# Everything a check-in starts from, in one read (checkin_board.py)

async def _get_checkin_board(args: checkin_board.CheckinBoardInput, ctx: ToolContext | None) -> dict[str, Any]:
    team, league_info = await _owned(ctx, args.team_id)
    return await checkin_board.read(team, league_info, ctx.user_id, args)


# Stats and status (step 0), name lookup, the user's teams, their leagues, the
# stats query, the fantasy logic (step 4), then the proposals (step 5: the add /
# drop, then the lineup board and its moves), then the app map, then Dime's
# memory, then the move ledger, then the league tools, then the automations and
# the check-ins' decisions, then the news, then a draft room's recap, then the league's add
# limit. The order is part of every request's cached prefix: append, never reorder.
AGENT_TOOLS: list[dict[str, Any]] = [
    *TOOLS, AGENT_GET_MY_TEAMS, *AGENT_READ_TOOLS, *AGENT_MORE_TOOLS, *AGENT_STATS_TOOLS, *AGENT_FANTASY_TOOLS,
    PROPOSE_MOVE, GET_LINEUP, PROPOSE_LINEUP, *AGENT_APP_TOOLS, *memory.MEMORY_TOOLS, GET_MOVE_OUTCOMES,
    *league.LEAGUE_TOOLS, automations.GET_AUTOMATIONS, decisions.GET_DECISIONS, *ai_news.NEWS_TOOLS,
    ai_draft.GET_DRAFT_RECAP, adds.GET_ADD_LIMITS,
]
AGENT_TOOL_NAMES = frozenset(t["name"] for t in AGENT_TOOLS)
# A check-in's conversation gets these after the agent's (and its display tools)
CHECKIN_ONLY_TOOLS: list[dict[str, Any]] = [decisions.CHECKIN_LOG_DECISION]
CHECKIN_TOOL_NAMES = AGENT_TOOL_NAMES | frozenset(t["name"] for t in CHECKIN_ONLY_TOOLS)
# Dime's steering tools, after all of those (agent.py)
STEERING_TOOLS: list[dict[str, Any]] = ai_steering.STEERING_TOOLS
STEERING_TOOL_NAMES = ai_steering.STEERING_TOOL_NAMES
# The user's asks (services/dime/asks.py), after the steering tools (agent.py)
DIME_ASK_TOOLS: list[dict[str, Any]] = asks.ASK_TOOLS
DIME_ASK_TOOL_NAMES = asks.ASK_TOOL_NAMES
# The league engine's reads (services/dime/league_engine.py), at the very end of the AI desk's own list (agent.py)
LEAGUE_ENGINE_TOOLS: list[dict[str, Any]] = league_engine.LEAGUE_ENGINE_TOOLS
LEAGUE_ENGINE_TOOL_NAMES = league_engine.LEAGUE_ENGINE_TOOL_NAMES

SIGNAL_TOOLS: list[dict[str, Any]] = signals.SIGNAL_TOOLS
SIGNAL_TOOL_NAMES = signals.SIGNAL_TOOL_NAMES
# Several players in one read (services/dime/player_cards.py), near the end of the AI desk's list and a check-in's (agent.py)
PLAYER_CARD_TOOLS: list[dict[str, Any]] = player_cards.PLAYER_CARD_TOOLS
PLAYER_CARD_TOOL_NAMES = player_cards.PLAYER_CARD_TOOL_NAMES
# Pickups weighed by open lineup spots (services/dime/pickups.py), after it in both
PICKUP_TOOLS: list[dict[str, Any]] = pickups.PICKUP_TOOLS
PICKUP_TOOL_NAMES = pickups.PICKUP_TOOL_NAMES
# A check-in's board (services/dime/checkin_board.py), last in its list alone
CHECKIN_BOARD_TOOLS: list[dict[str, Any]] = checkin_board.CHECKIN_BOARD_TOOLS
CHECKIN_BOARD_NAME = checkin_board.NAME
# A draft note's conversation gets these after the agent's (services/dime/draft.py)
DRAFT_ONLY_TOOLS: list[dict[str, Any]] = ai_draft.DRAFT_ONLY_TOOLS
DRAFT_TOOL_NAMES = AGENT_TOOL_NAMES | ai_draft.DRAFT_ONLY_TOOL_NAMES


@dataclass(frozen=True)
class _Tool:
    input_model: type[BaseModel]
    handler: Callable[[Any, ToolContext | None], Awaitable[dict[str, Any]]]


_REGISTRY: dict[str, _Tool] = {
    "search_players": _Tool(SearchPlayersInput, _search_players),
    "get_player_stats": _Tool(PlayerStatsInput, _get_player_stats),
    "get_player_status": _Tool(PlayerStatusInput, _get_player_status),
    "get_my_teams": _Tool(MyTeamsInput, _get_my_teams),
    "get_matchup": _Tool(MatchupInput, _get_matchup),
    "get_free_agents": _Tool(FreeAgentsInput, _get_free_agents),
    "get_game_log": _Tool(GameLogInput, _get_game_log),
    "get_scheduled_pickups": _Tool(TeamInput, _get_scheduled_pickups),
    "get_projections": _Tool(ProjectionsInput, _get_projections),
    "get_draft_market": _Tool(DraftMarketInput, _get_draft_market),
    "get_market_movement": _Tool(MarketMovementInput, _get_market_movement),
    "get_schedule": _Tool(ScheduleInput, _get_schedule),
    "get_draft_rooms": _Tool(MyTeamsInput, _get_draft_rooms),
    "get_draft_room": _Tool(DraftRoomInput, _get_draft_room),
    "query_stats": _Tool(StatsSpec, _query_stats),
    "project_matchup": _Tool(ProjectMatchupInput, _project_matchup),
    "plan_streams": _Tool(PlanStreamsInput, _plan_streams),
    PROPOSE_MOVE_NAME: _Tool(ProposeMoveInput, _propose_move),
    GET_LINEUP_NAME: _Tool(GetLineupInput, _get_lineup),
    PROPOSE_LINEUP_NAME: _Tool(ProposeLineupInput, _propose_lineup),
    "find_in_app": _Tool(FindInAppInput, _find_in_app),
    memory.RECALL_NAME: _Tool(memory.RecallInput, _recall),
    memory.REMEMBER_NAME: _Tool(memory.RememberInput, _remember),
    memory.REVISE_NAME: _Tool(memory.ReviseInput, _revise),
    memory.FORGET_NAME: _Tool(memory.ForgetInput, _forget),
    GET_MOVE_OUTCOMES_NAME: _Tool(MoveOutcomesInput, _get_move_outcomes),
    league.GET_LEAGUE_NAME: _Tool(league.GetLeagueInput, _get_league),
    league.GET_LEAGUE_ACTIVITY_NAME: _Tool(league.LeagueActivityInput, _get_league_activity),
    league.GET_DRAFT_BOARD_NAME: _Tool(league.DraftBoardInput, _get_draft_board),
    automations.GET_AUTOMATIONS_NAME: _Tool(automations.GetAutomationsInput, _get_automations),
    decisions.GET_DECISIONS_NAME: _Tool(decisions.GetDecisionsInput, _get_decisions),
    decisions.LOG_DECISION_NAME: _Tool(decisions.LogDecisionInput, _log_decision),
    ai_steering.STEER_NAME: _Tool(ai_steering.SteerInput, _steer),
    ai_steering.SET_LANE_NAME: _Tool(ai_steering.SetLaneInput, _set_lane),
    ai_steering.CANCEL_PICKUP_NAME: _Tool(ai_steering.CancelPickupInput, _cancel_pickup),
    ai_news.GET_PLAYER_NEWS_NAME: _Tool(ai_news.PlayerNewsInput, _get_player_news),
    ai_news.GET_NEWS_NAME: _Tool(ai_news.NewsInput, _get_news),
    ai_draft.GET_DRAFT_RECAP_NAME: _Tool(ai_draft.DraftRecapInput, _get_draft_recap),
    ai_draft.SET_DRAFT_PLAN_NAME: _Tool(ai_draft.SetDraftPlanInput, _set_draft_plan),
    ai_draft.DRAFT_PICK_NAME: _Tool(ai_draft.DraftPickInput, _draft_pick),
    ai_draft.RECOMMEND_PICK_NAME: _Tool(ai_draft.RecommendPickInput, _recommend_pick),
    adds.GET_ADD_LIMITS_NAME: _Tool(adds.GetAddLimitsInput, _get_add_limits),
    asks.SCHEDULE_ASK_NAME: _Tool(asks.ScheduleAskInput, _schedule_ask),
    asks.CANCEL_ASK_NAME: _Tool(asks.CancelAskInput, _cancel_ask),
    league_engine.GET_LEAGUE_OUTLOOK_NAME: _Tool(league_engine.LeagueOutlookInput, _get_league_outlook),
    league_engine.TEST_MOVE_NAME: _Tool(league_engine.TestMoveInput, _test_move),
    league_engine.FIND_TRADES_NAME: _Tool(league_engine.FindTradesInput, _find_trades),
    signals.GET_OWNERSHIP_TRENDS_NAME: _Tool(signals.OwnershipTrendsInput, _get_ownership_trends),
    signals.GET_INJURY_BENEFICIARIES_NAME: _Tool(signals.InjuryBeneficiariesInput, _get_injury_beneficiaries),
    signals.GET_BENCH_POINTS_NAME: _Tool(signals.BenchPointsInput, _get_bench_points),
    player_cards.GET_PLAYERS_NAME: _Tool(player_cards.GetPlayersInput, _get_players),
    pickups.WEIGH_PICKUPS_NAME: _Tool(pickups.WeighPickupsInput, _weigh_pickups),
    CHECKIN_BOARD_NAME: _Tool(checkin_board.CheckinBoardInput, _get_checkin_board),
}
assert CHECKIN_TOOL_NAMES | STEERING_TOOL_NAMES | DRAFT_TOOL_NAMES | DIME_ASK_TOOL_NAMES \
    | LEAGUE_ENGINE_TOOL_NAMES | SIGNAL_TOOL_NAMES | PLAYER_CARD_TOOL_NAMES | PICKUP_TOOL_NAMES \
    | {CHECKIN_BOARD_NAME} == set(_REGISTRY), "every defined tool needs a handler, and vice versa"


@dataclass(frozen=True)
class ToolOutcome:
    content: str
    is_error: bool


# An instant written with its offset: "2026-11-17T19:30:00+00:00", "2026-11-17 19:30:00Z"
_INSTANT = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})")


def in_eastern(value: Any) -> Any:
    """A tool's result with every instant in it moved to US Eastern, the NBA's clock and the
    one the prompt says tool results speak: a news item's published_at or a move's `at`
    (stored and returned in UTC) reach the model as Eastern times, so it never labels a UTC
    clock ET (the agent applies it to what the model reads). Dates, wall times ("19:30") and
    naive datetimes are left as they are; so is everything that isn't a datetime or a string."""
    if isinstance(value, datetime):
        return value.astimezone(EASTERN).isoformat() if value.tzinfo is not None else value
    if isinstance(value, str):
        if len(value) > 40 or not _INSTANT.fullmatch(value):
            return value
        try:
            at = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
        return at.astimezone(EASTERN).isoformat()
    if isinstance(value, dict):
        return {k: in_eastern(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [in_eastern(v) for v in value]
    return value


async def run_tool(
    name: str,
    raw_input: Any,
    *,
    ctx: ToolContext | None = None,
    allowed: frozenset[str] | None = None,
) -> ToolOutcome:
    """Validate and run one tool call. Failures come back as `is_error` results for
    the model to read, never as exceptions: one bad lookup should not sink the answer.

    `allowed` is the calling endpoint's toolset; a name outside it is unknown even
    if another endpoint defines it."""
    tool = _REGISTRY.get(name) if allowed is None or name in allowed else None
    if tool is None:
        return ToolOutcome(f"Unknown tool: {name}", is_error=True)
    try:
        args = tool.input_model.model_validate(raw_input)
    except ValidationError as exc:
        problems = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'input'}: {e['msg']}" for e in exc.errors())
        return ToolOutcome(f"Invalid input: {problems}", is_error=True)
    try:
        result = await tool.handler(args, ctx)
    except AppError as exc:
        # Service-named failures (PLAYER_NOT_FOUND, ...) are meant to be read
        return ToolOutcome(exc.message, is_error=True)
    except Exception:
        get_logger().exception("ai_tool_failed", tool=name)
        return ToolOutcome("The lookup failed", is_error=True)
    return ToolOutcome(json.dumps(result, default=str), is_error=False)
