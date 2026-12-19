"""
Event jobs: what cron-runner calls when an event lands ("One trigger runner: cron-runner", step 2).

Until step 2 the data platform called these from its own pipelines: the news feed posted each
tick's new items to Dime's event check-ins, and the availability run posted its late scratches to
Dime's events and, one change at a time, to the late-scratch swap, then emailed the owners. Now the
writes are events (migration 0067) and cron-runner sends them here:

- `dime`: dime.news {items} and dime.verdicts {changes} become Dime's events (services/ai/events.py
  reads the facts itself and records each once, so an event sent twice records nothing new). The bus
  records them only for players on the roster of a team Dime listens on (migration 0075). The kinds
  they replaced, news.stored and verdict.reaction, are still read, so a call made across the switch
  loses nothing.
- `late_scratch`: verdict.reaction {changes}, each answered on every team at notify or act
  (LateScratchService.react) in the order the verdicts changed, and the owner emailed what it did
  or suggests. Each change is claimed in ops.event_answers before it is answered and marked answered
  after its emails, and each team's answer to it has its own row, recorded before its email, so an
  event sent twice (a retry after a timeout) neither swaps nor emails twice. A change whose answer
  raised is released, one another call is still answering is left to it, and one with a team that
  may do better on a later pass (RETRIED: its board could not be read, say) is released for those
  teams only; in each case the call answers 500 and cron-runner sends the event again, while the
  others stay answered. A claim never marked answered (the process died mid-answer) can be taken again
  after CLAIM_LEASE. A change the verdict has since moved past (the stored verdict is no longer
  the change's) is not answered: the newer change has its own event, so a late retry never benches
  a player who is back.

A verdict.reaction change is the availability run's own record of a change it decided a late
scratch answers: {player_id, game_date, verdict, previous_verdict, reason, source, changed_at}.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime
from typing import Any, Iterable, Literal

from pydantic import ValidationError

from core.logging import get_logger
from core.nba_calendar import nba_date_et
from db.base import db, run_db
from db.models.nba.availability import PlayerAvailability
from db.models.notifications import NotificationPreference, NotificationTeamPreference
from db.models.teams import Team
from db.models.users import User
from schemas.autopilot import CheckinStarted
from schemas.common import ApiStatus
from schemas.events import (
    DimeEventsData, DimeEventsResp, EventIn, EventsReq, LateScratchAnswer, LateScratchEventsData,
    LateScratchEventsResp,
)
from schemas.lineup_editor import LineupReactReq, LineupReactTeam
from services.notification_service import NotificationService

log = get_logger("event_jobs")

NEWS_STORED = "news.stored"
VERDICT_REACTION = "verdict.reaction"
# What the dime-events job takes since migration 0075, and the kinds those replaced
DIME_NEWS = (NEWS_STORED, "dime.news")
DIME_VERDICTS = (VERDICT_REACTION, "dime.verdicts")
LATE_SCRATCH_JOB = "late-scratch"

# The outcomes an owner hears about: a swap made, or one to make (suggested at notify, or one act
# couldn't make). The data platform's ReactTeam.emails, which these emails come from.
EMAILED_OUTCOMES = ("applied", "planned", "rejected", "failed")
# How long a claim that was never marked answered holds: past the late-scratch job's 10-minute
# timeout, so a call still answering is never overtaken, and a claim whose process died is taken
# again by a later delivery.
CLAIM_LEASE_MINUTES = 15
# A team's answer that a later pass may get right: its board could not be read, an unexpected
# error before any write, or another change held its lock. Such a team is answered again (the
# change is sent again) while its game day lasts; every other outcome is final, a write that may
# have landed above all.
RETRIED = frozenset({("failed", "read_failed"), ("failed", "unexpected_error"), ("skipped", "busy")})


def _of(events: Iterable[EventIn], *kinds: str) -> list[EventIn]:
    return sorted((e for e in events if e.kind in kinds), key=lambda e: e.id)


def news_ids(events: Iterable[EventIn]) -> list[int]:
    """Every item the news events carry (dime.news, or news.stored before it), once, in order."""
    out: list[int] = []
    for e in _of(events, *DIME_NEWS):
        for item in e.keys.get("items") or []:
            if isinstance(item, int) and item > 0 and item not in out:
                out.append(item)
    return out


def changes(event: EventIn) -> list[dict[str, Any]]:
    """A verdict.reaction event's changes, in the order the verdicts changed (no time last)."""
    found = [c for c in event.keys.get("changes") or [] if isinstance(c, dict)]
    return sorted(found, key=lambda c: (c.get("changed_at") is None, str(c.get("changed_at") or "")))


