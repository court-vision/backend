"""
`get_checkin_board`: everything Dime's first reads used to fetch, in one. The server calls it for a
check-in before the model's first step (`agent.Turn.opening`).

Forty stored check-ins (Dec 2026) opened the same way every time: notes, automations, the
lineup, the matchup with both rosters, the add limits, the free agents, earlier calls and the
news, then the lineup of each day left to see where a pickup's games would land. On Opus 5.6
that was thirty calls and some 63,000 characters a check-in, and it is most of what one costs.
Which reads those are never depends on anything Dime decides, so there is nothing to ask the
model: the server makes them all at once and lays them out small. It is a tool like any other, so
what it hands over is a tool's result (data, whoever wrote the names and headlines in it), and a
turn that starts without it, such as one running the user's ask, can call it.

What is on it (`read`):

- `matchup`, `adds`, `days`: the score, the projected finish, the win chance; the adds left;
  each day left at its best lineup, with the open spots and who has a game and no seat.
- `roster`: a row a player, with what he is expected to score on each day left, his
  rest-of-season price and his status.
- `tonight`: the fill auto-lineup would make now, IR's moves, and the swaps that would raise
  tonight's expected points (which the fill never makes: it only replaces a starter with no game).
- `pickups`: the free agents worth most to this week with every lineup seated again
  (services/dime/pickups.py), and `drops`, who costs least to lose.
- `automations`, `notes`, `decisions`, `news`: the same reads the tools make, less what a
  check-in doesn't use.
- `night` and `moves`, for a check-in that looks back: what each player scored that day and whether it
  counted, and what the latest moves have netted.
- `players`: `get_players` cards for everyone a call is likely to turn on: those the check-in's
  events name, the lanes' and pickups' players, the closest calls in tonight's lineup, the doubtful, the
  best adds and the cheapest drops.

The numbers are the ones the Week desk shows, from the same read and the same service. A part
that can't be read is left out and named in `unread`, so the model knows to ask for it instead of
taking its absence for an answer. NBA player ids only, as in every tool result.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from time import monotonic
from typing import Any, Awaitable, Collection, Iterable, Mapping, Optional, Sequence, cast

from pydantic import BaseModel, ConfigDict, Field
from typestry import features

from services.leagues.owned_teams import OwnedTeamContext
from cv_core.errors import NotFoundError
from cv_core.logging import get_logger
from cv_core.nba_calendar import EASTERN, fantasy_day
from db.base import run_db
from schemas.common import FantasyProvider
from schemas.week_desk import WeekDeskMarketReq, WeekDeskReq
from services.leagues import league_reader
from services.moves import move_ledger
from services.nba import news_service
from services.desks import week_desk
from services.moves import automations
from services.dime import decisions, memory, pickups, player_cards, proposals
from services.leagues.lineup_planner import ACTIVE_SLOT_IDS, BENCH_SLOT_ID
from services.moves.move_ledger_service import query_for_team

log = get_logger("ai.checkin_board")

NAME = "get_checkin_board"
# Dime's own words (its notes and earlier calls): never a source for a number it states
WORDS = ("notes", "decisions")

CARDS = 10
CARD_GAMES = 3
TOP_PICKUPS = 8
CARDED_PICKUPS = 3
CARDED_SWAPS = 2
CLOSE_SWAP = 5.0
CHEAPEST = 4
CARDED_DROPS = 2
SWAPS = 4
DECISIONS = 8
MOVES = 6
MOVE_DAYS = 14
NEWS_HOURS = 36
NEWS_ITEMS = 12
NOTES = 40
# One slow read (most are ESPN's) mustn't cost the board the others: past this it is `unread`
PART_TIMEOUT_S = 25.0



class CheckinBoardInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    team_id: int = Field(..., gt=0, lt=2**31)
    night: Optional[date] = None
    calls_since: Optional[date] = None
    players: list[int] = Field(default_factory=list, max_length=CARDS)


GET_CHECKIN_BOARD: dict[str, Any] = {
    "name": NAME,
    "description": (
        "Everything a check-in starts from, in one read of one team, on the day today says. Tables are rows under "
        "their columns, and points are the league's own, or category value in a categories league. matchup: the "
        "score, the projected finish and the win chance. adds: what is left of the matchup's. days: each day left at its best lineup; "
        "open_spots are lineup spots no game fills, no_seat who plays without one. roster: expected runs over "
        "expected_days, and is what he should score that day, out, what he has scored, or null with no game. "
        "tonight: fill is what auto-lineup would change now, to_ir IR's moves, and swaps the bench players expected "
        "to outscore a starter, which the fill leaves. pickups: free agents by what they add to the week, as "
        "weigh_pickups ranks them. drops: who costs least to lose for the rest of the season, and what this week "
        "loses without him. automations, news, decisions (your earlier calls and the user's answers) and notes (your "
        "own): as get_automations, get_news, get_decisions and recall give them, shorter; a news row is its time, "
        "source, players and headline. players: get_players cards "
        "for the ones a call is likely to turn on. With night (a date): what each player scored that day and whether "
        "it counted, and moves, what the latest adds and drops have netted. unread names a part that couldn't be "
        "read, and what to call for it."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "team_id": {"type": "integer", "description": "One of the user's team_ids"},
            "night": {"type": "string", "description": "A day to look back on, YYYY-MM-DD"},
            "calls_since": {"type": "string",
                            "description": "Earlier calls from this day on, with their reasons (default: the latest)"},
            "players": {"type": "array", "items": {"type": "integer"},
                        "description": "NBA player_ids who must have a card"},
        },
        "required": ["team_id"],
        "additionalProperties": False,
    },
}

CHECKIN_BOARD_TOOLS: list[dict[str, Any]] = [GET_CHECKIN_BOARD]

ROSTER_COLUMNS = ("player_id", "name", "team", "slot", "eligible", "ros_per_game", "expected", "status", "flags")
DAY_COLUMNS = ("day", "you", "opponent", "starts", "open_spots", "no_seat")
DROP_COLUMNS = ("player_id", "name", "ros_per_game", "week_if_dropped")
NIGHT_COLUMNS = ("player_id", "name", "slot", "points", "counted", "ros_per_game")


def _lean(value: Mapping[str, Any]) -> dict[str, Any]:
    """The fields that say something: a null or an empty list costs tokens and tells nothing."""
    return {k: v for k, v in value.items() if v is not None and v != [] and v != {} and v != ""}


def _r(value: Optional[float]) -> Optional[float]:
    return None if value is None else round(float(value), 1)


# ------------------------------- off the week ------------------------------- #


@dataclass(frozen=True)
class WeekRead:
    """The team's week as the desk lays it out at each day's best lineup, and its free agents weighed."""
    week: week_desk.Week
    desk: features.DeskView
    market: features.PoolAnswer
    pool: Sequence[Mapping[str, Any]]
    pool_error: Optional[Exception] = None       # why there are no free agents, when they couldn't be read


async def lay_out(found: week_desk.WithPool, context: Mapping[str, Any]) -> WeekRead:
    """The desk's answer and the market's on one read of the week."""
    week, facts, pool = found.week, found.facts, found.pool
    desk, market = await asyncio.gather(
        week_desk.draw(week, facts, WeekDeskReq(choices=pickups.BEST), None, context),
        week_desk.weigh(week, facts, pool, WeekDeskMarketReq(choices=pickups.BEST), context))
    return WeekRead(week, cast(features.DeskView, desk.desk), cast(features.PoolAnswer, market.market), pool["rows"],
                    found.pool_error)


async def _week(team: OwnedTeamContext) -> WeekRead | week_desk.NoWeek:
    """The no-week on a bye or between matchups. Free agents that can't be read cost the week nothing."""
    found = await week_desk.with_pool(team, "all", need_pool=False)
    if isinstance(found, week_desk.NoWeek):
        return found
    return await lay_out(found, {"team_id": team.team_id, "caller": NAME})


