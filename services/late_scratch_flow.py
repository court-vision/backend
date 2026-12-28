"""
The answer to a late scratch, as a step of a durable flow on Restate (Backboard row `restate-flows`): the
LateScratch object, keyed by the player and the night.

    data platform   a look at the availability source finds a verdict that changed
    flows   LateScratch/{game date}-{player}   keeps the newest change, and asks
         -> backend  /flows/late-scratches/answer      `answer`: the swap, on every team that wants one
    flows:  asks again when a team couldn't be answered yet

What a swap is and which teams want one: services/late_scratch_service.py. This is the once: a change (the
player, the night and when the verdict changed) is claimed in usr.late_scratches before it is answered and
marked answered after its emails, and each team's answer has a row of its own in usr.late_scratch_teams,
recorded before its email, so a change brought twice neither swaps nor emails twice. An email gets one try for
that: one that couldn't be sent, or whose process died first, is not sent later, and `answered` says that every
team had its turn, not that every email went (`emailed` counts those that did). gofer's old event job
(services/event_jobs.py) goes through `run` too, so it doesn't matter which of the two brings it.

- A team that may do better on a later pass (RETRIED: its board could not be read, say) is left for that
  pass, and the change is let go of: `again`, a minute on, then further out each time, until his game tips.
- A pass that raised is let go of the same way. One whose process died holds its claim for CLAIM_LEASE.
- A change the verdict has since moved past is not answered: the newer change has its own, so a late one
  never benches a player who is back.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Literal, NamedTuple, Optional, Sequence, get_args

from metrics_client import in_a_row, metric
from peewee import fn

from cv_core.errors import ProviderAuthError
from cv_core.logging import get_logger
from cv_core.nba_calendar import DAY_ROLLOVER_HOUR_ET, nba_date_et
from db.base import db, run_db
from db.models.late_scratches import LateScratch, LateScratchTeam
from cv_core.db.models.nba.availability import PlayerAvailability
from cv_core.db.models.nba.games import Game
from schemas.flows import ScratchAnswer, ScratchedPlayer
from schemas.lineup_editor import LineupReactReq, LineupReactTeam, ReactionVerdict
from services.flow_emails import recipient
from services.notification_service import NotificationService
from services.scheduled_pickup_service import et_at

log = get_logger("late_scratch_flow")

# The verdicts a swap answers
ANSWERED_VERDICTS = get_args(ReactionVerdict)
# The outcomes an owner hears about: a swap made, or one to make (suggested at notify, or one act
# couldn't make)
EMAILED_OUTCOMES = ("applied", "planned", "rejected", "failed")
# A team's answer that a later pass may get right: its board could not be read, an unexpected error before
# any write, or another change held its lock. Such a team is asked about again until the game tips; every
# other outcome is final, a write that may have landed above all.
RETRIED = frozenset({("failed", "read_failed"), ("failed", "unexpected_error"), ("skipped", "busy")})
# How long a claim that was never marked answered holds: past the 10 minutes a caller waits for a pass, so
# one still answering is never overtaken, and a claim whose process died is taken again.
CLAIM_LEASE = timedelta(minutes=15)
# When a change left unanswered is asked about again: this soon at first, twice as far out each time
RETRY_FIRST, RETRY_MOST = timedelta(minutes=1), timedelta(minutes=10)

ANSWERS = metric(
    "late_scratch.answer", "A late scratch answered on the teams that start him, or could: from the news, or from 6 AM ET on "
    "the day of his game, to our answer",
    unit="s", alert=in_a_row(
        1, level="warning", title="A late scratch went unanswered on a team",
        do="The teams are in the point's detail; check their lineups before the next tip. read_failed: the team's board "
           "couldn't be read. writer_unavailable or write_uncertain: the swap may have gone through or not, so look at "
           "the board and the writer's log. busy: another change held the team too long. Anything else is ours, and "
           "the log has it."))
# The fixed words a team's failure may come with; any other is the writer's own message, which can name a player
FAILED_WHYS = ("read_failed", "unexpected_error", "write_uncertain", "busy")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


# ------------------------------- the ledger ------------------------------- #


@dataclass(frozen=True)
class Claim:
    """`claimed`: answer it now. `busy`: another pass has it and may still be answering. `done`: answered."""

    state: Literal["claimed", "busy", "done"]
    at: Optional[datetime] = None      # when this claim was made, which is how it is let go of
    tries: int = 0                     # how many times the change has been claimed, this one included
    unfinished: bool = False           # the pass before left a team waiting (`claim` says how it is known)


def _key(req: ScratchedPlayer) -> tuple[int, date, datetime]:
    return req.player_id, req.game_date, req.changed_at


def _of(ledger: type[LateScratch] | type[LateScratchTeam], req: ScratchedPlayer) -> tuple:
    return (ledger.player_id == req.player_id, ledger.game_date == req.game_date, ledger.changed_at == req.changed_at)


def claim(req: ScratchedPlayer) -> Claim:
    """Take the change. One claimed longer ago than the lease and never answered is taken again.

    A pass that let go of it had more to do. One that never did either died, or answered every team and couldn't mark
    the change: it is the first if no team has an answer."""
    state, at, tries, unfinished = db.execute_sql(
        "WITH was AS (SELECT claimed_at FROM usr.late_scratches"
        " WHERE player_id = %s AND game_date = %s AND changed_at = %s),"
        " taken AS ("
        " INSERT INTO usr.late_scratches AS s (player_id, game_date, changed_at, verdict, claimed_at, tries)"
        " VALUES (%s, %s, %s, %s, now(), 1)"
        " ON CONFLICT (player_id, game_date, changed_at) DO UPDATE SET claimed_at = now(), tries = s.tries + 1"
        " WHERE s.answered_at IS NULL AND (s.claimed_at IS NULL OR s.claimed_at < now() - %s)"
        " RETURNING claimed_at, tries)"
        " SELECT CASE WHEN EXISTS (SELECT 1 FROM taken) THEN 'claimed'"
        " WHEN (SELECT answered_at FROM usr.late_scratches"
        "       WHERE player_id = %s AND game_date = %s AND changed_at = %s) IS NULL THEN 'busy' ELSE 'done' END,"
        " (SELECT claimed_at FROM taken), (SELECT tries FROM taken),"
        " (SELECT claimed_at IS NULL OR NOT EXISTS (SELECT 1 FROM usr.late_scratch_teams"
        "   WHERE player_id = %s AND game_date = %s AND changed_at = %s) FROM was)",
        (*_key(req), *_key(req), req.verdict, CLAIM_LEASE, *_key(req), *_key(req)),
    ).fetchone()
    return Claim(state, at, tries or 0, bool(unfinished))


def close(req: ScratchedPlayer) -> None:
    """Every team is done with the change, or there is nothing left to do about it."""
    (LateScratch.update(answered_at=fn.now())
     .where(*_of(LateScratch, req), LateScratch.answered_at.is_null()).execute())


def release(req: ScratchedPlayer, held: Claim) -> None:
    """Let go of a claim, for a later pass. One that was overtaken since is the other pass's now."""
    (LateScratch.update(claimed_at=None)
     .where(*_of(LateScratch, req), LateScratch.answered_at.is_null(), LateScratch.claimed_at == held.at).execute())