def verdict_keys(events: Iterable[EventIn]) -> list[tuple[int, date]]:
    """The (player, game date) of every change the verdict events carry (dime.verdicts, or
    verdict.reaction itself), once each."""
    out: list[tuple[int, date]] = []
    for e in _of(events, *DIME_VERDICTS):
        for c in changes(e):
            try:
                key = (int(c["player_id"]), date.fromisoformat(str(c["game_date"])))
            except (KeyError, TypeError, ValueError):
                continue
            if key[0] > 0 and key not in out:
                out.append(key)
    return out


# ------------------------------- Dime ------------------------------- #


async def dime(req: EventsReq) -> DimeEventsResp:
    """The events Dime hears: verdict changes and news items, recorded on the teams Dime runs."""
    from services.ai import events

    verdicts, news = verdict_keys(req.events), news_ids(req.events)
    out = await events.receive(verdicts, news)
    started = [CheckinStarted(checkin_id=s.checkin_id, team_id=s.team_id, kind=s.kind, date=s.nba_date)
               for s in out["started"]]
    log.info("dime_events", events=len(req.events), verdicts=len(verdicts), news=len(news), off=out["off"],
             recorded=out["recorded"], started=len(started))
    return DimeEventsResp(
        status=ApiStatus.SUCCESS,
        message="Events are off" if out["off"] else f"Recorded {out['recorded']} event(s)",
        data=DimeEventsData(off=out["off"], verdicts=len(verdicts), news=len(news), teams=out["teams"],
                            facts=out["facts"], recorded=out["recorded"], started=started),
    )


# --------------------------- the late-scratch swap --------------------------- #


def _item(change: dict[str, Any]) -> str:
    return f"{change.get('player_id')}:{change.get('game_date')}"


Claim = Literal["claimed", "busy", "done"]


def claim(event_id: int, item: str) -> Claim:
    """Take the event's item for this job: "claimed" (answer it now), "busy" (another call has it and
    may still be answering), or "done" (answered before). A claim older than the lease and never
    answered is taken again."""
    row = db.execute_sql(
        "WITH taken AS ("
        " INSERT INTO ops.event_answers AS a (event_id, job, item) VALUES (%s, %s, %s)"
        " ON CONFLICT (event_id, job, item) DO UPDATE SET claimed_at = now()"
        " WHERE a.answered_at IS NULL AND a.claimed_at < now() - make_interval(mins => %s)"
        " RETURNING 1)"
        " SELECT CASE WHEN EXISTS (SELECT 1 FROM taken) THEN 'claimed'"
        " WHEN (SELECT answered_at FROM ops.event_answers WHERE event_id = %s AND job = %s AND item = %s)"
        " IS NULL THEN 'busy' ELSE 'done' END",
        (event_id, LATE_SCRATCH_JOB, item, CLAIM_LEASE_MINUTES, event_id, LATE_SCRATCH_JOB, item),
    ).fetchone()
    return row[0]


def answered(event_id: int, item: str) -> None:
    db.execute_sql("UPDATE ops.event_answers SET answered_at = now() WHERE event_id = %s AND job = %s AND item = %s",
                   (event_id, LATE_SCRATCH_JOB, item))


def release(event_id: int, item: str) -> None:
    db.execute_sql("DELETE FROM ops.event_answers WHERE event_id = %s AND job = %s AND item = %s",
                   (event_id, LATE_SCRATCH_JOB, item))


def _team_prefix(item: str) -> str:
    return f"{item}:team:"


def answered_teams(event_id: int, item: str) -> frozenset[int]:
    """The teams an earlier pass over this change already answered (each one's own row)."""
    prefix = _team_prefix(item)
    rows = db.execute_sql(
        "SELECT item FROM ops.event_answers WHERE event_id = %s AND job = %s AND answered_at IS NOT NULL"
        " AND left(item, length(%s)) = %s",
        (event_id, LATE_SCRATCH_JOB, prefix, prefix),
    ).fetchall()
    return frozenset(int(r[0][len(prefix):]) for r in rows)


