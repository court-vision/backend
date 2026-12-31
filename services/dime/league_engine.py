"""
Dime's read of the Team desk's league engine (the "Dime's new tools and data" audit,
2026-12-07): what the desk computes for an ESPN points league, as three reads.

- `get_league_outlook`: every roster projected under the league's scoring, the playoff,
  title and seed odds, and the user's matchups still to play with a win chance each
  (`services.numbers.league_projection_service.league_projection`, the desk's tape and League view).
- `test_move`: a trade, an add or a drop re-projected for both teams it touches, before and
  after (`services.numbers.league_moves_service.move_test`, the desk's move tester).
- `find_trades`: the trades both teams gain from over a window, best for the user first
  (`services.numbers.league_moves_service.find_trades`, the desk's trade finder).

Nothing here sends a move and nothing new is computed: each read is the desk's own service,
narrowed to what the model needs. The model names players by NBA id; the services take
ESPN ids, so a move is translated on the way in and every ESPN id is taken out of what
comes back. ESPN points leagues only, as the desk; the services refuse anything else with
a message the model reads.

The three definitions sit at the end of the AI desk's chat list only (agent.TOOLS), after
the asks: check-ins and draft notes keep the prefix they had, so the check-ins' cost per
run is unchanged.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator
from typestry import features

from cv_core.errors import BadRequestError
from db.base import run_db
from cv_core.db.models.nba.players import Player
from schemas.common import LeagueInfo

if TYPE_CHECKING:
    from services.leagues.league_reader import LeagueNow

GET_LEAGUE_OUTLOOK_NAME = "get_league_outlook"
TEST_MOVE_NAME = "test_move"
FIND_TRADES_NAME = "find_trades"
LEAGUE_ENGINE_TOOL_NAMES = frozenset({GET_LEAGUE_OUTLOOK_NAME, TEST_MOVE_NAME, FIND_TRADES_NAME})

MAX_SIDE = 4            # schemas.league_moves.LeagueMoveReq's own cap on each list
TRADES_SHOWN = 5
TRADES_MAX = 15

_ID = Field(..., gt=0, lt=2**31)


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LeagueOutlookInput(_Input):
    team_id: int = _ID


class TestMoveInput(_Input):
    team_id: int = _ID
    give: list[int] = Field(default_factory=list, max_length=MAX_SIDE)
    get: list[int] = Field(default_factory=list, max_length=MAX_SIDE)
    add: list[int] = Field(default_factory=list, max_length=MAX_SIDE)
    drop: list[int] = Field(default_factory=list, max_length=MAX_SIDE)
    partner_league_team_id: Optional[int] = Field(None, gt=0, lt=2**31)

    @model_validator(mode="after")
    def _something_moves(self) -> "TestMoveInput":
        if not (self.give or self.get or self.add or self.drop):
            raise ValueError("name at least one player to give, get, add or drop")
        return self


class FindTradesInput(_Input):
    team_id: int = _ID
    window: Literal["this_week", "next_4", "to_playoffs", "playoffs", "rest_of_season"] = "rest_of_season"
    partner_league_team_id: Optional[int] = Field(None, gt=0, lt=2**31)
    limit: int = Field(TRADES_SHOWN, ge=1, le=TRADES_MAX)


_TEAM_ID = {"type": "integer", "description": "One of the user's team_ids"}
_PLAYERS = {"type": "array", "items": {"type": "integer"}, "maxItems": MAX_SIDE}
_PARTNER = {"type": "integer", "description": "The other team's league_team_id (get_league or get_league_outlook)"}

GET_LEAGUE_OUTLOOK: dict[str, Any] = {
    "name": GET_LEAGUE_OUTLOOK_NAME,
    "description": (
        "The season ahead for the team's whole league, as the Team desk projects it: every roster valued "
        "on the live projection under the league's scoring and seated day by day, then the rest of the "
        "season simulated. Each team: standing and record, projected points a week over the rest of the "
        "regular season and over the playoff weeks with its rank in each, projected_wins, playoff_odds, "
        "title_odds (chances from zero to one) and, for the user's team, seed_odds (the chance of each seed, "
        "first seed first). benchmarks place the user's week against the league (median, the playoff line "
        "= the last team in, best). my_matchups: the user's matchups still to play, each with its dates, "
        "the opponent, both projected scores (the current one counts the score so far) and win_chance. "
        "Use it for playoff chances, how strong the team is against the league, and which weeks are close. "
        "ESPN points leagues only."
    ),
    "input_schema": {
        "type": "object",
        "properties": {"team_id": _TEAM_ID},
        "required": ["team_id"],
        "additionalProperties": False,
    },
}

TEST_MOVE: dict[str, Any] = {
    "name": TEST_MOVE_NAME,
    "description": (
        "Test a move against the whole league before anyone makes it: a trade (give the user's players, "
        "get the partner's, with partner_league_team_id), a free agent add, a drop, or a mix, named by NBA "
        "player_id. The Team desk's move tester re-projects the league with the move from the first day "
        "it could count (from_day) and returns, for the user and for a trade partner, the projection "
        "before and after and the change: points a week over the rest of the regular season and the "
        "playoff weeks with their ranks, projected_wins, playoff_odds and title_odds. my_matchups shows "
        "each matchup still to play before and after (projected score and win_chance). Only the trade "
        "partner's roster is fitted for them: left a player over, it drops its least valuable over the "
        "rest of the season, and left short, it picks up the best free agent; the move says who. The "
        "user's roster is never fitted: a move that leaves the user over the roster limit is refused, so "
        "name the user's drop, and a spot the move opens stays open unless you name an add. Each player "
        "carries per_game (points a game under the league's scoring) and season_value (that times his "
        "expected games from the move on). "
        "It values; it never sends anything. Read it before advising on any trade, and before a drop of "
        "someone who matters beyond this week. ESPN points leagues only."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "team_id": _TEAM_ID,
            "give": {**_PLAYERS, "description": "The user's players going to the trade partner"},
            "get": {**_PLAYERS, "description": "The partner's players coming to the user"},
            "add": {**_PLAYERS, "description": "Free agents the user adds"},
            "drop": {**_PLAYERS, "description": "The user's players dropped to waivers"},
            "partner_league_team_id": _PARTNER,
        },
        "required": ["team_id"],
        "additionalProperties": False,
    },
}

FIND_TRADES: dict[str, Any] = {
    "name": FIND_TRADES_NAME,
    "description": (
        "The Team desk's trade finder: one-for-one and two-for-one trades with every other roster (or one, "
        "partner_league_team_id) that both teams gain from over a window, best for the user first. "
        "The window is this matchup, the next four, up to the playoffs, the playoffs, or the rest of the "
        "season (the default). Each "
        "trade: the partner, what the user gives and gets (NBA player_id, team, positions, per_game, "
        "window_value), any free agent added or player dropped to make the rosters fit, and what each "
        "side's lineups gain over the window in total and a week. Every side is counted after the free "
        "agent moves it would make on its own (free_agent_moves are the user's, which come first), so "
        "no trade gets credit for an add the user could make without it. The user's protected players are "
        "never offered. Use it when the user asks what trades to look for; test one with test_move for "
        "the playoff odds. It never sends a trade. ESPN points leagues only."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "team_id": _TEAM_ID,
            "window": {"type": "string",
                       "enum": ["this_week", "next_4", "to_playoffs", "playoffs", "rest_of_season"]},
            "partner_league_team_id": _PARTNER,
            "limit": {"type": "integer", "minimum": 1, "maximum": TRADES_MAX,
                      "description": "How many trades to return, best first (default five)"},
        },
        "required": ["team_id"],
        "additionalProperties": False,
    },
}

LEAGUE_ENGINE_TOOLS: list[dict[str, Any]] = [GET_LEAGUE_OUTLOOK, TEST_MOVE, FIND_TRADES]


# ---- shaping what comes back ----

def without_espn_ids(value: Any) -> Any:
    """The result with every `espn_id` taken out: the model works in NBA ids only."""
    if isinstance(value, dict):
        return {k: without_espn_ids(v) for k, v in value.items() if k != "espn_id"}
    if isinstance(value, list):
        return [without_espn_ids(v) for v in value]
    return value


_BENCHMARK_KEYS = ("you", "rank", "median", "line", "best", "worst", "teams")
_MATCHUP_KEYS = ("matchup", "status", "start", "end", "playoffs", "schedule_incomplete", "opponent",
                 "opponent_league_team_id")


def _benchmark(b: features.Benchmark) -> dict[str, Any]:
    return {k: b[k] for k in _BENCHMARK_KEYS}


def _team_row(t: features.TeamProjection) -> dict[str, Any]:
    row: dict[str, Any] = {k: t[k] for k in (
        "league_team_id", "team_name", "standing", "wins", "losses", "ties", "points_for",
        "regular_season_week", "regular_season_rank", "playoff_week", "playoff_rank",
        "projected_wins", "playoff_odds", "title_odds")}
    if t["mine"]:
        row["mine"] = True
        row["seed_odds"] = t["seed_odds"]
    if t["players_unprojected"]:
        row["players_unprojected"] = t["players_unprojected"]
    return row


def outlook(team_id: int, data: dict[str, Any]) -> dict[str, Any]:
    """The league projection as the model reads it: the user's matchups still to play only
    (get_league has the finished ones), every team's season numbers, no lineup slots."""
    matchups: list[features.MatchupProjection] = data["matchups"]
    bench: features.Benchmarks = data["benchmarks"]
    teams: list[features.TeamProjection] = data["teams"]
    return {
        "team_id": team_id,
        "league_name": data.get("league_name"),
        "today": data.get("today"),
        "projection_as_of": data.get("projection_as_of"),
        "teams_count": data.get("teams_count"),
        "playoff_teams": data.get("playoff_teams"),
        "seed_tiebreaker": data.get("seed_tiebreaker"),
        "current_matchup": data.get("current_matchup"),
        "regular_season_matchups": data.get("regular_season_matchups"),
        "playoff_matchups": data.get("playoff_matchups"),
        "in_playoffs": data.get("in_playoffs"),
        "simulations": data.get("simulations"),
        "benchmarks": {"regular_season": _benchmark(bench["regular_season"]),
                       "playoffs": _benchmark(bench["playoffs"])},
        "teams": [_team_row(t) for t in teams],
        "my_matchups": [{**{k: m[k] for k in _MATCHUP_KEYS}, **_outlook(m)} for m in matchups
                        if m["status"] != "final"],
        "notes": data.get("notes") or [],
    }