def answered_teams(req: ScratchedPlayer) -> frozenset[int]:
    """The teams an earlier pass over this change already answered."""
    rows = LateScratchTeam.select(LateScratchTeam.team).where(*_of(LateScratchTeam, req)).tuples()
    return frozenset(team_id for (team_id,) in rows)


def team_answered(req: ScratchedPlayer, team_id: int) -> None:
    """Record one team's answer: a later pass skips the team, so it is never swapped or emailed twice for
    the change. Recorded before its email is sent: a process that dies between the two loses that email
    (as a failed send does) rather than sending it twice."""
    (LateScratchTeam.insert(player_id=req.player_id, game_date=req.game_date, changed_at=req.changed_at, team=team_id)
     .on_conflict_ignore().execute())


# ------------------------------- where the change stands ------------------------------- #


@dataclass(frozen=True)
class Standing:
    """The player's verdict for that night as it is now, and his game's tip."""

    verdict: str
    changed_at: Optional[datetime] = None
    tip_at: Optional[datetime] = None          # None: not known
    started: bool = False                      # the game isn't `scheduled` any more

    def past(self, req: ScratchedPlayer) -> bool:
        """Whether the verdict has changed again since."""
        return self.verdict != req.verdict or (self.changed_at is not None and self.changed_at > req.changed_at)

    def over(self, req: ScratchedPlayer, now: datetime) -> bool:
        """Whether his game has tipped, so no lineup can change for him. By its date when the tip isn't known."""
        if self.tip_at is None:
            return self.started or req.game_date < nba_date_et(now)
        return self.started or self.tip_at <= now