def _names(source: features.WeekSource) -> dict[int, tuple[Optional[int], str]]:
    """ESPN id -> (NBA id, name), everyone of the user's the week names."""
    return {p["id"]: (p["nbaId"], p["name"]) for p in (*source["gone"]["mine"], *source["arriving"], *source["mine"])}


def _cells(desk: features.DeskView) -> dict[int, list[features.GridCell]]:
    """ESPN id -> his cell each day, off the grid's rows."""
    return {row["playerId"]: row["cells"] for row in desk["grid"]["rows"] if row["playerId"] is not None}


def matchup_part(read: WeekRead) -> dict[str, Any]:
    source, grid = read.desk["source"], read.desk["grid"]
    end = source["days"][-1]["date"] if source["days"] else None
    return {
        "period": source["period"], "scoring": source["format"], "last_day": end,
        "you": {"name": source["you"]["name"], "score": _r(grid["now"]["you"]), "projected": _r(grid["projected"]["you"])},
        "opponent": {"name": source["opp"]["name"], "score": _r(grid["now"]["opp"]),
                     "projected": _r(grid["projected"]["opp"])},
        "starts_left": grid["startsLeft"],
    }


def adds_part(read: WeekRead) -> Optional[dict[str, Any]]:
    """The matchup's adds; None where ESPN's limits weren't read."""
    adds = read.desk["adds"]
    if adds is None:
        return None
    return _lean({"used": adds["used"], "limit": adds["total"], "scheduled": adds["scheduled"], "left": adds["room"],
                  "season_left": adds["seasonLeft"],
                  "note": "an add made now counts from day " + str(read.desk["addsFrom"])
                  if read.desk["addsFrom"] is not None else None})


