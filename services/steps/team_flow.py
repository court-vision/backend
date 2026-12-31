"""
A team somebody saved, as a durable flow on Restate (Backboard row `restate-flows`): the Team object, keyed by
the team, which holds when it is looked at next and what has come in about its players.

    flows:   a timer for the team's next look, held by Restate
    flows    ->  backend  /flows/teams/{team}/look   `look`, at that time, or as soon as something comes in
    backend  ->  Restate  Team/{team}/look           its settings changed, or a check-in has ended (`freed`)

A look does two things, whichever of them is due, and answers when the sooner of their next times is:

- **Dime's part**, on a team Dime runs. It records the verdicts and news it is given as the team's events
  (services/dime/events.py) and starts the check-in that is due (services/dime/checkins.py), which takes them. Its next time
  is the next check-in's opening, or, while one runs, the time it is given up on. The check-in itself is a flow of its own
  (services/steps/checkin_flow.py) that takes up to minutes, so its end is told rather than waited for. One that no run brings
  to its end tells no one: the look at its stale time fails it, and what waited for it goes then.
- **What is due before the first tip** (services/moves/pre_game.py), on any team that has it on: its daily actions, then its
  lineup alert or auto-lineup.

Neither costs the other its turn. When Dime's part fails, what is due before the tip still runs, and then the look fails,
so the flows service keeps what the team heard and asks again.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from cv_core.logging import get_logger
from db.base import db, run_db
from schemas.flows import TEAM_LOOK, Look, LookAtTeam, TeamAnswer
from services.steps import ask_flow
from services.clients import flows_client
from services.moves import pre_game
from services.dime import checkins, events

log = get_logger("team_flow")

# When each team is looked at next for Dime: its next check-in while Dime runs it, and, whoever started it (an ask
# runs on a team whose check-ins are off too), when the check-in now running counts as dead.
DIMES_TIMES_SQL = """
SELECT team_id, MIN(at) AS at FROM (
    SELECT a.team_id, a.next_checkin_at AS at
    FROM usr.autopilot a JOIN usr.teams t ON t.team_id = a.team_id AND t.user_id = a.user_id
    WHERE a.paused_at IS NULL
    UNION ALL
    SELECT team_id, stale_at FROM usr.ai_checkins WHERE state = 'running'
) looks
WHERE at IS NOT NULL GROUP BY team_id
"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _next_look(team_id: int) -> Optional[datetime]:
    row = db.execute_sql(f"SELECT at FROM ({DIMES_TIMES_SQL}) teams WHERE team_id = %s", (team_id,)).fetchone()
    return row[0] if row is not None else None


def times(now: datetime) -> dict[int, datetime]:
    """When each team that waits for anything is looked at next. Blocking DB."""
    out = pre_game.next_times(now)
    for team_id, at in db.execute_sql(DIMES_TIMES_SQL).fetchall():
        out[team_id] = min(at, out.get(team_id, at))
    return out


async def look(team_id: int, req: LookAtTeam) -> TeamAnswer:
    failed: Optional[Exception] = None
    did: list[str] = []
    dimes_next: Optional[datetime] = None
    try:
        did, dimes_next = await _dimes_part(team_id, req)
    except Exception as exc:
        failed = exc
    before_tip = await pre_game.look(team_id)
    if failed is not None:
        raise failed
    did += before_tip.did
    due_at = min((at for at in (dimes_next, before_tip.due_at) if at is not None), default=None)
    answer = TeamAnswer(did="; ".join(did) or "nothing was due", due_at=due_at)
    log.info("team_looked", team_id=team_id, verdicts=len(req.verdicts), news=len(req.news), did=answer.did,
             due_at=due_at.isoformat() if due_at else None)
    return answer


async def _dimes_part(team_id: int, req: LookAtTeam) -> tuple[list[str], Optional[datetime]]:
    """What the look did for Dime, in words, and when Dime needs the next one."""
    did: list[str] = []
    for checkin_id in await checkins.sweep_team(team_id, _now()):
        did.append(f"gave up on check-in {checkin_id}")
        await ask_flow.freed(team_id, checkin_id)
    if req.verdicts or req.news:
        # Before the schedule's turn, so a check-in that is due anyway takes them
        got = await events.receive(team_id, [(v.player_id, v.game_date) for v in req.verdicts], req.news, _now())
        did.append("events are off" if got["off"] else f"recorded {got['recorded']} event(s)")
        did += [f"started a {s.kind} check-in" for s in got["started"]]
    out = await checkins.run_due(team_id)
    did += [f"started a {s.kind} check-in" for s in out["started"]]
    if out["missed"] or out["skipped"]:
        did.append(f"{out['missed']} missed, {out['skipped']} skipped")
    return did, await run_db("team_flow.next_look", _next_look, team_id)


async def freed(team_id: int, checkin_id: int) -> None:
    """The team's check-in has ended: what waited for it can go, and the object's timer, which stood at the
    time this one would have been given up on, moves to the next. Nothing on a team Dime never looks at (an
    ask ran on it). Never raises."""
    try:
        row = await checkins._autopilot_row(team_id)
        if row is None or (row.paused_at is not None and row.next_checkin_at is None):
            return
        await flows_client.send(TEAM_LOOK, team_id, Look(why=f"check-in {checkin_id} ended"),
                                idempotency_key=f"team-look-checkin-{checkin_id}")
    except Exception:
        log.exception("team_freed_failed", team_id=team_id, checkin_id=checkin_id)
