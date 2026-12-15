"""
The agent's fantasy logic (the CV AI plan, § 5): the two tools that answer "what if"
and "who should I stream", over the projection and the planners the Week desk uses.

- `project_matchup`: today's matchup projection with roster moves applied. The
  matchup read (`MatchupService.get_matchup_by_team_id`) carries each player's
  per-game value and line; this module turns the roster into `SidePlayer`s with
  their games per day off the season calendar, resolves the adds by NBA id, picks
  the drop when an add has none and the roster is full (the daily swap's rule), and
  scores before and after with `services.matchup_projection`; in a points league the
  features service prices each game on the pricing engine (`services.matchup_whatif`).
- `plan_streams`: the joint plan for one to three streamed spots over the days left
  (`services.multi_stream_planner`, built as the stream lanes build theirs), under
  a value function of the agent's choosing (`services.stream_value`): the league's
  own measure, one category, or the matchup's close categories.

Timing (the ESPN rules the lanes follow): the fantasy day rolls over at 3 AM ET; a
move made after the day's first tip-off counts from the next day. Every id the
tools take or return is an NBA player id; provider ids never leave the server.

Known simplification (v1): lineup slots are ignored, as in the matchup projection
-- every counting player is assumed to start every game he has.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Literal, Mapping, Optional, Sequence

from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.compute import run_cpu
from core.errors import AppError
from core.logging import get_logger
from db.base import run_db
from db.models.nba.games import Game
from db.models.nba.player_season_stats import PlayerSeasonStats
from db.models.nba.players import Player
from schemas.common import ApiStatus, FantasyProvider, LeagueInfo
from schemas.espn import PlayerResp
from services import fantasy_client, matchup_whatif, roster_protection, schedule_service
from services.daily_actions_service import (
    BOARD_WINDOW_DAYS, MIN_SAMPLE_GAMES, DropEvidence, DropValue, season_prices, weigh_drop,
)
from services.espn_service import EspnService, PoolEntry
from services.lineup_editor_service import _roster_slots
from services.lineup_planner import IR_SLOT_ID, OUT_STATUSES
from services.matchup_projection import (
    DropCandidate,
    Move,
    MoveInvalid,
    SidePlayer,
    apply_moves,
    category_projection,
    choose_drop,
    games_counted,
    points_projection,
)
from services.matchup_odds import points_chance
from services.matchup_service import MatchupService
from services.player_service import _normalize_name
from services.player_value_service import PlayerValueService
from services.providers import get_provider_adapter
from services.providers.identity import nba_ids_by_espn_id
from services.scheduled_pickup_service import et_at
from services.scoring.category_rank import compute_category_scores
from services.scoring.category_value import rankable_categories
from services.scoring.models import CategoryTeamScoreData, StatLine
from services.steering import LaneSteer, holds_for, lane_steer
from services.stream_lane_service import (
    DayValues,
    LaneDay,
    PoolPlayer,
    StreamLaneService,
    _days,
    _pending_pickups,
    active_slots,
    first_open_period,
    lane_budget,
    lane_day_values_soft,
    lane_problem,
    pool_night,
    solve_lanes,
)
from services.stream_value import (
    LEAGUE,
    MATCHUP,
    VALUE_KINDS,
    VALUE_LABELS,
    category_rate,
    matchup_weights,
    pool_stds,
    signed_margin,
    weighted_category_value,
)
from utils.espn_helpers import normalize_nba_abbrev

log = get_logger("ai.fantasy")

MAX_MOVES = 6
MAX_SPOTS = 3
MAX_NAMED = 30
# Free agents the planner sees: the best under the value function (`_pool_cut`), plus the ones named.
POOL_CAP = 80
NBA_TEAMS = 30
# What the add's value and line are read over when the matchup read has none for him.
ADD_LINE_DAYS = 7
MATCHUP_DAYS = 14


# ------------------------------- inputs ------------------------------- #


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MoveInput(_Input):
    add: Optional[int] = Field(None, gt=0, description="NBA player_id to add")
    drop: Optional[int] = Field(None, gt=0, description="NBA player_id to drop")
    day: Optional[int] = Field(None, ge=0, le=13)

    @model_validator(mode="after")
    def _something_moves(self) -> "MoveInput":
        if self.add is None and self.drop is None:
            raise ValueError("a move needs an add, a drop, or both")
        if self.add is not None and self.add == self.drop:
            raise ValueError("a move can't add and drop the same player")
        return self


class ProjectMatchupInput(_Input):
    team_id: int = Field(..., gt=0, lt=2**31)
    moves: list[MoveInput] = Field(..., min_length=1, max_length=MAX_MOVES)
    window: Literal["season", "last_7", "last_14", "last_30"] = "season"


ValueKind = Literal["league", "matchup", "pts", "reb", "ast", "stl", "blk", "fg3m"]
assert set(ValueKind.__args__) == set(VALUE_KINDS)


class PlanStreamsInput(_Input):
    team_id: int = Field(..., gt=0, lt=2**31)
    value: ValueKind = LEAGUE
    spots: int = Field(1, ge=1, le=MAX_SPOTS)
    holders: list[int] = Field(default_factory=list, max_length=MAX_SPOTS)
    candidates: list[int] = Field(default_factory=list, max_length=MAX_NAMED)


# ------------------------------- the tool definitions ------------------------------- #


_TEAM_ID = {"type": "integer", "description": "One of the user's team_ids"}
_NBA_ID = {"type": "integer", "description": "NBA player_id"}

PROJECT_MATCHUP: dict[str, Any] = {
    "name": "project_matchup",
    "description": (
        "What the team's current matchup projection becomes with roster moves applied. Each "
        "move adds a player, drops one, or both, on a matchup day (0 = the matchup's first day; "
        "`today` and `first_open_day` say where the week stands). A dropped player stops "
        "counting from that day and an added player counts from it, each for the games his NBA "
        "team has left; a day earlier than the first open one is moved to it, as ESPN would. "
        "An add with no drop on a full roster gets the drop the rule picks (the player whose "
        "games left are worth the least), which `moves` reports. Several moves apply in day "
        "order to one roster, so a player one move adds can be dropped by a later one (a "
        "stream). Returns the projection before and after: points, or in a categories league "
        "categories won plus each category's projected totals, the leader and whether the moves "
        "flip it. In a points league every game left is priced at the pricing engine's expected "
        "points (both sides alike; each move's points beside its games, and the win chance before "
        "and after), so the before figures can differ from get_matchup's projected scores; "
        "`assumes` says how it was priced. Assumes every counting player starts every game he has."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "team_id": _TEAM_ID,
            "moves": {
                "type": "array", "minItems": 1, "maxItems": MAX_MOVES,
                "description": "The moves to apply, each with an add, a drop, or both",
                "items": {
                    "type": "object",
                    "properties": {
                        "add": {**_NBA_ID, "description": "NBA player_id to add (a free agent)"},
                        "drop": {**_NBA_ID, "description": "NBA player_id to drop (on the roster, or added by an earlier move)"},
                        "day": {"type": "integer", "minimum": 0, "maximum": 13,
                                "description": "The matchup day the move counts from (default: the first open day)"},
                    },
                    "additionalProperties": False,
                },
            },
            "window": {"type": "string", "enum": ["season", "last_7", "last_14", "last_30"],
                       "description": "The window the roster's per-game values are averaged over (default season)"},
        },
        "required": ["team_id", "moves"],
        "additionalProperties": False,
    },
}

PLAN_STREAMS: dict[str, Any] = {
    "name": "plan_streams",
    "description": (
        "The best streaming plan for one to three roster spots over the days left in the "
        "matchup: who should hold each spot on each day, the switches to make and when, within "
        "the league's add limits and waiver rules (ESPN leagues only). `value` is what a player "
        "is worth per game: 'league' (the league's own measure, as get_matchup values players), "
        "one counting category ('blk' to stream for blocks), or 'matchup' (in a categories "
        "league, the category value re-weighted toward the categories the projected matchup is "
        "close in, so a runaway category counts little and a dead heat counts most; `weights` "
        "shows them). `holders` names the roster players whose spots are streamed; by default "
        "the plan streams the `spots` players the drop rule would give up first. `candidates` "
        "are free agents the plan must consider besides the best ones it reads itself. Returns "
        "the holders, each day's holder per spot with his value that day, the switches in day "
        "order (day 0 = today's, to make now), and the plan's value against keeping the holders. "
        "Values are per game under `value`, not fantasy points, unless value is 'league' in a "
        "points league."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "team_id": _TEAM_ID,
            "value": {"type": "string", "enum": list(VALUE_KINDS),
                      "description": "What a player is worth per game (default 'league')"},
            "spots": {"type": "integer", "minimum": 1, "maximum": MAX_SPOTS,
                      "description": "How many roster spots to stream (default 1); ignored when holders are named"},
            "holders": {"type": "array", "items": _NBA_ID, "maxItems": MAX_SPOTS,
                        "description": "Roster players whose spots to stream (default: the drop rule's picks)"},
            "candidates": {"type": "array", "items": _NBA_ID, "maxItems": MAX_NAMED,
                           "description": "Free agents the plan must consider"},
        },
        "required": ["team_id"],
        "additionalProperties": False,
    },
}

AGENT_FANTASY_TOOLS: list[dict[str, Any]] = [PROJECT_MATCHUP, PLAN_STREAMS]

LABELS: dict[str, str] = {
    "day": "Day", "date": "Date", "add": "Add", "add_team": "Add team", "add_games": "Add games",
    "add_points": "Add pts", "drop": "Drop", "drop_team": "Drop team", "drop_games": "Drop games",
    "drop_points": "Drop pts", "drop_chosen": "Drop by rule",
    "projected_you_after": "Proj you after", "leader_after": "Leader after", "flips": "Flips",
    "spot": "Spot", "value": "Value", "switch": "Switch", "games_left": "Games left",
    "value_per_game": "Per game", "chosen_by": "Chosen by", "margin": "Margin", "weight": "Weight",
    "drop_name": "Drop", "add_name": "Add", "availability": "Available",
}


# ------------------------------- shared lookups ------------------------------- #


@dataclass(frozen=True)
class _Identity:
    nba_id: int
    name: str
    espn_id: Optional[int]
    team: Optional[str]


def _identities(nba_ids: Sequence[int]) -> dict[int, _Identity]:
    """Name, ESPN id and current NBA team (the season's latest stats row) for NBA ids."""
    if not nba_ids:
        return {}
    ids = sorted(set(nba_ids))
    players = {p.id: p for p in Player.select(Player.id, Player.name, Player.espn_id).where(Player.id.in_(ids))}
    teams: dict[int, str] = {}
    latest = PlayerSeasonStats.latest_per_player(PlayerSeasonStats.available_season())
    for row in latest.where(PlayerSeasonStats.player.in_(ids)):
        if row.team_id:
            teams[row.player_id] = normalize_nba_abbrev(row.team_id)
    return {pid: _Identity(pid, p.name, p.espn_id, teams.get(pid)) for pid, p in players.items()}


def _first_open_day(today: date, today_index: int, now: datetime) -> int:
    """The first matchup day a move made now counts for: today until its first tip-off, then tomorrow."""
    tip = Game.get_earliest_game_time_on_date(today)
    return today_index + 1 if tip is not None and now >= et_at(today, tip) else today_index


# The matchup days (0-based) from a day on that a team plays, off the calendar the projection reads
_game_days = matchup_whatif.game_days


def _drop_evidence(league_info: LeagueInfo, espn_ids: list[int]) -> DropEvidence:
    scoring = PlayerValueService.scoring_for(league_info)
    return DropEvidence(
        games=PlayerValueService.rolling_games_by_espn_id(espn_ids, BOARD_WINDOW_DAYS),
        projected=PlayerValueService.projected_value_by_espn_id(scoring, espn_ids, days=BOARD_WINDOW_DAYS),
        season=season_prices(scoring, espn_ids),
    )


async def _evidence_for(league_info: LeagueInfo, espn_ids: list[int]) -> Optional[DropEvidence]:
    """The roster's samples and projections (ESPN leagues); None when the lookup fails, never a failure."""
    if league_info.provider != FantasyProvider.ESPN or not espn_ids:
        return None
    try:
        return await run_db("ai.drop_evidence", _drop_evidence, league_info, espn_ids)
    except Exception as exc:
        log.warning("ai_drop_evidence_unavailable", error=str(exc))
        return None


# The injury slots, which a healthy add can't take: ESPN's IR, Yahoo's IL and IL+.
INJURY_SLOTS = ("IR", "IL", "IL+")


def _roster_room(team: Any, roster: Sequence[Any]) -> int:
    """Open active roster spots: the league's slots less the injury ones, less the players not in one;
    none when the slots are unknown."""
    slots = _roster_slots(team)
    total = sum(int(n or 0) for name, n in slots.items() if str(name).upper() not in INJURY_SLOTS)
    active = sum(1 for p in roster if (p.lineup_slot or "").upper() not in INJURY_SLOTS)
    return max(0, total - active) if total else 0


async def _availability(league_info: LeagueInfo, espn_ids: list[int]) -> dict[int, PoolEntry]:
    """How the provider's pool sees the adds right now (ESPN); {} when unknown, never a failure."""
    if league_info.provider != FantasyProvider.ESPN or not espn_ids:
        return {}
    try:
        return await EspnService.get_player_pool_entries(league_info, espn_ids)
    except Exception as exc:
        log.warning("ai_add_availability_unavailable", error=str(exc))
        return {}


def _availability_of(entry: Optional[PoolEntry], own_team_id: int) -> Optional[str]:
    if entry is None or entry.status is None:
        return None
    if entry.status == "FREEAGENT":
        return "free agent"
    if entry.status == "WAIVERS":
        return f"on waivers until {entry.waivers_until}" if entry.waivers_until else "on waivers"
    if entry.on_team_id == own_team_id:
        return "on your roster"
    return "on another team's roster"


# ------------------------------- project_matchup ------------------------------- #


# Whether the projection counts a roster player: off IR and not injured (the provider builds' rule)
_counts = matchup_whatif.counts


def _add_values(scoring: Any, adds: Sequence[_Identity]) -> dict[int, tuple[Optional[float], Optional[str], Optional[StatLine]]]:
    """Each add's per-game value and its source under the league's scoring, and his per-game line
    (last `ADD_LINE_DAYS` days, last season's before the season has them), by NBA id."""
    by_espn = [a for a in adds if a.espn_id is not None]
    by_name = [a for a in adds if a.espn_id is None]
    values: dict[int, tuple[Optional[float], Optional[str]]] = {}
    lines: dict[int, Optional[StatLine]] = {}
    if by_espn:
        ids = [a.espn_id for a in by_espn]
        valued = PlayerValueService.avg_points_for(scoring, espn_ids=ids)
        rolling = PlayerValueService.rolling_lines_by_espn_id(ids, ADD_LINE_DAYS)
        baseline = PlayerValueService.baseline_lines_by_espn_id([e for e in ids if rolling.get(e) is None])
        for a in by_espn:
            v = valued.get(a.espn_id)
            values[a.nba_id] = (v.value, v.source) if v is not None else (None, None)
            lines[a.nba_id] = rolling.get(a.espn_id) or baseline.get(a.espn_id)
    if by_name:
        names = [(a.name, a.team or "") for a in by_name]
        valued = PlayerValueService.avg_points_for(scoring, names=names)
        rolling = PlayerValueService.rolling_lines_by_name(names, ADD_LINE_DAYS)
        baseline = PlayerValueService.baseline_lines_by_name(names)
        for a in by_name:
            key = _normalize_name(a.name)
            v = valued.get(key)
            values[a.nba_id] = (v.value, v.source) if v is not None else (None, None)
            lines[a.nba_id] = rolling.get(key) or baseline.get(key)
    return {pid: (*values[pid], lines.get(pid)) for pid in values}


async def project_matchup(user_id: int, team: Any, league_info: LeagueInfo, args: ProjectMatchupInput,
                          now: Optional[datetime] = None, *, caller: str = "project_matchup") -> dict[str, Any]:
    """Each game is priced by the features service (`services.matchup_whatif`, both sides alike): in a
    points league at the pricing engine's expected points, in a category league as the night's line
    times the chance he plays it (each category's totals, the records and the races' win chance).
    Python's figures (each game at the player's average or average line, the matchup read's own
    projection of the opponent) are the fallback."""
    now = now or datetime.now(timezone.utc)
    resp = await MatchupService.get_matchup_by_team_id(user_id, team.team_id, args.window)
    md = resp.data
    if md is None:
        return {"team_id": team.team_id, "projection": None, "note": resp.message or "No current matchup"}
    today = schedule_service.get_nba_today()
    week = schedule_service.get_current_matchup(today)
    if week is None:
        return {"team_id": team.team_id, "projection": None, "note": "No matchup on the calendar today"}
    today_index: int = week["current_day_index"]
    last_day = (week["end_date"] - week["start_date"]).days
    first_open = await run_db("ai.first_open_day", _first_open_day, today, today_index, now)
    if first_open > last_day:
        return {"team_id": team.team_id, "projection": None,
                "note": "The matchup has no day left a move made now could count for"}
    provider = league_info.provider
    scoring = await run_db("ai.scoring", PlayerValueService.scoring_for, league_info, team.team_id)
    categories = scoring.categories if md.scoring_format == "categories" and scoring.categories is not None else None

    roster = [SidePlayer(p.nba_player_id, p.name, p.team, float(p.avg_points or 0.0),
                         _game_days(week, p.team, today_index), _counts(p, provider), p._avg_line)
              for p in md.your_team.roster]
    by_nba = {p.player_id: p for p in roster if p.player_id is not None}
    # The players in an injury slot: dropping one frees no active spot, so the rule never picks him
    on_ir = {p.nba_player_id for p in md.your_team.roster
             if p.nba_player_id is not None and (p.lineup_slot or "").upper() in INJURY_SLOTS}
    espn_ids = {p.nba_player_id: p.player_id for p in md.your_team.roster if p.nba_player_id is not None} \
        if provider == FantasyProvider.ESPN else {}
    sources = {p.nba_player_id: p._value_source for p in md.your_team.roster if p.nba_player_id is not None}
    # The players the user protected (the roster lock): never a drop, so the rule passes over them
    # and a move naming one is refused in words that say what to do instead
    protected_espn = await roster_protection.ids_soft(team.team_id) if espn_ids else frozenset()
    protected = {pid for pid, eid in espn_ids.items() if eid in protected_espn}

    # The adds, resolved by NBA id
    add_ids = [m.add for m in args.moves if m.add is not None]
    identities = await run_db("ai.identities", _identities, add_ids) if add_ids else {}
    missing = [pid for pid in add_ids if pid not in identities]
    if missing:
        raise AppError("PLAYER_NOT_FOUND", f"No NBA player with id {missing[0]}")
    # One player counts for one side: the opponent's player added would count for both
    theirs = {p.nba_player_id for p in md.opponent_team.roster if p.nba_player_id is not None}
    if mine := next((who for pid, who in identities.items() if pid in theirs), None):
        raise AppError("AI_MOVE_INVALID", f"{mine.name} is on your opponent's roster, so this matchup's what-if "
                                          "can't add him: he would count for both sides")
    valued = await run_db("ai.add_values", _add_values, scoring, list(identities.values())) if identities else {}
    entries = await _availability(league_info, [who.espn_id for who in identities.values() if who.espn_id is not None])
    adds: dict[int, SidePlayer] = {}
    availability: dict[int, Optional[str]] = {}
    assumes: list[str] = [
        "Every counting player (off IR, not injured) starts every game he has, as in the matchup projection.",
    ]
    for pid, who in identities.items():
        value, source, line = valued.get(pid, (None, None, None))
        if who.team is None:
            assumes.append(f"{who.name}'s NBA team is unknown to Court Vision, so he is projected for no games.")
        if value is None:
            assumes.append(f"Court Vision has no per-game value for {who.name}; he is projected at 0 per game.")
        adds[pid] = SidePlayer(pid, who.name, who.team or "", float(value or 0.0),
                               _game_days(week, who.team, today_index), True, line)
        status = _availability_of(entries.get(who.espn_id) if who.espn_id is not None else None, md.your_team.team_id)
        availability[pid] = status
        if status == "on another team's roster":
            assumes.append(f"{who.name} is on another team's roster: this is a what-if, not a move you can make.")
        elif status is not None and status.startswith("on waivers"):
            assumes.append(f"{who.name} is {status}: he can be claimed, not added outright.")
    if adds:
        assumes.append("Added players are assumed healthy and starting; check get_player_status before relying on one.")

    # The moves in day order, the drop chosen where an add has none and the roster is full
    evidence = await _evidence_for(league_info, [espn_ids[pid] for pid in by_nba if pid in espn_ids])
    room = _roster_room(team, md.your_team.roster)
    holdings: dict[int, SidePlayer] = dict(by_nba)
    weighed: dict[int, Optional[DropValue]] = {}
    for pid, p in by_nba.items():
        # `evidence` is keyed by ESPN id; a Yahoo roster has none, and the board's values stand
        weighed[pid] = weigh_drop(espn_ids.get(pid, pid), p.value, sources.get(pid), evidence if pid in espn_ids else None)
    planned: list[tuple[int, MoveInput]] = []
    for m in args.moves:
        day = first_open if m.day is None else m.day
        if day > last_day:
            raise AppError("AI_MOVE_INVALID", f"Day {m.day} is after the matchup's last day ({last_day})")
        if day < first_open:
            assumes.append(f"A move for day {day} counts from day {first_open}, the first a move made now can count for.")
            day = first_open
        planned.append((day, m))
    planned.sort(key=lambda dm: dm[0])
    moves: list[Move] = []
    chosen: dict[int, str] = {}
    claimed: set[int] = set()        # the pure drops an add listed earlier the same day takes the spot of
    passed_over: set[str] = set()    # the protected players the rule would otherwise have weighed

    def spoken_for(i: int) -> set[int]:
        """The holdings a later move drops itself, so the rule leaves them be. A drop that comes after
        a re-add of the same player is of that re-add, not of the holding."""
        out: set[int] = set()
        re_added: set[int] = set()
        for _, later in planned[i + 1:]:
            if later.drop is not None and later.drop not in re_added:
                out.add(later.drop)
            if later.add is not None:
                re_added.add(later.add)
        return out

    def room_later(i: int, day: int) -> bool:
        """A drop of an active player listed later the same day opens a spot this add can take."""
        for j in range(i + 1, len(planned)):
            later_day, later = planned[j]
            if later_day != day:
                break
            if later.add is None and later.drop is not None and later.drop not in on_ir and j not in claimed:
                claimed.add(j)
                return True
        return False

    for i, (day, m) in enumerate(planned):
        add = adds.get(m.add) if m.add is not None else None
        drop_id = m.drop
        if drop_id is not None and drop_id not in holdings:
            name = identities[drop_id].name if drop_id in identities else f"player {drop_id}"
            raise AppError("AI_MOVE_INVALID", f"{name} is not on the roster on day {day}")
        if drop_id is not None and drop_id in protected:
            raise AppError("AI_MOVE_INVALID", roster_protection.dime_words(holdings[drop_id].name))
        if add is not None and add.player_id in holdings:
            raise AppError("AI_MOVE_INVALID", f"{add.name} is already on the roster on day {day}")
        if add is not None and drop_id is None:
            if room > 0:
                room -= 1
                assumes.append(f"{add.name} takes an open roster spot on day {day}; nobody is dropped.")
            elif room_later(i, day):
                assumes.append(f"{add.name} takes the spot a drop later on day {day} opens.")
            else:
                # The rule picks among the active players no later move drops itself
                reserved = spoken_for(i)
                candidates = []
                for pid, p in holdings.items():
                    if pid in on_ir or pid in reserved:
                        continue
                    if pid in protected:
                        passed_over.add(p.name)
                        continue
                    w = weighed.get(pid)
                    candidates.append(DropCandidate(p, w.value if w else None, bool(w and w.projected),
                                                    bool(w and w.season)))
                choice = choose_drop(candidates, day=day, last_day=last_day)
                if choice is None:
                    raise AppError("AI_MOVE_INVALID", "The roster is full and nobody on it can be dropped by the rule; name the drop"
                                   + (" (the protected players are never a drop)" if passed_over else ""))
                drop_id = choice.candidate.player.player_id
                chosen[len(moves)] = (
                    f"the rule's drop: the roster's lowest rest-of-season price, "
                    f"{choice.candidate.weighed:.1f} a game ({choice.games_lost} game(s) left this matchup)"
                    if choice.candidate.season else
                    f"the rule's drop: {choice.games_lost} game(s) left at "
                    f"{choice.candidate.weighed:.1f} per game"
                    + (" (his season projection)" if choice.candidate.projected else "")
                )
        elif add is not None and drop_id in on_ir:
            dropped = holdings[drop_id].name
            if room > 0:
                room -= 1
                assumes.append(f"{add.name} takes an open roster spot on day {day}; dropping {dropped} from IR frees none.")
            elif room_later(i, day):
                assumes.append(f"{add.name} takes the spot a drop later on day {day} opens; "
                               f"dropping {dropped} from IR frees none.")
            else:
                raise AppError("AI_MOVE_INVALID", f"{dropped} is on IR, so dropping him frees no active spot for "
                                                  f"{add.name}; name an active player to drop")
        if drop_id is not None:
            holdings.pop(drop_id)
            if add is None and drop_id not in on_ir and i not in claimed:
                room += 1
        if add is not None:
            holdings[add.player_id] = add
            weighed[add.player_id] = weigh_drop(add.player_id, add.value, valued.get(add.player_id, (None, None))[1], None)
        moves.append(Move(day, add, drop_id))

    try:
        what_if = apply_moves(roster, moves, last_day=last_day)
    except MoveInvalid as exc:
        raise AppError("AI_MOVE_INVALID", str(exc)) from exc
    before_counted = games_counted(roster, last_day=last_day)

    start = week["start_date"]
    opp_projected = md.opponent_team.projected_score
    priced: Optional[matchup_whatif.WhatIf] = None
    points: dict[str, Any] = {}
    scores = (float(md.your_team.current_score or 0.0), float(md.opponent_team.current_score or 0.0))
    opponent = matchup_whatif.side_of(md.opponent_team.roster, week, today_index, provider)
    if categories is None:
        current = scores[0]
        before = points_projection(current, before_counted)
        after = points_projection(current, what_if.counted)
        priced = await matchup_whatif.what_if(
            league_info, team.team_id, start=start, today=today, last_day=last_day,
            current=scores, you=roster, opponent=opponent,
            moves=moves, python=what_if, python_figures={"before": before, "after": after, "opponent": opp_projected},
            caller=caller, scoring=fantasy_client.scoring_body(scoring))
        if priced is not None:
            before, after, opp_projected = priced.before, priced.after, priced.opponent
            chance = (priced.chance_before, priced.chance_after)
            assumes.append(
                "Each game left is priced at the pricing engine's expected points (the player's line that night "
                "times the chance he plays), both sides alike, so these figures can differ from get_matchup's "
                "projected scores, which count each game at the player's average; a player the engine doesn't "
                "price counts his average for each game.")
        else:
            opp_current = float(md.opponent_team.current_score or 0.0)
            chance = (points_chance(current, opp_current, before, opp_projected),
                      points_chance(current, opp_current, after, opp_projected))
        points = {
            "before": {"you": before, "opponent": opp_projected, "margin": round(before - opp_projected, 2)},
            "after": {"you": after, "opponent": opp_projected, "margin": round(after - opp_projected, 2)},
            "change": round(after - before, 2),
            "win_chance": {"before": _rounded(chance[0]), "after": _rounded(chance[1])},
            "categories": None,
        }

    move_rows = []
    for i, applied in enumerate(what_if.moves):
        if priced is not None:
            add_points, drop_points = priced.moves[i].add_points, priced.moves[i].drop_points
        else:
            add_points = round(applied.add.value * applied.add_games, 2) if applied.add else 0.0
            # a drop who doesn't count was off the projection already: dropping him takes nothing
            drop_points = (round(applied.drop.value * applied.drop_games, 2)
                           if applied.drop and applied.drop.counts else 0.0)
        move_rows.append({
            "day": applied.day,
            "date": start + timedelta(days=applied.day),
            "add": applied.add.name if applied.add else None,
            "add_player_id": applied.add.player_id if applied.add else None,
            "add_team": applied.add.team if applied.add else None,
            "add_games": applied.add_games,
            **({"add_points": add_points} if categories is None and applied.add else {}),
            "availability": availability.get(applied.add.player_id) if applied.add else None,
            "drop": applied.drop.name if applied.drop else None,
            "drop_player_id": applied.drop.player_id if applied.drop else None,
            "drop_team": applied.drop.team if applied.drop else None,
            "drop_games": applied.drop_games,
            **({"drop_points": drop_points} if categories is None and applied.drop else {}),
            "drop_chosen": chosen.get(i),
        })

    out: dict[str, Any] = {
        "team_id": team.team_id,
        "matchup_period": md.matchup_period,
        "start": md.matchup_period_start,
        "end": md.matchup_period_end,
        "today": today_index,
        "first_open_day": first_open,
        "last_day": last_day,
        "scoring": md.scoring_format,
        "window": args.window,
        "moves": move_rows,
    }
    if categories is None:
        out.update(points)
    else:
        cat = md.your_team.categories
        base = CategoryTeamScoreData(totals=dict(cat.totals) if cat else {}, raw=dict(cat.raw) if cat and cat.raw else None)
        opp_totals = {c.key: c.opp for c in (md.projected_category_comparison.items if md.projected_category_comparison else [])}
        before_totals = category_projection(categories, base, before_counted)
        after_totals = category_projection(categories, base, what_if.counted)
        cmp_before = categories.compare(before_totals, opp_totals)
        cmp_after = categories.compare(after_totals, opp_totals)
        priced = await matchup_whatif.what_if(
            league_info, team.team_id, start=start, today=today, last_day=last_day,
            current=scores, you=roster, opponent=opponent, moves=moves, python=what_if,
            python_figures={"record_before": _record(cmp_before), "record_after": _record(cmp_after)},
            caller=caller, base=matchup_whatif.base_of(md), scoring=fantasy_client.scoring_body(scoring))
        cat_chance: Optional[tuple[Optional[float], Optional[float]]] = None
        if priced is not None and priced.categories is not None:
            # the service's totals, both sides priced alike; the league's own rule names each leader
            rows_priced = priced.categories.rows
            opp_totals = {r.key: r.opponent for r in rows_priced}
            cmp_before = categories.compare({r.key: r.you_before for r in rows_priced}, opp_totals)
            cmp_after = categories.compare({r.key: r.you_after for r in rows_priced}, opp_totals)
            cat_chance = (priced.chance_before, priced.chance_after)
            assumes.append(
                "Each game left adds the player's line that night from the pricing engine times the chance he "
                "plays, both sides alike, so these totals can differ from get_matchup's projected totals, which "
                "count each game at the player's average line; a player the engine doesn't price adds his "
                "average line for each game. The win chance comes from how close each category's race is.")
        else:
            priced = None
        rows = []
        for b, a in zip(cmp_before.items, cmp_after.items):
            rows.append({
                "category": b.key, "label": b.label,
                "projected_you": b.you, "projected_you_after": a.you, "projected_opponent": b.opp,
                "leader": b.winner, "leader_after": a.winner, "flips": a.winner != b.winner,
                "is_rate": b.is_rate, "lower_is_better": not b.higher_is_better,
            })
        out.update({
            "before": {"you": cmp_before.wins, "opponent": cmp_before.losses, "ties": cmp_before.ties},
            "after": {"you": cmp_after.wins, "opponent": cmp_after.losses, "ties": cmp_after.ties},
            "change": cmp_after.wins - cmp_before.wins,
            **({"win_chance": {"before": _rounded(cat_chance[0]), "after": _rounded(cat_chance[1])}}
               if cat_chance else {}),
            "categories": rows,
        })
        if any(p.line is None for p, g in before_counted if p.counts and g):
            assumes.append("Some roster players have no per-game line in this read; they add nothing to the category totals.")
    if passed_over:
        assumes.append(f"The rule's drop passed over {_names(passed_over)}: protected by the user, never a drop.")
    out["assumes"] = assumes
    out["labels"] = LABELS
    return out


def _record(cmp: Any) -> str:
    """A category record as wins-losses-ties."""
    return f"{cmp.wins}-{cmp.losses}-{cmp.ties}"


def _rounded(chance: Optional[float]) -> Optional[float]:
    return round(chance, 3) if chance is not None else None


def _names(names: Iterable[str]) -> str:
    """Names in a sentence, in alphabetical order: "A", "A and B", "A, B and C"."""
    ordered = sorted(names)
    return ordered[0] if len(ordered) == 1 else ", ".join(ordered[:-1]) + " and " + ordered[-1]


# ------------------------------- plan_streams ------------------------------- #


def _is_out(injury_status: Optional[str]) -> bool:
    return (injury_status or "ACTIVE").upper() in OUT_STATUSES


def _rehold_after(acq: Any) -> int:
    """Days before a dropped player can hold a spot again (`stream_lane_service.rehold_after_for`
    without its cap: the joint planner handles any gap)."""
    hours = 24 if acq is None or acq.waiver_hours is None else acq.waiver_hours
    return 1 if hours <= 0 else 1 + math.ceil(hours / 24)


async def _read_by_ids(league_info: LeagueInfo, espn_ids: list[int]) -> list[PlayerResp]:
    """The free agents and waiver claims among ESPN ids outside the market's read (its most-owned
    players); [] when the read fails, never a failure."""
    if league_info.provider != FantasyProvider.ESPN or not espn_ids:
        return []
    try:
        resp = await EspnService.get_free_agents_by_ids(league_info, espn_ids)
    except Exception as exc:
        log.warning("ai_pool_read_unavailable", error=str(exc))
        return []
    return list(resp.data or []) if resp.status == ApiStatus.SUCCESS else []


async def _named_pool(league_info: LeagueInfo, espn_ids: list[int]) -> list[PoolPlayer]:
    """The candidates named outside the market's read, built as the lanes' pool is."""
    return StreamLaneService._pool_players(await _read_by_ids(league_info, espn_ids))


async def _scheduled_pool(league_info: LeagueInfo, espn_ids: list[int]) -> tuple[list[PoolPlayer], set[int]]:
    """The players scheduled pickups bring in, when outside the market's read: on the roster-to-be
    from their days, the plan needs their games and positions. With the ids of those listed out,
    who count for nothing while out (as an out holder does) but keep a seat and a position. One
    no longer free is absent."""
    players = await _read_by_ids(league_info, espn_ids)
    out = {p.player_id for p in players if _is_out(p.injury_status)}
    pool = [PoolPlayer(p.player_id, p.name, normalize_nba_abbrev(p.team), active_slots(p.valid_positions),
                       0.0 if p.player_id in out else float(p.avg_points or 0.0), p.default_position_id)
            for p in players]
    return pool, out


def _category_lines(espn_ids: list[int]) -> dict[int, Optional[StatLine]]:
    rolling = PlayerValueService.rolling_lines_by_espn_id(espn_ids, BOARD_WINDOW_DAYS)
    baseline = PlayerValueService.baseline_lines_by_espn_id([e for e in espn_ids if rolling.get(e) is None])
    return {e: rolling.get(e) or baseline.get(e) for e in espn_ids}


def _pool_cut(pool: Sequence[PoolPlayer], days: Sequence[LaneDay], keep: frozenset[int] | set[int],
              values: Optional[Mapping[int, float]], day_values: DayValues, steer: LaneSteer) -> list[PoolPlayer]:
    """The free agents the planner sees: the best `POOL_CAP`, plus `keep` (the candidates named and
    the players scheduled pickups bring in).

    Where the plan prices each night (`day_values`: the league value, on a league the live projection
    prices), best is the best night ahead a pickup of him could count for, as the plan itself counts
    it (`pool_night`), from the day his waivers clear; equal nights go to the more points over the
    days. A backup who starts for two nights has a low average and a high price on those nights, and
    a cut on the average would keep him from the prices that would have picked him. Without nightly
    prices best is his value per game, as it always was."""
    def per_game(f: PoolPlayer) -> float:
        return f.value if values is None else float(values.get(f.player_id, 0.0))

    def by_night(f: PoolPlayer) -> tuple[float, float, int]:
        start = 0 if f.available_on is None else max(0, (f.available_on - days[0].nba_date).days)
        nights = [pool_night(f, i, days, values, day_values, steer) for i in range(start, len(days))]
        return (-max(nights, default=0.0), -sum(nights), f.player_id)

    if day_values and values is None:
        ranked = sorted(pool, key=by_night)
    else:
        ranked = sorted(pool, key=lambda f: (-per_game(f), f.player_id))
    return ranked[:POOL_CAP] + [f for f in ranked[POOL_CAP:] if f.player_id in keep]


@dataclass(frozen=True)
class _Valued:
    values: Optional[Mapping[int, float]]        # by ESPN id; None = the board's own values
    kind: str
    weights: list[dict[str, Any]]
    notes: list[str]


def _matchup_values(scoring: Any, margins_by_key: Mapping[str, tuple[float, float, bool]], games: float) -> _Valued:
    """Every pool player's category value re-weighted toward the matchup's close categories."""
    cat_defs = [c for c in rankable_categories(scoring) if not c.is_rate and c.key in margins_by_key]
    if not cat_defs:
        return _Valued(None, LEAGUE, [], ["No counting category of this league is in the matchup read; valued as 'league'."])
    _, pool = PlayerValueService._category_pool(MATCHUP_DAYS)
    if not pool:
        return _Valued(None, LEAGUE, [], ["No player pool is loaded yet; valued as 'league'."])
    keys = [c.key for c in cat_defs]
    margins = {k: signed_margin(*margins_by_key[k]) for k in keys}
    weights = matchup_weights(margins, pool_stds(pool, keys), games)
    scored = compute_category_scores(pool, cat_defs)
    values = {s.row.espn_id: weighted_category_value(s.z, weights) for s in scored if s.row.espn_id is not None}
    rows = [{"category": k, "label": next(c.label for c in cat_defs if c.key == k),
             "margin": round(margins[k], 2), "weight": round(weights[k], 3)} for k in keys]
    return _Valued(values, MATCHUP, rows, [])


def _category_values(key: str, espn_ids: list[int]) -> _Valued:
    lines = _category_lines(espn_ids)
    return _Valued({e: round(category_rate(line, key), 2) for e, line in lines.items()}, key, [], [])


async def plan_streams(user_id: int, team: Any, league_info: LeagueInfo, args: PlanStreamsInput,
                       now: Optional[datetime] = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    adapter = get_provider_adapter(league_info.provider)
    if not adapter.capabilities(league_info).transactions:
        raise AppError("AI_PROVIDER_UNSUPPORTED",
                       "Stream plans need an ESPN league: Court Vision can't plan adds and drops for this provider yet")
    board = await adapter.read_lineup(team.team_id, league_info, fallback_slot_counts=_roster_slots(team))
    period, base_date = StreamLaneService._board_today(board)
    end_period, end_date = StreamLaneService._end_period(board)
    today = (await run_db("ai.lane_today", _days, period, period, period, base_date))[0]
    start = first_open_period(today, now)
    if start > end_period:
        return {"team_id": team.team_id, "plan": None, "note": "The matchup has no day left a pickup could count for"}
    rehold = _rehold_after(board.acquisitions)
    days = await run_db("ai.lane_days", _days, start, end_period, period, base_date)
    pending = await run_db("ai.lane_pending", _pending_pickups, team.team_id)
    pool = await StreamLaneService._pool(league_info, adapter, team.team_id)
    budget = lane_budget(board.acquisitions, days, pending)
    scoring = await run_db("ai.scoring", PlayerValueService.scoring_for, league_info, team.team_id)

    on_board = {p.player_id: p for p in board.players}
    in_pool = {f.player_id: f for f in pool}
    # A player a scheduled pickup brings in is on the roster-to-be from his day (`lane_problem` seats
    # him and counts his position); one outside the market's read is read by his id.
    scheduled = sorted({pk.add_player_id for pk in pending} - on_board.keys() - in_pool.keys())
    scheduled_out: set[int] = set()
    if scheduled:
        extra, scheduled_out = await _scheduled_pool(league_info, scheduled)
        pool = [*pool, *extra]
        in_pool.update({f.player_id: f for f in extra})
    nba_ids = await run_db("ai.nba_ids", nba_ids_by_espn_id, sorted({*on_board, *in_pool, *scheduled}))
    espn_ids = {nba: espn for espn, nba in nba_ids.items()}
    notes: list[str] = []
    for eid in scheduled:
        if eid not in in_pool:
            when = next(pk.nba_date for pk in pending if pk.add_player_id == eid)
            who_ = f"Player {nba_ids[eid]}" if eid in nba_ids else "A player"
            notes.append(f"{who_}, scheduled to be added on {when}, is no longer a free agent the plan can read; "
                         "the plan does not count him on the roster.")

    # A candidate named outside the market's read (ESPN's most-owned free agents) is read by his id
    unread = [nba for nba in args.candidates if nba not in espn_ids]
    if unread:
        known = await run_db("ai.identities", _identities, unread)
        wanted = {who.espn_id: nba for nba, who in known.items()
                  if who.espn_id is not None and who.espn_id not in on_board and who.espn_id not in in_pool}
        extra = await _named_pool(league_info, sorted(wanted))
        pool = [*pool, *extra]
        in_pool.update({f.player_id: f for f in extra})
        nba_ids.update({f.player_id: wanted[f.player_id] for f in extra})
        espn_ids.update({wanted[f.player_id]: f.player_id for f in extra})

    # The value function
    if args.value == LEAGUE:
        valued = _Valued(None, LEAGUE, [], [])
    elif args.value == MATCHUP:
        if not scoring.is_categories:
            valued = _Valued(None, LEAGUE, [], ["'matchup' is a categories-league value; this is a points league, so players are valued as 'league'."])
        else:
            md = (await MatchupService.get_matchup_by_team_id(user_id, team.team_id)).data
            items = md.projected_category_comparison.items if md and md.projected_category_comparison else []
            margins = {c.key: (c.you, c.opp, c.higher_is_better) for c in items}
            games = sum(len(d.teams) for d in days) / NBA_TEAMS
            valued = await run_db("ai.matchup_values", _matchup_values, scoring, margins, games)
    else:
        valued = await run_db("ai.category_values", _category_values, args.value, sorted({*on_board, *in_pool}))
    notes.extend(valued.notes)
    values = valued.values
    if values is not None and scheduled_out:
        values = {**values, **{e: 0.0 for e in scheduled_out}}

    def value_of(espn_id: int, default: float) -> float:
        return default if values is None else float(values.get(espn_id, 0.0))

    # Dime's holds (services/steering.py) steer this plan as they steer the lanes': keeps, blocks, overrides
    steer = lane_steer(await holds_for(team.team_id, base_date), [d.nba_date for d in days])

    def games_of(p: Any) -> int:
        """His NBA team's games left: his whatever today's listing, as the projection's drop rule
        counts them (a player out today may be back; the plan itself values him at nothing while out)."""
        team_ = normalize_nba_abbrev(p.team) if p.team else None
        return sum(1 for d in days if team_ in d.teams)

    # The holders: named, or the drop rule's. A player a scheduled pickup already drops leaves on its day,
    # so his spot is that pickup's to fill, not the plan's.
    leaving = {pk.drop_player_id: pk.nba_date for pk in pending if pk.drop_player_id is not None}
    # A lane drops its spot's player at its first switch: a protected one never holds a planned spot
    protected = await roster_protection.ids_soft(team.team_id)
    holders: list[Any] = []
    chosen_by: dict[int, str] = {}
    if args.holders:
        for nba in args.holders:
            eid = espn_ids.get(nba)
            p = on_board.get(eid) if eid is not None else None
            if p is None:
                raise AppError("AI_NOT_ON_ROSTER", f"Player {nba} is not on this roster")
            if p.lineup_slot_id == IR_SLOT_ID:
                raise AppError("AI_NOT_ON_ROSTER", f"{p.name} is on IR; a streamed spot is an active one")
            if p.player_id in leaving:
                raise AppError("AI_NOT_ON_ROSTER", f"{p.name} is already scheduled to be dropped on {leaving[p.player_id]}")
            if p.player_id in protected:
                raise AppError("AI_PLAYER_PROTECTED", roster_protection.dime_lane_words(p.name))
            if p.player_id not in chosen_by:
                holders.append(p)
                chosen_by[p.player_id] = "named"
    else:
        candidates = [p for p in board.players if p.lineup_slot_id != IR_SLOT_ID and p.player_id not in leaving
                      and p.player_id not in steer.kept and p.player_id not in protected]
        if any(p.player_id in steer.kept for p in board.players):
            notes.append("The drop rule passes over the players your keep holds keep.")
        passed = sorted(p.name for p in board.players if p.player_id in protected)
        if passed:
            notes.append(f"The drop rule passes over {_names(passed)}: protected by the user, never a drop.")
        evidence = await _evidence_for(league_info, [p.player_id for p in candidates])
        ranked = []
        for p in candidates:
            if values is None:
                w = weigh_drop(p.player_id, p.avg_points, p.value_source, evidence)
            else:
                sample = evidence.games.get(p.player_id, 0) if evidence is not None else None
                enough = p.value_source == "baseline" or sample is None or sample >= MIN_SAMPLE_GAMES
                w = DropValue(value_of(p.player_id, p.avg_points), False) if p.value_source is not None and enough else None
            if w is None:
                continue
            games = games_of(p)
            ranked.append((round(w.value * games, 4), games, w.value, p.name, p, w))
        # A lane drops its holder, and a drop is priced on the rest of the season: with the roster
        # priced by the live projection the holders are its lowest prices, whatever is left of this
        # matchup. Without, the players whose games left here cost the least.
        by_season = any(r[5].season for r in ranked)
        ranked.sort(key=(lambda r: (r[2], r[1], r[3])) if by_season else (lambda r: r[:4]))
        for cost, games, value, _name, p, w in ranked[:args.spots]:
            holders.append(p)
            chosen_by[p.player_id] = (
                f"the drop rule: the roster's lowest rest-of-season price, {value:.1f} a game "
                f"({games} game(s) left this matchup)" if w.season else
                f"the drop rule: {games} game(s) left at {value:.1f} per game"
                + (" (his season projection)" if w.projected else ""))
        if not holders:
            raise AppError("AI_NO_HOLDER", "Nobody on the roster can be dropped by the rule; name the holders")
        if len(holders) < args.spots:
            notes.append(f"Only {len(holders)} roster player(s) can be dropped by the rule; the plan streams that many spots.")
    holder_ids = [h.player_id for h in holders]
    for h in holders:
        if _is_out(h.injury_status):
            notes.append(f"{h.name} is listed {h.injury_status} today: the plan counts him for nothing until he is "
                         "dropped, while the rule weighs his games left as his.")

    named: set[int] = set()
    for nba in args.candidates:
        eid = espn_ids.get(nba)
        if eid is None or eid not in in_pool:
            notes.append(f"Player {nba} is not a free agent the plan can take (rostered, out, or unknown).")
        else:
            named.add(eid)
            if eid in steer.no_add:
                notes.append(f"{in_pool[eid].name} has a block hold: the plan won't add him on its days.")
    # The league value prices each night off the live projection, as the lanes do; a value function
    # (a category, the matchup) answers for itself. The whole pool is priced, before the cut below,
    # so the cut is made on those nights and not on an average that hides them. One a scheduled
    # pickup brings in while listed out is not priced: he counts for nothing while out, whatever
    # the projection expects of him.
    nightly = (await lane_day_values_soft(
        league_info, [p.player_id for p in board.players] + [f.player_id for f in pool],
        [d.nba_date for d in days])) if values is None else {}
    day_values = {e: row for e, row in nightly.items() if e not in scheduled_out}
    # The pool the planner sees: the best under the value, plus the candidates named and the players
    # scheduled pickups bring in (the plan's roster-to-be needs their games and positions).
    kept = _pool_cut(pool, days, named | {pk.add_player_id for pk in pending}, values, day_values, steer)
    problem = await run_cpu("ai.lane_problem", lane_problem, board, holder_ids, kept, days, pending, budget, rehold,
                            values, steer, day_values)
    plan = await solve_lanes("ai.plan_lanes", problem, {"caller": "ai_plan_streams"})

    def who(eid: int) -> dict[str, Any]:
        p = on_board.get(eid) or in_pool.get(eid)
        return {"player_id": nba_ids.get(eid), "name": p.name if p else f"player {eid}", "team": p.team if p else None}

    holder_rows = [{
        **who(h.player_id), "slot": h.lineup_slot, "value_per_game": round(value_of(h.player_id, h.avg_points), 2),
        "games_left": games_of(h), "chosen_by": chosen_by[h.player_id],
    } for h in holders]
    plan_rows = []
    for k, spot in enumerate(plan.spots):
        prev = plan.holder_ids[k]
        for i, (day, pid) in enumerate(zip(days, spot)):
            plan_rows.append({"day": i, "date": day.nba_date, "spot": k + 1, **who(pid),
                              "value": round(plan.marginals[k][i], 2), "switch": pid != prev})
            prev = pid
    switch_rows = [{
        "day": s.day, "date": days[s.day].nba_date, "spot": s.spot + 1,
        "drop_player_id": nba_ids.get(s.drop_id), "drop_name": who(s.drop_id)["name"],
        "add_player_id": nba_ids.get(s.add_id), "add_name": who(s.add_id)["name"],
    } for s in plan.switches]
    if not plan.optimal:
        notes.append("The plan is the best found in the time allowed, not a proven optimum.")
    return {
        "team_id": team.team_id,
        "value": args.value,
        "value_kind": valued.kind,
        "value_label": VALUE_LABELS[valued.kind],
        "start": days[0].nba_date,
        "end": end_date,
        "days_left": len(days),
        "adds_left": budget.adds,
        "rehold_after": rehold,
        "holders": holder_rows,
        "plan": plan_rows,
        "switches": switch_rows,
        "projected_value": round(plan.value, 2),
        "hold_value": round(plan.hold_value, 2),
        "gain": round(plan.gain, 2),
        "adds": plan.adds,
        "optimal": plan.optimal,
        "candidates_considered": len(plan.considered),
        "weights": valued.weights or None,
        "notes": notes,
        "labels": LABELS,
    }