def _outlook(side: features.MatchupOutlook | features.MatchupProjection) -> dict[str, Any]:
    return {"projected_you": side["you"], "projected_opponent": side["opponent_score"],
            "win_chance": side["win_chance"]}


def _matchup_change(m: features.MovedMatchup) -> dict[str, Any]:
    return {**{k: m[k] for k in _MATCHUP_KEYS}, "before": _outlook(m["before"]), "after": _outlook(m["after"])}


def tested(team_id: int, data: dict[str, Any]) -> dict[str, Any]:
    matchups: list[features.MovedMatchup] = data["matchups"]
    return without_espn_ids({
        "team_id": team_id,
        "league_name": data.get("league_name"),
        "today": data.get("today"),
        "projection_as_of": data.get("projection_as_of"),
        "from_day": data.get("from_day"),
        "move": data.get("move"),
        "you": data.get("you"),
        "partner": data.get("partner"),
        "my_matchups": [_matchup_change(m) for m in matchups],
        "in_playoffs": data.get("in_playoffs"),
        "simulations": data.get("simulations"),
        "notes": data.get("notes") or [],
    })


def trades(team_id: int, data: dict[str, Any], limit: int) -> dict[str, Any]:
    found: list[features.FoundTrade] = data["trades"]
    return without_espn_ids({
        "team_id": team_id,
        "league_name": data.get("league_name"),
        "today": data.get("today"),
        "projection_as_of": data.get("projection_as_of"),
        "from_day": data.get("from_day"),
        "window": data.get("window"),
        "trades": found[:limit],
        "trades_found": len(found),
        "free_agent_moves": data.get("free_agent_moves") or [],
        "tried": data.get("tried"),
        "both_gain": data.get("both_gain"),
        "complete": data.get("complete"),
        "min_gain_week": data.get("min_gain_week"),
        "protected": data.get("protected") or [],
        "notes": data.get("notes") or [],
    })