def days_part(read: WeekRead) -> dict[str, Any]:
    """Each day left: both sides' projected points, your starts, the spots no game fills and who has a
    game but no seat, at each later day's best lineup (today as it is set)."""
    source, grid = read.desk["source"], read.desk["grid"]
    names, cells = _names(source), _cells(read.desk)
    first = pickups.first_day(read.week)
    labels = pickups.day_names(read.week)
    rows = []
    for d in range(first, len(labels)):
        benched = [[names[pid][1], _r(row[d]["value"])] for pid, row in cells.items()
                   if pid in names and row[d]["state"] == "upcoming" and row[d]["tag"] in ("SITS", "BENCH")]
        rows.append([labels[d], _r(grid["you"][d]["projected"]), _r(grid["opp"][d]["projected"]),
                     grid["you"][d]["starts"], read.market["open"][d] if d < len(read.market["open"]) else None,
                     benched])
    return {"columns": list(DAY_COLUMNS), "rows": rows}


def _expected(cell: features.GridCell) -> Any:
    """A day of a player's: what he is expected to score, "out", or what he has scored."""
    if cell["state"] in ("live", "final"):
        return f"{_r(cell['value'] or 0)} {cell['state']}"
    if cell["state"] == "out":
        return "out"
    return _r(cell["value"]) if cell["state"] == "upcoming" else None


def _status(row: Mapping[str, Any]) -> Optional[str]:
    """Our verdict where it differs from ESPN's status, else ESPN's when he isn't simply healthy."""
    if row.get("verdict"):
        return f"{row['verdict']} (ours; ESPN says {row.get('injury') or 'healthy'})"
    return None if row.get("injury") in (None, "ACTIVE") else row["injury"]


def roster_part(read: Optional[WeekRead], lineup: Optional[Mapping[str, Any]]) -> Optional[dict[str, Any]]:
    """The roster, a row a player: today's board (`get_lineup`'s view) with the week's days beside it."""
    if read is None and lineup is None:
        return None
    first = pickups.first_day(read.week) if read is not None else 0
    days = pickups.day_names(read.week)[first:] if read is not None else []
    mine = {p["nbaId"]: p for p in read.desk["source"]["mine"] if p["nbaId"] is not None} if read is not None else {}
    cells = _cells(read.desk) if read is not None else {}

    def expected(nba_id: Optional[int]) -> list[Any]:
        player = mine.get(nba_id) if nba_id is not None else None
        return [_expected(c) for c in cells.get(player["id"], ())[first:]] if player is not None else []
    rows = []
    if lineup is not None:
        for p in lineup["players"]:
            flags = [word for word in ("locked", "protected", "pinned") if p.get(word)]
            eligible = "/".join(s for s in p["eligible_slots"] if s not in ("BE", "UT"))
            rows.append([p["player_id"], p["name"], p["team"], p["slot"], eligible, _r(p.get("ros_per_game")),
                         expected(p["player_id"]), _status(p), flags])
    else:
        slots = {row["playerId"]: row["slot"] for row in cast(WeekRead, read).desk["grid"]["rows"]}
        for nba_id, player in mine.items():
            rows.append([nba_id, player["name"], player["team"], slots.get(player["id"]), None, _r(player["season"]),
                         expected(nba_id), player["injury"] if player["injury"] != "ACTIVE" else None, []])
    return {"expected_days": days, "columns": list(ROSTER_COLUMNS), "rows": rows}


