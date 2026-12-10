"""
Event jobs: what cron-runner calls when an event lands ("One trigger runner: cron-runner", step 2).

Until step 2 the data platform called these from its own pipelines: the news feed posted each
tick's new items to Dime's event check-ins, and the availability run posted its late scratches to
Dime's events and, one change at a time, to the late-scratch swap, then emailed the owners. Now the
writes are events (migration 0067) and cron-runner sends them here:

- `dime`: news.stored {items} and verdict.reaction {changes} become Dime's events, as
  POST /jobs/checkins/events did (services/ai/events.py reads the facts itself and records each
  once, so an event sent twice records nothing new).
- `late_scratch`: verdict.reaction {changes}, each answered on every team at notify or act
  (LateScratchService.react) in the order the verdicts changed, and the owner emailed what it did
  or suggests. Each change is claimed in ops.event_answers before it is answered, so an event sent
  twice (a retry after a timeout) neither swaps nor emails twice. A change whose answer raised is
  released and the call answers 500, so cron-runner sends the event again; the others stay
  answered.

A verdict.reaction change is the availability run's own record of a change it decided a late
scratch answers: {player_id, game_date, verdict, previous_verdict, reason, source, changed_at}.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime
from typing import Any, Iterable

from pydantic import ValidationError

from core.logging import get_logger
from db.base import db, run_db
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
LATE_SCRATCH_JOB = "late-scratch"

# The outcomes an owner hears about: a swap made, or one to make (suggested at notify, or one act
# couldn't make). The data platform's ReactTeam.emails, which these emails come from.
EMAILED_OUTCOMES = ("applied", "planned", "rejected", "failed")


def _of(events: Iterable[EventIn], kind: str) -> list[EventIn]:
    return sorted((e for e in events if e.kind == kind), key=lambda e: e.id)


def news_ids(events: Iterable[EventIn]) -> list[int]:
    """Every item a news.stored event carries, once, in order."""
    out: list[int] = []
    for e in _of(events, NEWS_STORED):
        for item in e.keys.get("items") or []:
            if isinstance(item, int) and item > 0 and item not in out:
                out.append(item)
    return out


def changes(event: EventIn) -> list[dict[str, Any]]:
    """A verdict.reaction event's changes, in the order the verdicts changed (no time last)."""
    found = [c for c in event.keys.get("changes") or [] if isinstance(c, dict)]
    return sorted(found, key=lambda c: (c.get("changed_at") is None, str(c.get("changed_at") or "")))


def verdict_keys(events: Iterable[EventIn]) -> list[tuple[int, date]]:
    """The (player, game date) of every change the verdict.reaction events carry, once each."""
    out: list[tuple[int, date]] = []
    for e in _of(events, VERDICT_REACTION):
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


def claim(event_id: int, item: str) -> bool:
    """Record that this job answers the event's item; False when it already has."""
    row = db.execute_sql(
        "INSERT INTO ops.event_answers (event_id, job, item) VALUES (%s, %s, %s) "
        "ON CONFLICT DO NOTHING RETURNING 1",
        (event_id, LATE_SCRATCH_JOB, item),
    ).fetchone()
    return row is not None


def release(event_id: int, item: str) -> None:
    db.execute_sql("DELETE FROM ops.event_answers WHERE event_id = %s AND job = %s AND item = %s",
                   (event_id, LATE_SCRATCH_JOB, item))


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


def _send(req: LineupReactReq, team: LineupReactTeam) -> bool:
    """Email one team's owner the swap made or suggested. Never raises: the swap has happened (or
    not) whatever happens here."""
    try:
        found = recipient(team.user_id, team.team_id)
        if found is None:
            log.warning("late_scratch_email_no_recipient", user_id=team.user_id, team_id=team.team_id)
            return False
        user, owned, prefs = found
        sent = NotificationService().send_late_scratch_result(user, owned, email_body(req, team), prefs=prefs)
    except Exception as exc:  # the recipient's queries, or rendering the email
        log.warning("late_scratch_email_failed", team_id=team.team_id, player_id=req.player_id,
                    error=f"{type(exc).__name__}: {exc}")
        return False
    if not sent.success:
        log.warning("late_scratch_email_failed", team_id=team.team_id, player_id=req.player_id, error=sent.error)
    return bool(sent.success)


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

    answered: list[LateScratchAnswer] = []
    total = seen = unreadable = 0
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
            if not await run_db("event_jobs.claim", claim, event.id, item):
                seen += 1
                continue
            try:
                resp = await LateScratchService.react(react)
            except Exception as exc:
                await run_db("event_jobs.release", release, event.id, item)
                raised.append(item)
                log.error("late_scratch_change_failed", event_id=event.id, player_id=react.player_id,
                          error=f"{type(exc).__name__}: {exc}")
                continue
            teams = resp.data.teams if resp.data else []
            mailed = 0
            for team in teams:
                if emails(team):
                    mailed += await asyncio.to_thread(_send, react, team)
            answered.append(LateScratchAnswer(
                event_id=event.id, player_id=react.player_id, game_date=react.game_date, verdict=react.verdict,
                teams=len(teams), applied=sum(1 for t in teams if t.outcome == "applied"), emailed=mailed,
            ))
    log.info("late_scratch_events", events=len(req.events), changes=total, answered=len(answered),
             already_answered=seen, unreadable=unreadable, raised=len(raised))
    data = LateScratchEventsData(changes=total, answered=answered, already_answered=seen, unreadable=unreadable)
    if raised:
        return LateScratchEventsResp(
            status=ApiStatus.SERVER_ERROR,
            message=f"{len(raised)} change(s) could not be answered; send the events again",
            data=data,
        )
    return LateScratchEventsResp(status=ApiStatus.SUCCESS,
                                 message=f"Answered {len(answered)} of {total} change(s)", data=data)