# ---- NBA ids in, ESPN ids to the services ----

def _espn_ids(nba_ids: list[int]) -> dict[int, Optional[int]]:
    rows = Player.select(Player.id, Player.espn_id).where(Player.id.in_(nba_ids))
    return {r.id: r.espn_id for r in rows}


async def to_espn(nba_ids: list[int]) -> dict[int, int]:
    """NBA id -> ESPN id for every player the move names; a player ESPN can't be matched to
    is refused naming its player_id, so the model can say who."""
    wanted = sorted(set(nba_ids))
    if not wanted:
        return {}
    found = await run_db("ai.league_engine.espn_ids", _espn_ids, wanted)
    unknown = [n for n in wanted if n not in found]
    if unknown:
        raise BadRequestError("PLAYER_NOT_FOUND", f"No player with player_id {', '.join(map(str, unknown))}")
    unmatched = [n for n in wanted if not found[n]]
    if unmatched:
        raise BadRequestError("LEAGUE_MOVE_BAD_PLAYER",
                       f"ESPN has no player matched to player_id {', '.join(map(str, unmatched))}")
    return {n: found[n] for n in wanted}  # type: ignore[misc]


def in_nba_ids(message: str, espn_to_nba: dict[int, int]) -> str:
    """A service message that names a player by ESPN id ("Player 4432164 isn't on your
    roster"), with the NBA id the model used instead."""
    def swap(match: re.Match[str]) -> str:
        nba = espn_to_nba.get(int(match.group(1)))
        return f"Player {nba}" if nba is not None else match.group(0)
    return re.sub(r"Player (\d+)", swap, message)


