"""
`weigh_pickups`: what an add, a drop or both would do to the user's matchup, with every day's
lineup seated again.

`project_matchup` counts every game of a player added, whether or not a lineup spot is open for
it. On a full roster most of them bench somebody, so a check-in that trusted it went on to read
the lineup of each day left to see where the games would land (Dec 2026: three or four reads a
run, and a note in nearly every one that "the projection ignores lineup slots"). The Week desk
has weighed its free agents the right way since October: the projected week with the move less
the projected week without it, each day's best lineup filled from who plays (the features
service, `week_desk_market`). This is that market, for Dime.

`table` lays the service's answer out for the model, one row of values a player, as get_players
does; the check-in's board (services/dime/checkin_board.py) carries the same table.
"""

from __future__ import annotations

import asyncio
from typing import Any, Mapping, Optional, Sequence, cast

from pydantic import BaseModel, ConfigDict, Field
from typestry import features

from cv_core.errors import AppError
from schemas.week_desk import WeekChoices, WeekDeskMarketReq
from services.desks import week_desk

WEIGH_PICKUPS_NAME = "weigh_pickups"
ROWS = 10
# Every day at its best lineup: what auto-lineup or Dime can set, not what ESPN holds today
BEST = WeekChoices(mode="best")

COLUMNS = ("player_id", "name", "team", "positions", "per_game", "plays", "gain", "gain_by_day", "drop", "note")


class WeighPickupsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    team_id: int = Field(..., gt=0, lt=2**31)
    add: Optional[int] = Field(None, gt=0, lt=2**31)
    drop: Optional[int] = Field(None, gt=0, lt=2**31)
    day: Optional[int] = Field(None, ge=0, le=13)


WEIGH_PICKUPS: dict[str, Any] = {
    "name": WEIGH_PICKUPS_NAME,
    "description": (
        "What a pickup adds to this matchup with every day's lineup seated again: gain is the projected week "
        "with the move less the week without it, each day at its best lineup, so a game only counts where a spot "
        "is open for it or he beats someone who holds one. Rows come best first under columns. With neither add "
        "nor drop: the free agents worth most to this week, each for the player who costs least to lose. With "
        "add: that free agent against each player he could replace. With drop: who could best take that player's "
        "place. With both: that one move. day, beside add or drop, makes the move on that matchup day instead of "
        "now; alone, it keeps to the free agents who play that day. plays "
        "marks each day he has a game: open (a spot is free for it) or busy (he would bench someone). gain_by_day "
        "runs over days. A drop's own cost is the rest of the season's: read ros_per_game before giving anyone up. "
        "Points are the league's own, or category value in a categories league (project_matchup shows which "
        "categories a move wins or loses)."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "team_id": {"type": "integer", "description": "One of the user's team_ids"},
            "add": {"type": "integer", "description": "NBA player_id of a free agent"},
            "drop": {"type": "integer", "description": "NBA player_id on the roster"},
            "day": {"type": "integer", "description": "Matchup day: the move's, or alone the day to play"},
        },
        "required": ["team_id"],
        "additionalProperties": False,
    },
}

PICKUP_TOOLS: list[dict[str, Any]] = [WEIGH_PICKUPS]
PICKUP_TOOL_NAMES = frozenset(t["name"] for t in PICKUP_TOOLS)


def who(espn_id: Optional[int], names: Mapping[int, tuple[Optional[int], str]]) -> Optional[dict[str, Any]]:
    """A player as the model names him: NBA id and name."""
    if espn_id is None:
        return None
    nba_id, name = names.get(espn_id, (None, "a player Court Vision can't name"))
    return {"player_id": nba_id, "name": name}


def roster_names(week: week_desk.Week) -> dict[int, tuple[Optional[int], str]]:
    """ESPN id -> (NBA id, name) for the user's roster, off the week as it was read."""
    out: dict[int, tuple[Optional[int], str]] = {}
    for read in (week.body.get("matchup"), week.body.get("live")):
        for p in (read or {}).get("your_team", {}).get("roster", ()):
            out[p["player_id"]] = (p.get("nba_player_id"), p.get("name") or str(p["player_id"]))
    for board in week.body.get("boards") or ():
        for p in (board or {}).get("players", ()):
            out.setdefault(p["player_id"], (p.get("nba_player_id"), p.get("name") or str(p["player_id"])))
    return out


def day_names(week: week_desk.Week) -> list[str]:
    """Each matchup day as the model reads it, by index: "2 Wed 12-23"."""
    from services.dime.proposals import dow
    return [f"{i} {dow(d)} {d:%m-%d}" for i, d in enumerate(week_desk.dates_of(week))]


def _positions(fa: Mapping[str, Any]) -> str:
    # Positions only: ESPN's list also names the slots (UT1, BE, IR)
    return "/".join(p for p in fa["valid_positions"] if not p.startswith(("UT", "BE", "IR")))


def _note(fa: Mapping[str, Any]) -> Optional[str]:
    parts = []
    if fa.get("acquisition_status") == "waivers":
        until = fa.get("waivers_until")
        parts.append(f"on waivers until {until}" if until else "on waivers")
    if fa.get("injury_status") and fa["injury_status"] != "ACTIVE":
        parts.append(str(fa["injury_status"]).lower())
    return "; ".join(parts) or None


