"""
The one move an ask may carry, and the user's approval of it (usr.ai_asks.move and approved_at, migration
0132; Backboard row `dime-approved-moves`).

"At 3:30 pick up Ware for Green, but only if he isn't out": the user has settled the move, and only a
condition is left to look at when the time comes. James, 2027-01-01: "There should some middle ground for
ad-hoc Dime moves without having to turn on AI daily actions". So Dime names the move as it saves the ask,
the server checks it (`check`), and the chat shows it under the ask with a button, "Let Dime send it". The
press is the approval. Dime's reading of the chat never is, so a wrong player is caught before anything
goes out.

When the ask runs, a change Dime commits that is this very move (`is_it`) is sent whatever the team's
automations say (services/dime/acting.py). Any other move follows the automations as before, and so does
this one without the press: a chip the user sends.

A move is an add, a drop or both, or slot moves on one day's lineup, and it has a day. What ran late and would
count for another day isn't the move that was approved.
"""

from __future__ import annotations

from datetime import date, date as date_type, datetime, timedelta
from typing import Any, Mapping, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

from cv_core import schedule_service
from cv_core.errors import AppError
from cv_core.nba_calendar import fantasy_day
from db.base import run_db
from schemas.common import LeagueInfo
from services.dime import proposals
from services.dime.fantasy import _first_open_day
from services.dime.proposals import LINEUP, MOVES_MAX, PROPOSE_LINEUP, SCHEDULED, TRANSACTION, LineupMoveInput
from services.moves import autonomy


class AskMoveInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    add: Optional[int] = Field(None, gt=0)
    drop: Optional[int] = Field(None, gt=0)
    slots: Optional[list[LineupMoveInput]] = Field(None, min_length=1, max_length=MOVES_MAX)
    date: Optional[date_type] = None

    @model_validator(mode="after")
    def _one_move(self) -> "AskMoveInput":
        roster = self.add is not None or self.drop is not None
        if roster == (self.slots is not None):
            raise ValueError("name an add, a drop or both, or the slots of a lineup; not both kinds")
        if self.add is not None and self.add == self.drop:
            raise ValueError("a move can't add and drop the same player")
        ids = [m.player_id for m in self.slots or []]
        if len(ids) != len(set(ids)):
            raise ValueError("a player may appear in at most one move")
        return self


# The `move` of schedule_ask's input (services/dime/asks.py)
SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": (
        "The one move the ask comes down to, when the user named it: who to add and who to drop, or which slots. "
        "The server checks it now, and the chat shows it under the ask with a button, \"Let Dime send it\". Once the "
        "user has pressed it, you send that move yourself at that time if what they asked holds, and no other. "
        "Leave it out when they left the choice of player to you: ask them, or save the ask without it."
    ),
    "properties": {
        "add": {"type": "integer", "description": "NBA player_id to add"},
        "drop": {"type": "integer", "description": "NBA player_id to drop"},
        "slots": {**PROPOSE_LINEUP["input_schema"]["properties"]["moves"],
                  "description": "In place of an add or a drop: the lineup's slot moves, as propose_lineup takes them"},
        "date": {"type": "string", "format": "date",
                 "description": "The day the move is for (default: the first day a move made at `at` counts for)"},
    },
    "additionalProperties": False,
}


async def _day(args: AskMoveInput, at: datetime) -> date:
    """The day the move is for, as propose_move will count it when the ask runs."""
    made_on = fantasy_day(at)
    week = schedule_service.get_current_matchup(made_on)
    if week is None:
        raise AppError("AI_ASK_INVALID", "No matchup is on the calendar at that time")
    start: date = week["start_date"]
    today: int = week["current_day_index"]
    # A lineup is edited until its day turns; an add or a drop after the day's first tip counts for the next one
    first = today if args.slots is not None else await run_db("ai.first_open_day", _first_open_day, made_on, today, at)
    index = first if args.date is None else (args.date - start).days
    if index < first:
        raise AppError("AI_ASK_INVALID", f"A move made then is too late for {proposals._day_label(args.date or made_on)}")
    if index > (week["end_date"] - start).days:
        raise AppError("AI_ASK_INVALID", "A move made then can only be for a day of the matchup it is made in")
    if args.slots is None and args.add is None and index != today:
        # As propose_move has it: what is made for a later day is a scheduled pickup, which needs an add
        raise AppError("AI_ASK_INVALID", "A drop on its own can only be made on its day, before that day's first game: "
                                         "time the ask for then, or name the player to add as well")
    return start + timedelta(days=index)