def team_answered(event_id: int, item: str, team_id: int) -> None:
    """Record one team's answer to the change: a later pass skips the team, so it is never swapped
    or emailed twice for the change. Recorded before its email is sent: a process that dies between
    the two loses that email (as a failed send does) rather than sending it twice."""
    db.execute_sql(
        "INSERT INTO ops.event_answers (event_id, job, item, answered_at) VALUES (%s, %s, %s, now())"
        " ON CONFLICT (event_id, job, item) DO UPDATE SET answered_at = now()",
        (event_id, LATE_SCRATCH_JOB, f"{_team_prefix(item)}{team_id}"),
    )


def retries(team: LineupReactTeam) -> bool:
    return (team.outcome, team.reason) in RETRIED


def stored_verdict(player_id: int, game_date: date) -> str:
    """The player's verdict for that day as it stands now (no row: available)."""
    row = (PlayerAvailability.select(PlayerAvailability.verdict)
           .where((PlayerAvailability.player == player_id) & (PlayerAvailability.game_date == game_date))
           .first())
    return row.verdict if row is not None else "available"


def recipient(user_id: int, team_id: int):
    """(user, team, prefs) for the email, or None when the row's owner is gone.

    The address is the one lineup alerts use for the team: the team's override email where it sets
    one, else the account preference's, else (NotificationService._recipient) the account's."""
    user = User.get_or_none(User.user_id == user_id)
    team = Team.get_or_none(Team.team_id == team_id)
    if user is None or team is None:
        return None
    prefs = NotificationPreference.get_or_none(NotificationPreference.user == user_id)
    team_pref = NotificationTeamPreference.get_or_none(
        (NotificationTeamPreference.user == user_id) & (NotificationTeamPreference.team_id == team_id)
    )
    if team_pref is not None and team_pref.email is not None:
        prefs = team_pref  # the notification service reads only prefs.email
    return user, team, prefs


def emails(team: LineupReactTeam) -> bool:
    return bool(team.moves) and team.outcome in EMAILED_OUTCOMES


def email_body(req: LineupReactReq, team: LineupReactTeam) -> dict[str, Any]:
    """What the late-scratch email says (NotificationService.send_late_scratch_result)."""
    return {
        "outcome": team.outcome,
        "level": team.level,
        "reason": team.reason,
        "player_name": team.player_name,
        "verdict": req.verdict,
        "injury": req.reason,
        "source": req.source,
        "changed_at": req.changed_at.isoformat() if req.changed_at else None,
        "moves": [m.model_dump() for m in team.moves],
        "verified": team.verified,
    }


async def _send(req: LineupReactReq, team: LineupReactTeam) -> bool:
    """Email one team's owner the swap made or suggested. Never raises: the swap has happened (or
    not) whatever happens here. The recipient's queries run on a pooled connection (run_db); the
    send itself is an outside call, off the loop."""
    try:
        found = await run_db("event_jobs.recipient", recipient, team.user_id, team.team_id)
        if found is None:
            log.warning("late_scratch_email_no_recipient", user_id=team.user_id, team_id=team.team_id)
            return False
        user, owned, prefs = found
        sent = await asyncio.to_thread(
            NotificationService().send_late_scratch_result, user, owned, email_body(req, team), prefs=prefs,
        )
    except Exception as exc:  # the recipient's queries, or rendering the email
        log.warning("late_scratch_email_failed", team_id=team.team_id, player_id=req.player_id,
                    error=f"{type(exc).__name__}: {exc}")
        return False
    if not sent.success:
        log.warning("late_scratch_email_failed", team_id=team.team_id, player_id=req.player_id, error=sent.error)
    # Off for late scratches: nothing went, so it isn't counted as emailed (and nothing failed)
    return bool(sent.success and not sent.muted)


def _request(change: dict[str, Any]) -> LineupReactReq:
    changed_at = change.get("changed_at")
    return LineupReactReq(
        player_id=change.get("player_id"),
        game_date=change.get("game_date"),
        verdict=change.get("verdict"),
        previous_verdict=change.get("previous_verdict"),
        reason=str(change["reason"])[:100] if change.get("reason") else None,
        source=change.get("source"),
        changed_at=datetime.fromisoformat(changed_at) if isinstance(changed_at, str) else changed_at,
    )