def _row(fa: Mapping[str, Any], found: features.PoolRow, gain: features.Gain, first: int,
         names: Mapping[int, tuple[Optional[int], str]]) -> list[Any]:
    plays = {str(d): word for d, word in enumerate(found["strip"]) if word in ("open", "busy")}
    return [fa.get("nba_player_id"), fa["name"], fa["team"], _positions(fa), round(found["worth"]["value"], 1), plays,
            gain["week"], gain["byDay"][first:], who(gain["drop"], names), _note(fa)]


def table(market: features.PoolAnswer, pool: Sequence[Mapping[str, Any]], week: week_desk.Week, *,
          limit: int = ROWS, only_gains: bool = False) -> dict[str, Any]:
    """The service's ranking for the model. `only_gains` leaves out who would add nothing."""
    names, by_id = roster_names(week), {fa["player_id"]: fa for fa in pool}
    days = day_names(week)
    first = first_day(week)
    rows = []
    for found in market["rows"]:
        gain, fa = found["best"], by_id.get(found["player"])
        if gain is None or fa is None or (only_gains and gain["week"] <= 0):
            continue
        rows.append(_row(fa, found, gain, first, names))
    return {"open_roster_spots": market["room"], "days": days[first:],
            "open_lineup_spots": market["open"][first:], "columns": list(COLUMNS), "rows": rows[:limit],
            "free_agents_weighed": len(market["rows"])}


def first_day(week: week_desk.Week) -> int:
    """The index of the first day not over yet (the count of days, once all are)."""
    days = sorted(week.body["week"]["days"], key=lambda d: d["day_index"])
    return next((d["day_index"] for d in days if d["day_type"] != "past"), len(days))


def _espn(nba_id: int, names: Mapping[int, tuple[Optional[int], str]]) -> Optional[int]:
    return next((espn for espn, (nba, _) in names.items() if nba == nba_id), None)


def _against(ask: str, espn_id: int, day: Optional[int]) -> WeekDeskMarketReq:
    """The market asked about one player, for a move made on `day` (now, when None)."""
    return WeekDeskMarketReq.model_validate({"choices": BEST, "ask": ask, "player": espn_id, "from": day})


async def weigh_pickups(team: Any, args: WeighPickupsInput) -> dict[str, Any]:
    """The market's answer to the move asked about, on the week read again as far as today's lineup."""
    alone = args.add is None and args.drop is None
    # A day's own free agents are a search of their own: the week's best may all be off that day
    read = await week_desk.with_pool(team, "lineup", day=args.day if alone else None)
    if isinstance(read, week_desk.NoWeek):
        return {"team_id": args.team_id, "rows": [], "note": read.message or "No matchup on the calendar"}
    week, pool = read.week, read.pool
    names = roster_names(week)
    if args.day is not None and not first_day(week) <= args.day < len(week.body["week"]["days"]):
        raise AppError("AI_BAD_INPUT", f"Day {args.day} isn't one of this matchup's days left "
                                       f"({', '.join(day_names(week)[first_day(week):])})")
    drop = add = None
    if args.drop is not None:
        drop = _espn(args.drop, names)
        if drop is None:
            raise AppError("AI_BAD_INPUT", f"No player with id {args.drop} is on this roster")
    if args.add is not None:
        add = next((fa for fa in pool["rows"] if fa.get("nba_player_id") == args.add), None)
        if add is None:
            raise AppError("AI_BAD_INPUT", f"Player {args.add} isn't among the {len(pool['rows'])} best free "
                                           "agents this league has; project_matchup takes any free agent")

    async def weighed(rows: dict[str, Any], ask: WeekDeskMarketReq) -> features.PoolAnswer:
        data = await week_desk.weigh(week, read.facts, rows, ask,
                                     {"team_id": team.team_id, "caller": WEIGH_PICKUPS_NAME})
        return cast(features.PoolAnswer, data.market)
    if alone:
        ask = (WeekDeskMarketReq(choices=BEST) if args.day is None
               else WeekDeskMarketReq(choices=BEST, ask="day", day=args.day))
        return {"team_id": args.team_id, **table(await weighed(pool, ask), pool["rows"], week)}
    if drop is not None:
        # The service weighs the first so many of a list against one player: the one asked about comes first
        rows = pool["rows"] if add is None else [add]
        ask = _against("replace", drop, args.day)
        return {"team_id": args.team_id, **table(await weighed(week_desk.pool_of(rows), ask), rows, week)}
    assert add is not None
    him = week_desk.pool_of([add])
    market, found = await asyncio.gather(weighed(him, _against("drops", add["player_id"], args.day)),
                                         weighed(him, WeekDeskMarketReq(choices=BEST)))
    # One player, a row for each he could replace, cheapest to lose first
    each: list[features.PoolRow] = [{**row, "best": gain} for row in found["rows"][:1] for gain in market["drops"]]
    return {"team_id": args.team_id, **table({**market, "rows": each}, [add], week)}