def swaps(read: WeekRead, moving: Collection[Optional[int]] = ()) -> list[dict[str, Any]]:
    """Tonight's bench players worth more than a starter they can trade places with (or than a spare
    spot), best first, each player in one swap: the desk's own figure for each (`MoveTarget.gain`).
    `moving`: NBA ids the fill or IR moves already, whose places the lineup as set no longer tells."""
    from services.dime.proposals import POSITION_MAP
    today = read.week.body["today_day"]
    if today is None:
        return []
    names = _names(read.desk["source"])
    benched = {p["player_id"] for p in read.week.body["boards"][today]["players"] if p["lineup_slot_id"] == BENCH_SLOT_ID}
    found = [(t["gain"], int(pid), t) for pid, targets in read.desk["moves"].get(str(today), {}).items()
             if int(pid) in benched for t in targets if t["slot"] in ACTIVE_SLOT_IDS and t["gain"] > 0]
    out: list[dict[str, Any]] = []
    used: set[int] = {pid for pid, (nba_id, _) in names.items() if nba_id is not None and nba_id in moving}
    spare: set[int] = set()
    for gain, pid, target in sorted(found, key=lambda f: (-f[0], f[1], f[2]["slot"])):
        other = target["with"]
        if pid in used or other in used or (other is None and target["slot"] in spare):
            continue
        used |= {pid} if other is None else {pid, other}
        if other is None:
            spare.add(target["slot"])
        out.append(_lean({"start": pickups.who(pid, names), "sit": pickups.who(other, names),
                          "slot": POSITION_MAP[target["slot"]], "gain": gain}))
    return out[:SWAPS]


def tonight_part(read: Optional[WeekRead], lineup: Optional[Mapping[str, Any]]) -> Optional[dict[str, Any]]:
    """The fill as auto-lineup would make it now, IR's moves and the swaps the fill leaves. An empty list
    says there are none; a part missing couldn't be read."""
    if read is None and lineup is None:
        return None
    out: dict[str, Any] = {}
    if lineup is not None:
        out = {"fill": [_lean(m) for m in lineup["fill"]["moves"]], "to_ir": [_lean(m) for m in lineup["to_ir"]],
               "unfilled": [_lean(u) for u in lineup["fill"]["unfilled"]]}
        if not lineup["can_write"]:
            out["blocked"] = lineup["write_blocked_reason"] or "ESPN takes no lineup changes for this team now"
    if read is not None:
        out["swaps"] = swaps(read, {m["player_id"] for part in ("fill", "to_ir") for m in out.get(part, ())})
    return out


def drops_part(read: WeekRead) -> dict[str, Any]:
    """Who costs least to give up for the rest of the season, of those who can be dropped now."""
    refused = {r["id"]: r for r in read.desk["roster"] if r["dropRefusal"] is not None}
    gains = {r["id"]: r["dropGain"] for r in read.desk["roster"]}
    free = [p for p in read.desk["source"]["mine"] if p["id"] not in refused]
    free.sort(key=lambda p: p["season"] if p["season"] is not None else p["avg"])
    return {"columns": list(DROP_COLUMNS),
            "rows": [[p["nbaId"], p["name"], _r(p["season"]), gains.get(p["id"])] for p in free[:CHEAPEST]]}


def night_part(desk: features.DeskView, day: date) -> Optional[dict[str, Any]]:
    """What each of the user's players scored on `day`, from the week that holds it; None when it doesn't."""
    source, grid = desk["source"], desk["grid"]
    index = next((d["index"] for d in source["days"] if d["date"] == day.isoformat()), None)
    if index is None:
        return None
    stood = source["pastLineups"]["you"]
    slots = dict(stood[index] or ()) if index < len(stood) else {}
    names = _names(source)
    seasons = {p["id"]: p["season"] for p in source["mine"]}
    from services.dime.proposals import POSITION_MAP
    rows = []
    for pid, cells in _cells(desk).items():
        cell = cells[index]
        if pid not in names or cell["state"] not in ("final", "live", "dnp"):
            continue
        rows.append([names[pid][0], names[pid][1], POSITION_MAP.get(slots[pid]) if pid in slots else None,
                     "did not play" if cell["state"] == "dnp" else _r(cell["value"]), cell["counts"],
                     _r(seasons.get(pid))])
    rows.sort(key=lambda r: (not r[4], -(r[3] if isinstance(r[3], float) else 0.0)))
    return {"date": day.isoformat(), "you": _r(grid["you"][index]["actual"]), "opponent": _r(grid["opp"][index]["actual"]),
            "columns": list(NIGHT_COLUMNS), "rows": rows}