async def late_scratch(req: EventsReq) -> LateScratchEventsResp:
    """Answer each verdict change the events carry, once, in the order they changed."""
    from services.late_scratch_service import LateScratchService

    answers: list[LateScratchAnswer] = []
    total = seen = unreadable = busy = superseded = 0
    raised: list[str] = []
    for event in _of(req.events, VERDICT_REACTION):
        for change in changes(event):
            total += 1
            try:
                react = _request(change)
            except (ValidationError, TypeError, ValueError) as exc:
                unreadable += 1
                log.warning("late_scratch_change_unreadable", event_id=event.id, change=change, error=str(exc))
                continue
            item = _item(change)
            state = await run_db("event_jobs.claim", claim, event.id, item)
            if state == "done":
                seen += 1
                continue
            if state == "busy":
                # Another call is answering it (or died doing so, until the lease runs out): ask to
                # be sent again rather than count it answered.
                busy += 1
                raised.append(item)
                continue
            try:
                now = await run_db("event_jobs.stored_verdict", stored_verdict, react.player_id, react.game_date)
                if now != react.verdict:
                    superseded += 1
                    log.info("late_scratch_change_superseded", event_id=event.id, player_id=react.player_id,
                             verdict=react.verdict, stored=now)
                    await run_db("event_jobs.answered", answered, event.id, item)
                    continue
                done = await run_db("event_jobs.answered_teams", answered_teams, event.id, item)
                resp = await LateScratchService.react(react, skip=done)
                teams = resp.data.teams if resp.data else []
                # While the game day lasts, a team that may do better later is left for the next pass.
                again = [t for t in teams if retries(t)] if react.game_date >= nba_date_et() else []
                mailed = 0
                later = {t.team_id for t in again}
                for team in teams:
                    if team.team_id in later:
                        continue
                    await run_db("event_jobs.team_answered", team_answered, event.id, item, team.team_id)
                    if emails(team):
                        mailed += await _send(react, team)
            except Exception as exc:
                await _release(event.id, item)
                raised.append(item)
                log.error("late_scratch_change_failed", event_id=event.id, player_id=react.player_id,
                          error=f"{type(exc).__name__}: {exc}")
                continue
            if again:
                # The teams answered keep their rows; the change is sent again for the rest.
                await _release(event.id, item)
                raised.append(item)
                log.warning("late_scratch_change_retry", event_id=event.id, player_id=react.player_id,
                            teams=[t.team_id for t in again], reasons=[t.reason for t in again])
                continue
            try:
                await run_db("event_jobs.answered", answered, event.id, item)
            except Exception as exc:  # the swap and emails are done: the lease, not a retry, ends the claim
                log.warning("late_scratch_answer_not_marked", event_id=event.id, item=item,
                            error=f"{type(exc).__name__}: {exc}")
            answers.append(LateScratchAnswer(
                event_id=event.id, player_id=react.player_id, game_date=react.game_date, verdict=react.verdict,
                teams=len(teams), applied=sum(1 for t in teams if t.outcome == "applied"), emailed=mailed,
            ))
    log.info("late_scratch_events", events=len(req.events), changes=total, answered=len(answers),
             already_answered=seen, superseded=superseded, busy=busy, unreadable=unreadable, raised=len(raised))
    data = LateScratchEventsData(changes=total, answered=answers, already_answered=seen, superseded=superseded,
                                 busy=busy, unreadable=unreadable)
    if raised:
        return LateScratchEventsResp(
            status=ApiStatus.SERVER_ERROR,
            message=f"{len(raised)} change(s) could not be answered yet; send the events again",
            data=data,
        )
    return LateScratchEventsResp(status=ApiStatus.SUCCESS,
                                 message=f"Answered {len(answers)} of {total} change(s)", data=data)


async def _release(event_id: int, item: str) -> None:
    """Free a claim whose answer raised. If even that fails, the lease frees it later."""
    try:
        await run_db("event_jobs.release", release, event_id, item)
    except Exception as exc:
        log.warning("late_scratch_release_failed", event_id=event_id, item=item, error=f"{type(exc).__name__}: {exc}")
