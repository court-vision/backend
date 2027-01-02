"""
The terminal's asks of the sample week (services/desks/sample_week), each a real team's own with the sample's
facts in place of the reads, for the terminal pane on the demo:

    POST /week/sample/terminal/week           -> week(ask)       GET  /terminal/{id}/week
    POST /week/sample/terminal/macros/{name}  -> macro(...)      GET  /terminal/{id}/macros/{name}
    POST /week/sample/terminal/plans          -> plan(ask)       POST /terminal/{id}/plans

The sample stores nothing, so a plan isn't kept for a send: its answer carries what the browser adds
to the demo's `sent` on a `y` (`SentLineup`, `SentLineups`, `SentRoster`, `SentPickup` or `SentCancel`),
and the next ask works the week out after it, refusing what a real send would have been refused.
"""
from __future__ import annotations

from typing import Optional

from pydantic import TypeAdapter
from typestry import features

from cv_core.errors import BadRequestError
from schemas.common import ApiStatus
from schemas.sample_week import (
    Planned,
    SampleTerminalMacroReq,
    SampleTerminalPlanData,
    SampleTerminalPlanReq,
    SampleTerminalPlanResp,
    SampleTerminalWeekReq,
    SentCancel,
    SentDay,
    SentLineup,
    SentLineups,
    SentPickup,
    SentProtect,
    SentRoster,
)
from schemas.team_week import MacroName, OpProtect, PlanWrite, TerminalMacroResp, TerminalWeekResp, WeekAsk
from schemas.week_desk import WeekDeskBase
from services.moves import roster_protection
from services.desks import team_week, week_desk
from services.numbers.fantasy_client import dumped
from services.desks.sample_week import desk as sample_desk
from services.desks.sample_week import week as sample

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
    return TerminalWeekResp(status=ApiStatus.SUCCESS, message="Sample week", data=answer.get("terminal"))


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


def _sent(write: PlanWrite) -> Planned:
    """The demo's send that makes `write`, as `sent` lists it."""
    if write.kind == "lineup":
        return SentLineup(do="lineup", day=write.day, moves=[(m.player_id, m.to_slot_id) for m in write.moves])
    if write.kind == "lineups":
        return SentLineups(do="lineups", days=[SentDay(day=d.day, lineup=d.lineup) for d in write.days])
    if write.kind == "transact":
        return SentRoster(do="roster", add=write.add, drop=write.drop)
    if write.kind == "cancel":
        return SentCancel(do="cancel_pickup", id=write.pickup)
    return SentPickup(do="pickup", add=write.add, drop=write.drop, day=write.day,
                      start_over_idle=write.start_over_idle, claim_on_waivers=write.claim_on_waivers)


def _protection(state: sample.State, op: OpProtect) -> SampleTerminalPlanResp:
    """The roster lock set or lifted on a sample player, as a real team's (`week_desk._protection`)."""
    found = next((p for p in state.roster if p["id"] == op.p), None)
    why = "he isn't on your roster" if found is None else week_desk.protection_refusal(
        op.kind, found["name"], op.p in state.protected)
    if found is None or why is not None:
        raise BadRequestError(week_desk.PLAN_REFUSED, why or "")
    cancels: list[str] = []
    if op.kind == "protect":
        cancels = [*(roster_protection.lane_words(found["name"]) for o in state.lanes if o.holder.player_id == op.p),
                   *(roster_protection.pickup_words(p.nba_date, p.add.name) for p in state.pickups
                     if p.drop is not None and p.drop.player_id == op.p)]
    who = {"name": found["name"], "nba_player_id": found["nba_id"], "player_id": op.p, "team": found["team"]}
    return SampleTerminalPlanResp(status=ApiStatus.SUCCESS, message=f"{op.kind} planned", data=SampleTerminalPlanData(
        plan=week_desk.protection_plan(op.kind, sample.DATA["you"], who, cancels), sent=SentProtect(do=op.kind, player=op.p)))


async def plan(ask: SampleTerminalPlanReq) -> SampleTerminalPlanResp:
    """What one of the terminal's writes would do on the sample week after what was sent, and the
    demo's send that makes it. A write the week can't take is a 400 TERMINAL_PLAN_REFUSED with the
    reason, as a real team's."""
    team_week.check_tz(ask.tz)
    state = sample.after(ask.sent)
    held = sample_desk._week(state)
    if isinstance(ask.op, OpProtect):
        return _protection(state, ask.op)
    op = week_desk.write_op(dumped(ask.op))
    rows = sample_desk._pool(state, None) if op["kind"] == "add" else []
    asked: features.WriteAsk = {"team": sample.DATA["you"], "day": ask.day, "tz": ask.tz, "op": op}
    if week_desk._fills_today(op, ask.day, held):
        fill, _ = await sample_desk._plan_day(sample.board(state, sample.TODAY), ir=False)
        asked["today"] = [(m.player_id, m.to_slot_id) for m in fill.moves]
    answer = await week_desk._answer(features.TERMINAL_PLAN, {
        "week": team_week.facts_in(held.body), "desk": sample_desk._facts(state, held, WeekDeskBase(), rows),
        "pool": rows, "ask": asked,
    }, sample_desk.CONTEXT, week_desk._check_plan)
    if (error := answer.get("error")) is not None:
        raise BadRequestError(week_desk.PLAN_REFUSED, error)
    plan = answer.get("plan")
    assert plan is not None                         # _check_plan
    return SampleTerminalPlanResp(status=ApiStatus.SUCCESS, message=f"{ask.op.kind} planned", data=SampleTerminalPlanData(
        plan=plan, sent=_sent(WRITE.validate_python(answer.get("write")))))
