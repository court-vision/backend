"""
Event jobs: what gofer calls when an event lands ("One trigger runner: cron-runner", step 2).

Until step 2 the data platform called these from its own pipelines: the news feed posted each
tick's new items to Dime's event check-ins, and the availability run posted its late scratches to
Dime's events and, one change at a time, to the late-scratch swap, then emailed the owners. Now the
writes are events (migration 0067) and gofer sends them here:

- `dime`: dime.news {items} and dime.verdicts {changes} become Dime's events (services/ai/events.py
  reads the facts itself and records each once, so an event sent twice records nothing new). The bus
  records them only for players on the roster of a team Dime listens on (migration 0075). The kinds
  they replaced, news.stored and verdict.reaction, are still read, so a call made across the switch
  loses nothing.
- `late_scratch`: verdict.reaction {changes}, each answered on every team at notify or act
  (LateScratchService.react) in the order the verdicts changed, and the owner emailed what it did
  or suggests. A pass over a change, and what makes it happen once, are the durable flow's step
  (services/late_scratch_flow.py `run`), which answers the same changes when the flows bring them:
  it doesn't matter which of the two does, or how often. A change some team still waits on, whose
  answer raised or that another call is still answering makes this one answer 500, so gofer sends
  the event again, while the others stay answered.

A verdict.reaction change is the availability run's own record of a change it decided a late
scratch answers: {player_id, game_date, verdict, previous_verdict, reason, source, changed_at}.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Iterable

from pydantic import ValidationError

from cv_core.logging import get_logger
from schemas.autopilot import CheckinStarted
from schemas.common import ApiStatus
from schemas.events import (
    DimeEventsData, DimeEventsResp, EventIn, EventsReq, LateScratchAnswer, LateScratchEventsData,
    LateScratchEventsResp,
)
from schemas.flows import ScratchedPlayer
from services import late_scratch_flow

log = get_logger("event_jobs")

NEWS_STORED = "news.stored"
VERDICT_REACTION = "verdict.reaction"
# What the dime-events job takes since migration 0075, and the kinds those replaced
DIME_NEWS = (NEWS_STORED, "dime.news")
DIME_VERDICTS = (VERDICT_REACTION, "dime.verdicts")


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


def _scratched(event: EventIn, change: dict[str, Any]) -> ScratchedPlayer:
    """The change as the step takes it. Raises on one the swap can't take: a verdict it doesn't answer,
    or keys of another shape."""
    if change.get("verdict") not in late_scratch_flow.ANSWERED_VERDICTS:
        raise ValueError(f"no swap answers the verdict {change.get('verdict')!r}")
    return ScratchedPlayer(
        player_id=change.get("player_id"),
        game_date=change.get("game_date"),
        verdict=change["verdict"],
        previous_verdict=change.get("previous_verdict"),
        reason=str(change["reason"]) if change.get("reason") else None,
        source=change.get("source"),
        changed_at=change.get("changed_at") or event.at,
    )


async def late_scratch(req: EventsReq) -> LateScratchEventsResp:
    """Answer each verdict change the events carry, once, in the order they changed."""
    answers: list[LateScratchAnswer] = []
    total = seen = unreadable = busy = superseded = left = 0
    for event in _of(req.events, VERDICT_REACTION):
        for change in changes(event):
            total += 1
            try:
                scratched = _scratched(event, change)
            except (ValidationError, TypeError, ValueError) as exc:
                unreadable += 1
                log.warning("late_scratch_change_unreadable", event_id=event.id, change=change, error=str(exc))
                continue
            got, held = await late_scratch_flow.run(scratched)
            if got.outcome == "answered":
                answers.append(LateScratchAnswer(
                    event_id=event.id, player_id=scratched.player_id, game_date=scratched.game_date,
                    verdict=scratched.verdict, teams=got.teams, applied=got.applied, emailed=got.emailed,
                ))
            elif got.outcome == "again":
                left += 1
                busy += held
            elif got.outcome == "superseded":
                superseded += 1
            else:
                seen += 1
    log.info("late_scratch_events", events=len(req.events), changes=total, answered=len(answers),
             already_answered=seen, superseded=superseded, busy=busy, unreadable=unreadable, left=left)
    data = LateScratchEventsData(changes=total, answered=answers, already_answered=seen, superseded=superseded,
                                 busy=busy, unreadable=unreadable)
    if left:
        return LateScratchEventsResp(
            status=ApiStatus.SERVER_ERROR,
            message=f"{left} change(s) could not be answered yet; send the events again",
            data=data,
        )
    return LateScratchEventsResp(status=ApiStatus.SUCCESS,
                                 message=f"Answered {len(answers)} of {total} change(s)", data=data)