# ------------------------------- what the tools read ------------------------------- #


def _short(player: Optional[Mapping[str, Any]]) -> Optional[dict[str, Any]]:
    return None if player is None else {"player_id": player["player_id"], "name": player["name"]}


def lane_view(lane: Mapping[str, Any]) -> dict[str, Any]:
    plan = lane.get("plan")
    days = [[d["date"], (d["holder"] or {}).get("name"), _r(d["value"]), *(["switch"] if d["switch"] else [])]
            for d in plan["days"]] if plan else []
    return _lean({
        "lane_id": lane["lane_id"], "status": lane["status"], "reason": lane["reason"],
        "spot_holder": _short(lane["spot_holder"]), "ends": lane["ends"], "next_decision_et": lane["next_decision_at_et"],
        "next_day": lane["next_day"], "plan": days,
        **({"gain": _r(plan["gain"]), "adds": plan["adds"]} if plan else {}),
    })


def automations_part(found: Mapping[str, Any]) -> dict[str, Any]:
    """`get_automations` less its standing words: the policy text, the league's limits (`adds`) and the
    protected players (flagged on the roster) are on the board already."""
    lineup = found["auto_lineup"]
    acting = found.get("autopilot") or {}
    return _lean({
        "first_tip_et": found["first_tip_et"],
        "auto_lineup": _lean({"runs": lineup["runs"], "applies": lineup["applies"], "window_et": lineup["window"],
                              "wrote_today": lineup["today"]}),
        "late_scratch": found["late_scratch"],
        "lanes": [lane_view(lane) for lane in found["lanes"]],
        "pickups": [_lean({**p, "add": _short(p["add"]), "drop": _short(p["drop"])}) for p in found["pickups"]],
        "holds": [_lean({**h, "player": _short(h["player"])}) for h in found["holds"]],
        "asks": found.get("asks"),
        "you": _lean({
            "acting_on": acting.get("acting_on"), "adds_per_day": (acting.get("policy") or {}).get("adds_per_day"),
            "adds_today": acting.get("your_adds_today"), "adds_this_matchup": acting.get("your_adds_this_matchup"),
            "lately": [_lean({k: a[k] for k in ("date", "kind", "outcome", "message")})
                       for a in (acting.get("recent_actions") or [])[:4]],
        }),
        "notes": found["notes"],
    })


def decision_view(d: Mapping[str, Any], *, reasons: bool) -> dict[str, Any]:
    move = d["move"] or {}
    return _lean({
        "date": d["checkin"]["date"], "checkin": d["checkin"]["kind"], "call": d["call"], "area": d["area"],
        "summary": d["summary"], "reason": d["reason"] if reasons else None, "move": move.get("state"),
        "projected": move.get("projection") if reasons else None,
        "user_says": d["verdict"], "user_comment": d["user_comment"],
    })


async def _decisions(user_id: int, team_id: int, since: Optional[date]) -> list[dict[str, Any]]:
    limit = DECISIONS if since is None else 2 * DECISIONS
    found = await decisions.get_decisions(user_id, decisions.GetDecisionsInput(team_id=team_id, since=since, limit=limit))
    return [decision_view(d, reasons=since is not None) for d in found["decisions"]]


async def _notes(user_id: int, team_id: int, today: date) -> list[dict[str, Any]]:
    caller = memory.Caller(user_id=user_id, conversation_id=None, today=today)
    found = await memory.recall(caller, memory.RecallInput(query=None, team_id=team_id, limit=NOTES))
    return [_lean({k: n[k] for k in ("note_id", "kind", "text", "recheck_on", "written_on")}
                  | ({"author": n["author"]} if n["author"] == "user" else {})) for n in found.get("notes", ())]


def _window(windows: Mapping[str, Any], name: str) -> Optional[list[Any]]:
    w = windows.get(name)
    if not w:
        return None
    # A categories league's moves win and lose categories instead of points
    return [w["edge"] if "edge" in w else w.get("net"), "final" if w.get("complete") else "so far"]