# ---- the reads ----

async def get_league_outlook(team_id: int, league_info: LeagueInfo,
                             league_now: Optional[LeagueNow] = None) -> dict[str, Any]:
    from services.numbers.league_projection_service import league_projection

    return outlook(team_id, await league_projection(league_info, league_now=league_now))


async def test_move(team_id: int, league_info: LeagueInfo, args: TestMoveInput,
                    league_now: Optional[LeagueNow] = None) -> dict[str, Any]:
    from services.numbers import league_moves as lm
    from services.numbers.league_moves_service import move_test

    ids = await to_espn([*args.give, *args.get, *args.add, *args.drop])
    move = lm.Move(give=tuple(ids[n] for n in args.give), get=tuple(ids[n] for n in args.get),
                   add=tuple(ids[n] for n in args.add), drop=tuple(ids[n] for n in args.drop),
                   partner=args.partner_league_team_id)
    try:
        data = await move_test(league_info, move, league_now=league_now)
    except BadRequestError as e:
        raise BadRequestError(e.error_code, in_nba_ids(e.message, {v: k for k, v in ids.items()})) from None
    return tested(team_id, data)


async def find_trades(team_id: int, league_info: LeagueInfo, args: FindTradesInput,
                      league_now: Optional[LeagueNow] = None) -> dict[str, Any]:
    from services.numbers.league_moves_service import find_trades as finder

    data = await finder(team_id, league_info, window=args.window, partner=args.partner_league_team_id,
                        league_now=league_now)
    return trades(team_id, data, args.limit)