def standing(player_id: int, game_date: date) -> Standing:
    row = PlayerAvailability.get_or_none(PlayerAvailability.player == player_id,
                                         PlayerAvailability.game_date == game_date)
    if row is None:
        return Standing("available")
    game = Game.get_or_none(Game.game_id == row.game_id) if row.game_id else None
    if game is None:
        return Standing(row.verdict, _aware(row.changed_at))
    tip = et_at(game.game_date, game.start_time_et) if game.start_time_et is not None else None
    return Standing(row.verdict, _aware(row.changed_at), tip, game.status not in (None, "scheduled"))


def again_at(now: datetime, tries: int, tip_at: Optional[datetime]) -> datetime:
    """When a change that a team still waits on is asked about again, with a last try just before the tip."""
    at = now + min(RETRY_FIRST * 2 ** min(max(tries - 1, 0), 10), RETRY_MOST)
    return at if tip_at is None else min(at, max(now + RETRY_FIRST, tip_at - 2 * RETRY_FIRST))


# ------------------------------- the email ------------------------------- #


def emails(team: LineupReactTeam) -> bool:
    return bool(team.moves) and team.outcome in EMAILED_OUTCOMES


def email_body(req: ScratchedPlayer, team: LineupReactTeam) -> dict[str, Any]:
    """What the late-scratch email says (NotificationService.send_late_scratch_result)."""
    return {
        "outcome": team.outcome,
        "level": team.level,
        "reason": team.reason,
        "player_name": team.player_name,
        "verdict": req.verdict,
        "injury": req.reason,
        "source": req.source,
        "changed_at": req.changed_at.isoformat(),
        "moves": [m.model_dump() for m in team.moves],
        "verified": team.verified,
    }


async def _send(req: ScratchedPlayer, team: LineupReactTeam) -> bool:
    """Email one team's owner the swap made or suggested. Never raises: the swap has happened (or
    not) whatever happens here. The recipient's queries run on a pooled connection (run_db); the
    send itself is an outside call, off the loop."""
    try:
        found = await run_db("late_scratch.recipient", recipient, team.user_id, team.team_id)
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


# ------------------------------- the step ------------------------------- #


class Pass(NamedTuple):
    """One pass over a change: its answer, and whether it found another pass at it."""

    answer: ScratchAnswer
    busy: bool = False


def retries(team: LineupReactTeam) -> bool:
    return (team.outcome, team.reason) in RETRIED


def _swap(req: ScratchedPlayer) -> LineupReactReq:
    return LineupReactReq(player_id=req.player_id, game_date=req.game_date, verdict=req.verdict,
                          previous_verdict=req.previous_verdict, reason=req.reason[:100] if req.reason else None,
                          source=req.source, changed_at=req.changed_at)


def _record(req: ScratchedPlayer, settled: Sequence[LineupReactTeam]) -> None:
    """One pass's answer: failed if one of its teams was left as it was by a failure, else ok if one got an answer (a
    swap, a suggestion, or that no swap is better). A no from ESPN, or an ended sign-in, is a normal one. Nothing when
    no team had a lineup to change."""
    # A verdict on a later day's game is asked about when that day begins, and no answer is late before then: one that is
    # given earlier took no time
    asked = max(_aware(req.changed_at), et_at(req.game_date, time(DAY_ROLLOVER_HOUR_ET)))
    late: dict[str, Any] = {"value": max(0, round((_now() - asked).total_seconds()))}
    about: dict[str, Any] = {"player": req.player_id, "game_date": req.game_date.isoformat()}
    failed = [t for t in settled if t.outcome == "failed" or (t.outcome, t.reason) in RETRIED]
    if failed:
        why = failed[0].reason or ""
        ANSWERS.failed(why if why in FAILED_WHYS else "writer_unavailable",
                       detail={**about, "teams": [t.team_id for t in failed]}, **late)
    elif any(t.outcome in ("applied", "planned", "noop") for t in settled):
        ANSWERS.ok(detail=about, **late)
    elif no := [t for t in settled if t.outcome == "rejected"]:
        expired = (no[0].reason or "").startswith(ProviderAuthError.error_code)
        ANSWERS.refused("sign-in expired" if expired else "ESPN said no",
                        detail={**about, "teams": [t.team_id for t in no]}, **late)