async def _moves(team: OwnedTeamContext, today: date) -> Optional[list[dict[str, Any]]]:
    """The team's latest adds and drops, each with what it has netted (add less drop); None where no
    ledger is kept (a Yahoo team)."""
    try:
        q = await query_for_team(team, since=today - timedelta(days=MOVE_DAYS), limit=MOVES)
    except NotFoundError:
        return None
    found = await run_db("ai.checkin_board_moves", move_ledger.read_outcomes, q)
    return [_lean({"date": m["date"], "by": m["source"], "add": _short(m["add"]), "drop": _short(m["drop"]),
                   **{name: _window(m["windows"] or {}, name) for name in ("day", "matchup", "two_weeks")}})
            for m in found["moves"]]


async def _news(ids: Sequence[int], now: datetime) -> list[list[Any]]:
    """The roster's headlines, newest first: when, whose feed, about whom. A carded player's story is on his card."""
    items = await news_service.news_feed(hours=NEWS_HOURS, player_ids=frozenset(ids), limit=NEWS_ITEMS, now=now)
    mine = set(ids)
    return [[f"{i.published_at.astimezone(EASTERN):%a %H:%M} ET" if i.published_at else None, i.source,
             ", ".join(name for pid, name in i.players if pid in mine), i.headline] for i in items]


async def _lineup(team: OwnedTeamContext, league_info: Any) -> dict[str, Any]:
    """Today's lineup, as get_lineup gives it."""
    return await proposals.get_lineup(team, league_info, proposals.GetLineupInput(team_id=team.team_id, day=None),
                                      await league_reader.read(team))


async def _win_chance(team: OwnedTeamContext, user_id: int, league_info: Any) -> dict[str, Any]:
    """The win chance and, in a categories league, the categories, as get_matchup gives them."""
    from services.dime import tools
    from services.desks.matchup_service import MatchupService
    md = (await MatchupService.get_matchup_by_team_id(user_id, team.team_id, "season",
                                                      league_now=await league_reader.read(team))).data
    if md is None:
        return {}
    chance = await tools._win_chance(md, league_info, team.team_id)
    return _lean({"win_chance": chance.get("win_chance"), "categories": tools._categories(md)})


# ------------------------------- the board ------------------------------- #


def in_question(named: Iterable[int], read: Optional[WeekRead], lineup: Optional[Mapping[str, Any]],
                planned: Optional[Mapping[str, Any]], picks: Optional[Mapping[str, Any]],
                drops: Optional[Mapping[str, Any]], tonight: Optional[Mapping[str, Any]] = None) -> list[int]:
    """Who gets a card, the ones a call is likeliest to turn on first: the players the events name, the
    lanes' and pickups' players, both sides of the best of tonight's close swaps (their recent games decide them),
    the doubtful who aren't on IR, the best pickups and whom each would replace, the cheapest drops."""
    wanted: list[Optional[int]] = list(named)
    if planned is not None:
        wanted += [(p.get("add") or {}).get("player_id") for p in planned.get("pickups", ())]
        wanted += [(lane.get("spot_holder") or {}).get("player_id") for lane in planned.get("lanes", ())]
    close = [swap for swap in (tonight or {}).get("swaps", ()) if "sit" in swap and swap["gain"] <= CLOSE_SWAP]
    for swap in close[:CARDED_SWAPS]:                        # best first, as `swaps` ranks them
        wanted += [swap["start"]["player_id"], swap["sit"]["player_id"]]
    if lineup is not None:
        wanted += [p["player_id"] for p in lineup["players"] if _status(p) is not None and p["slot"] != "IR"]
    if picks is not None:
        for row in picks["rows"][:CARDED_PICKUPS]:
            pick = dict(zip(picks["columns"], row))
            wanted += [pick["player_id"], (pick["drop"] or {}).get("player_id")]
    if drops is not None:
        wanted += [row[0] for row in drops["rows"][:CARDED_DROPS]]
    return list(dict.fromkeys(pid for pid in wanted if pid is not None))[:CARDS]


# What to call when a part is missing, for the model
INSTEAD = {
    "week": "get_matchup, get_lineup by day, get_add_limits and weigh_pickups", "pickups": "weigh_pickups",
    "adds": "get_add_limits", "lineup": "get_lineup", "automations": "get_automations",
    "notes": "recall", "decisions": "get_decisions", "news": "get_news", "win_chance": "get_matchup",
    "players": "get_players", "night": "get_players", "moves": "get_move_outcomes",
}