async def check(team: Any, league_info: LeagueInfo, args: AskMoveInput, at: datetime) -> dict[str, Any]:
    """The move as the ask stores it, checked against the board and the league's free agents as they are now.
    Raises `AppError`, which the model reads, for one that couldn't be made even if everything stays as it is.
    It is checked again in full when it is made."""
    day = await _day(args, at)
    if args.slots is not None:
        return await _lineup(team, league_info, args.slots, day)
    state = await proposals._board(team, league_info)
    add, drop = await proposals.who_moves(state, args.add, args.drop)
    problems = await proposals._problems(team, league_info, state, TRANSACTION, add, drop, day, later=True)
    if problems:
        raise AppError("AI_ASK_INVALID", problems[0])
    return {"kind": TRANSACTION, "date": day.isoformat(), "add": _player(add), "drop": _player(drop), "moves": []}


def _player(who: Optional[proposals._Who]) -> Optional[dict[str, Any]]:
    return proposals._player_chip(who.espn_id, who.nba_id, who.name, who.team) if who is not None else None


async def _lineup(team: Any, league_info: LeagueInfo, slots: list[LineupMoveInput], day: date) -> dict[str, Any]:
    week = schedule_service.get_current_matchup(schedule_service.get_nba_today())
    if week is None or day > week["end_date"]:
        raise AppError("AI_ASK_INVALID", "A lineup can only be named ahead for this matchup's days")
    board = await proposals._day_board(team, league_info, (day - week["start_date"]).days)
    moves = proposals._resolve_moves(board.state, slots)
    problems = proposals._lineup_problems(board.state, moves, board.dropped)
    if problems:
        raise AppError("AI_ASK_INVALID", " ".join(problems[:3]))
    return {"kind": LINEUP, "date": day.isoformat(), "add": None, "drop": None,
            "moves": proposals.moves_json(board.state, moves)}


def _slots(moves: Any) -> set[tuple[int, int]]:
    return {(m["espn_id"], m["to_slot_id"]) for m in moves or []}


def is_it(move: Optional[Mapping[str, Any]], row: Any) -> bool:
    """Whether a proposal (a usr.ai_proposals row) is this very move: the same players in and out, or to the
    same slots, for the same day. An add for a later day is a scheduled pickup, and still the same move."""
    if not move or row.nba_date.isoformat() != move["date"]:
        return False
    if move["kind"] == LINEUP:
        return row.kind == LINEUP and _slots(row.moves) == _slots(move["moves"])
    return (row.kind in (TRANSACTION, SCHEDULED)
            and row.add_player_id == (move["add"] or {}).get("espn_id")
            and row.drop_player_id == (move["drop"] or {}).get("espn_id"))


def automatic(move: Mapping[str, Any], autopilot: Any) -> bool:
    """Whether Dime may send it without the user's approval: the automation it counts under is at AI on the team."""
    return autonomy.acts(autopilot, autonomy.LINEUP if move["kind"] == LINEUP else autonomy.DAILY_ACTIONS)


def summary(move: Mapping[str, Any]) -> str:
    """'Add Kel'el Ware, drop Jalen Green, for Fri 1/1': the move as the ask shows it."""
    if move["kind"] == LINEUP:
        words = proposals.lineup_words(move["moves"])
        words = words[:1].upper() + words[1:]
    else:
        words = proposals.move_words((move["add"] or {}).get("name"), (move["drop"] or {}).get("name"))
    day = date.fromisoformat(move["date"])
    return f"{words}, for {proposals.dow(day)} {day.month}/{day.day}"


def call(move: Mapping[str, Any], today: date) -> str:
    """The propose call that makes the move, in words for the ask's brief (NBA ids only). `today` is the
    fantasy day the ask runs on."""
    day = date.fromisoformat(move["date"])
    week = schedule_service.get_current_matchup(today)
    when = f"day {(day - week['start_date']).days} ({day.isoformat()})" if week is not None else day.isoformat()
    if move["kind"] == LINEUP:
        slots = ", ".join(f"{m['name']} (player_id {m['nba_player_id']}) to {m['to_slot']}" for m in move["moves"])
        return f"propose_lineup for {when} with these moves: {slots}"
    sides = [f"{side} {who['nba_player_id']} ({who['name']})" for side in ("add", "drop") if (who := move[side])]
    return f"propose_move for {when} with {' and '.join(sides)}"
