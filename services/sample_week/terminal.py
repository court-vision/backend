"""
The terminal's asks of the sample week (services/sample_week), each a real team's own with the sample's
facts in place of the reads, for the terminal pane on the demo:

    POST /week/sample/terminal/week           -> week(ask)       GET  /terminal/{id}/week
    POST /week/sample/terminal/macros/{name}  -> macro(...)      GET  /terminal/{id}/macros/{name}
    POST /week/sample/terminal/plans          -> plan(ask)       POST /terminal/{id}/plans

The sample stores nothing, so a plan isn't kept for a send: its answer carries what the browser adds
to the demo's `sent` on a `y` (`SentLineup`, `SentRoster` or `SentPickup`), and the next ask works the
week out after it, refusing what a real send would have been refused.
"""
from __future__ import annotations

from typing import Any, Optional

from pydantic import TypeAdapter
from typestry import features

from core.errors import BadRequestError
from schemas.common import ApiStatus
from schemas.sample_week import (
    SampleTerminalMacroReq,
    SampleTerminalPlanData,
    SampleTerminalPlanReq,
    SampleTerminalPlanResp,
    SampleTerminalWeekReq,
)
from schemas.team_week import MacroName, PlanWrite, TerminalMacroResp, TerminalWeekResp, WeekAsk
from schemas.week_desk import WeekDeskBase
from services import team_week, week_desk
from services.fantasy_client import dumped
from services.sample_week import desk as sample_desk
from services.sample_week import week as sample

# The demo's one team, as the app names it (src/lib/demo-team.ts): the shell's folders follow its id.
TEAM_ID = 1

WRITE: TypeAdapter[PlanWrite] = TypeAdapter(PlanWrite)


def _terminal(tz: Optional[str]) -> features.TerminalAsk:
    return {"team_id": TEAM_ID, "team_name": sample.DATA["you"], "tz": tz}


async def week(ask: SampleTerminalWeekReq) -> TerminalWeekResp:
    """The terminal's layout of the sample week after what was sent; with `market`, its free agents
    among the players."""
    team_week.check_tz(ask.tz)
    state = sample.after(ask.sent)
    pool = sample_desk._pool(state, None) if ask.market else None
    answer = await team_week.answer(sample.facts(state), WeekAsk(), sample_desk.CONTEXT, _terminal(ask.tz), pool)
    return TerminalWeekResp(status=ApiStatus.SUCCESS, message="Sample week", data=dict(answer.get("terminal") or {}))


async def macro(name: MacroName, ask: SampleTerminalMacroReq) -> TerminalMacroResp:
    """Who a macro names on the sample week after what was sent."""
    team_week.check_tz(ask.tz)
    state = sample.after(ask.sent)
    held = sample_desk._week(state)
    rows = sample_desk._pool(state, None) if name == "fa" else []
    answer = await week_desk._answer(features.TERMINAL_MACRO, {
        "week": team_week.facts_in(held.body), "desk": sample_desk._facts(state, held, WeekDeskBase(), rows),
        "pool": rows, "ask": {"name": name, "n": ask.n, "day": ask.day, "tz": ask.tz},
    }, sample_desk.CONTEXT, week_desk._check_macro)
    return TerminalMacroResp(status=ApiStatus.SUCCESS, message=f"@{name}", data=week_desk._drawn(answer))


def _sent(write: PlanWrite) -> dict[str, Any]:
    """The demo's send that makes `write`, as `sent` lists it."""
    if write.kind == "lineup":
        return {"do": "lineup", "day": write.day, "moves": [[m.player_id, m.to_slot_id] for m in write.moves]}
    if write.kind == "transact":
        return {"do": "roster", "add": write.add, "drop": write.drop}
    return {"do": "pickup", "add": write.add, "drop": write.drop, "day": write.day}


async def plan(ask: SampleTerminalPlanReq) -> SampleTerminalPlanResp:
    """What one of the terminal's writes would do on the sample week after what was sent, and the
    demo's send that makes it. A write the week can't take is a 400 TERMINAL_PLAN_REFUSED with the
    reason, as a real team's."""
    team_week.check_tz(ask.tz)
    state = sample.after(ask.sent)
    held = sample_desk._week(state)
    op: features.WriteOp = dumped(ask.op)
    rows = sample_desk._pool(state, None) if op["kind"] == "add" else []
    answer = await week_desk._answer(features.TERMINAL_PLAN, {
        "week": team_week.facts_in(held.body), "desk": sample_desk._facts(state, held, WeekDeskBase(), rows),
        "pool": rows, "ask": {"team": sample.DATA["you"], "day": ask.day, "tz": ask.tz, "op": op},
    }, sample_desk.CONTEXT, week_desk._check_plan)
    if (error := answer.get("error")) is not None:
        raise BadRequestError(week_desk.PLAN_REFUSED, error)
    plan = answer.get("plan")
    assert plan is not None                         # _check_plan
    return SampleTerminalPlanResp(status=ApiStatus.SUCCESS, message=f"{op['kind']} planned", data=SampleTerminalPlanData(
        plan=dict(plan), sent=_sent(WRITE.validate_python(answer.get("write")))))