async def read(team: OwnedTeamContext, league_info: Any, user_id: int, args: CheckinBoardInput,
               now: Optional[datetime] = None) -> dict[str, Any]:
    """The team's board. A part that can't be read is left out and named in `unread`."""
    began = monotonic()
    now = now or datetime.now(timezone.utc)
    today = fantasy_day(now)
    unread: list[str] = []

    async def part(name: str, reading: Awaitable[Any]) -> Any:
        try:
            async with asyncio.timeout(PART_TIMEOUT_S):
                return await reading
        except Exception as exc:
            log.warning("ai_checkin_board_part_failed", part=name, team_id=team.team_id,
                        error=f"{type(exc).__name__}: {exc}")
            unread.append(name)
            return None

    async def nothing() -> None:
        return None
    # A part that draws from the league reads our copy of it inside its own time, so one that hangs costs no other part
    found, lineup, planned, notes, calls, chance, moves = await asyncio.gather(
        part("week", _week(team)),
        part("lineup", _lineup(team, league_info)),
        part("automations", automations.get_automations(team, user_id, now, league_info=league_info)),
        part("notes", _notes(user_id, team.team_id, today)),
        part("decisions", _decisions(user_id, team.team_id, args.calls_since)),
        part("win_chance", _win_chance(team, user_id, league_info)),
        part("moves", _moves(team, today)) if args.night else nothing())
    week = found if isinstance(found, WeekRead) else None
    matchup = {**matchup_part(week), **(chance or {})} if week else chance
    if isinstance(found, week_desk.NoWeek):
        # Nothing to read about a matchup that isn't there: neither its score nor its win chance is missing
        matchup = {"none": found.message}
        unread = [name for name in unread if name != "win_chance"]
    plan = automations_part(planned) if planned is not None else None
    picks = pickups.table(week.market, week.pool, week.week, limit=TOP_PICKUPS, only_gains=True) if week else None
    if week is not None and week.pool_error is not None:
        # No free agents read is not none worth adding
        exc, picks = week.pool_error, None
        log.warning("ai_checkin_board_part_failed", part="pickups", team_id=team.team_id,
                    error=f"{type(exc).__name__}: {exc}")
        unread.append("pickups")
    drops = drops_part(week) if week else None
    limits = adds_part(week) if week else None
    if week is not None and limits is None and league_info.provider == FantasyProvider.ESPN:
        unread.append("adds")      # a Yahoo team has none to read

    async def night_of(looked: date) -> Optional[dict[str, Any]]:
        night = night_part(week.desk, looked) if week is not None else None
        if night is None and week is not None:
            # The matchup's first morning: that night was the matchup before's
            before = await week_desk.finished_before(team, week.week)
            if isinstance(before, week_desk.Week):
                desk = await week_desk.draw(before, week_desk.FINISHED, WeekDeskReq(), None,
                                            {"team_id": team.team_id, "caller": NAME})
                night = night_part(cast(features.DeskView, desk.desk), looked)
        return night
    roster_ids = [p["player_id"] for p in lineup["players"] if p["player_id"] is not None] if lineup is not None else \
        [p["nbaId"] for p in week.desk["source"]["mine"] if p["nbaId"] is not None] if week is not None else []
    tonight = tonight_part(week, lineup)
    wanted = in_question(args.players, week, lineup, plan, picks, drops, tonight)
    night, news, cards = await asyncio.gather(
        part("night", night_of(args.night)) if args.night else nothing(),
        part("news", _news(roster_ids, now)) if roster_ids else nothing(),
        part("players", player_cards.cards(wanted, games=CARD_GAMES, league_info=league_info, team_id=team.team_id,
                                           now=now)) if wanted else nothing())
    board: dict[str, Any] = {
        "team_id": team.team_id,
        "today": today.isoformat(),
        "matchup": matchup,
        "adds": limits,
        "days": days_part(week) if week else None,
        "roster": roster_part(week, lineup),
        "tonight": tonight,
        "pickups": picks,
        "drops": drops,
        "night": night,
        "moves": moves,
        "automations": plan,
        "news": news,
        "players": cards,
        "decisions": calls,
        "notes": notes,
    }
    out = {k: v for k, v in board.items() if v is not None}
    if unread:
        out["unread"] = [f"{name}: call {INSTEAD[name]}" for name in unread]
    log.info("ai_checkin_board", team_id=team.team_id, duration_ms=round((monotonic() - began) * 1000), unread=unread,
             chars={k: len(json.dumps(v, default=str, ensure_ascii=False, separators=(",", ":"))) for k, v in out.items()})
    return out