async def _let_go(req: ScratchedPlayer, held: Claim) -> None:
    """Release the claim. If even that fails, the lease frees it later."""
    try:
        await run_db("late_scratch.release", release, req, held)
    except Exception as exc:
        log.warning("late_scratch_release_failed", player_id=req.player_id, error=f"{type(exc).__name__}: {exc}")


async def run(req: ScratchedPlayer) -> Pass:
    """One pass over the change: every team that wants it answered, once."""
    from services.late_scratch_service import LateScratchService

    if req.verdict not in ANSWERED_VERDICTS:
        return Pass(ScratchAnswer(outcome="superseded"))
    held = await run_db("late_scratch.claim", claim, req)
    if held.state == "done":
        return Pass(ScratchAnswer(outcome="known"))
    if held.state == "busy":
        return Pass(ScratchAnswer(outcome="again", due_at=_now() + RETRY_FIRST), busy=True)
    stands: Optional[Standing] = None
    told: list[LineupReactTeam] = []        # the teams whose answer is kept, so no later pass has them
    try:
        stands = await run_db("late_scratch.standing", standing, req.player_id, req.game_date)
        if stands.past(req) or stands.over(req, _now()):
            outcome = "superseded" if stands.past(req) else "known"
            log.info("late_scratch_change_closed", player_id=req.player_id, verdict=req.verdict, outcome=outcome,
                     stored=stands.verdict, tip_at=stands.tip_at)
            await run_db("late_scratch.close", close, req)
            if outcome == "known" and held.unfinished:
                ANSWERS.failed("his game started first", detail={
                    "player": req.player_id, "game_date": req.game_date.isoformat(), "tries": held.tries})
            return Pass(ScratchAnswer(outcome=outcome))
        done = await run_db("late_scratch.answered_teams", answered_teams, req)
        resp = await LateScratchService.react(_swap(req), skip=done)
        teams = resp.data.teams if resp.data else []
        # A team that may do better later is left for the next pass, while there is one
        later = [] if stands.over(req, _now()) else [t for t in teams if retries(t)]
        waiting = {t.team_id for t in later}
        mailed, settled = 0, [t for t in teams if t.team_id not in waiting]
        for team in settled:
            await run_db("late_scratch.team_answered", team_answered, req, team.team_id)
            told.append(team)
            if emails(team):
                mailed += await _send(req, team)
    except Exception as exc:
        _record(req, told)
        await _let_go(req, held)
        log.error("late_scratch_change_failed", player_id=req.player_id, error=f"{type(exc).__name__}: {exc}")
        return Pass(ScratchAnswer(outcome="again",
                                  due_at=again_at(_now(), held.tries, stands.tip_at if stands else None)))
    _record(req, settled)
    counts = {"teams": len(settled), "applied": sum(1 for t in settled if t.outcome == "applied"), "emailed": mailed}
    if later:
        # The teams answered keep their rows; the change is asked about again for the rest
        await _let_go(req, held)
        log.warning("late_scratch_change_retry", player_id=req.player_id, teams=sorted(waiting),
                    reasons=[t.reason for t in later], tries=held.tries)
        return Pass(ScratchAnswer(outcome="again", due_at=again_at(_now(), held.tries, stands.tip_at), **counts))
    try:
        await run_db("late_scratch.close", close, req)
    except Exception as exc:  # the swap and emails are done, and each team's row says so
        log.warning("late_scratch_answer_not_marked", player_id=req.player_id, error=f"{type(exc).__name__}: {exc}")
    return Pass(ScratchAnswer(outcome="answered", **counts))


async def answer(req: ScratchedPlayer) -> ScratchAnswer:
    got = (await run(req)).answer
    log.info("late_scratch_answer", player_id=req.player_id, game_date=req.game_date.isoformat(), verdict=req.verdict,
             outcome=got.outcome, teams=got.teams, applied=got.applied, emailed=got.emailed)
    return got
