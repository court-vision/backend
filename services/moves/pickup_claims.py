"""
How a scheduled pickup's waiver claim stands at ESPN, and what that makes of the pickup (Backboard row `waiver-claims`).

A pickup whose owner let it claim (`claim_on_waivers`) puts the claim in on the evening before its day, when the player is still
on waivers and clears on that day. ESPN runs a league's claims early in the morning, and until then nobody has come or gone:
the pickup stays pending, with the claim's id on it, and looks again from shortly before the run
(services/moves/scheduled_pickup_service.py does the looking and the settling).

These are the rules, without a read or a write in them: `may_claim`, `standing`, `is_gone` and `next_look`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal, Optional

from cv_core.nba_calendar import fantasy_day_start
from schemas.lineup_editor import AcquisitionState, LineupState
from services.leagues.espn_claims import Claims

CLAIM_IN = "claim_in"               # a pending pickup's reason while its claim waits for ESPN's run
CLAIM_UNSEEN = "claim_unseen"       # ... and while ESPN shows neither the claim nor how it ended; its end too, if that stays so
CLAIM_FAILED = "claim_failed"       # ESPN ran it and gave a reason that isn't in LOST

DUPLICATE_CODE = "TRAN_DUPLICATE_PENDING_TRANSACTION"   # the same claim is in already

# ESPN says 3 AM ET and came to it between 3:10 and 4:30 in the leagues we have seen
FIRST_LOOK = timedelta(minutes=30)  # before the run
LOOK_AGAIN = timedelta(minutes=20)
RUN_BY = timedelta(hours=3)         # after the day's start: a claim that ESPN has neither in nor ended by then is gone
GIVE_UP = timedelta(days=1)         # after the day's start: ESPN has long run a claim for that day

# What ESPN says of a claim that it ran and didn't grant (the part after FAILED_), as a pickup's reason
LOST = {
    "INVALIDPLAYERSOURCE": "claim_lost",            # he went to a team before this one
    "ROSTERLIMIT": "roster_full",
    "ACQUISITIONLIMIT": "acquisition_limit",
    "MATCHUPACQUISITIONLIMIT": "acquisition_limit",
    "PLAYERNOTONROSTER": "drop_missing",
}


def may_claim(row, *, period: int, acquisitions: Optional[AcquisitionState]) -> Optional[date]:
    """The day on which a player's waivers have to end for this pickup to claim him now, and None when it may not. That is
    the pickup's own day: ESPN runs the claims as the day begins, so one put in on the day itself is too late, and one on
    somebody who clears later can't be won for it. In a league that bids, a claim needs an amount that nobody was asked for,
    and one that doesn't say whether it does is taken for one."""
    if not getattr(row, "claim_on_waivers", False) or period >= row.scoring_period_id:
        return None
    return None if acquisitions is None or acquisitions.bids else row.nba_date


@dataclass(frozen=True)
class Standing:
    how: Literal["waits", "won", "lost", "unseen"]
    claim_id: Optional[str] = None
    runs_at: Optional[datetime] = None      # waits: when ESPN means to run it
    reason: Optional[str] = None            # won and lost: the pickup's reason
    says: Optional[str] = None              # lost, for a reason of its own: ESPN's word for it


def standing(claims: Claims, board: LineupState, *, claim_id: Optional[str], add: int, drop: Optional[int],
             meant_to_drop: Optional[int]) -> Standing:
    """How a claim on `add`, with `drop` going for him, stands by the team's claims and its roster. `claim_id` is None when
    ESPN's answer to it was lost: then it is known by its two players. `meant_to_drop`: who the pickup was to drop, when
    the claim went in without him."""
    waiting = claims.waiting(claim_id, add, drop)
    if waiting is not None:
        return Standing("waits", waiting.id, waiting.runs_at)
    ended = claims.end_of(claim_id) if claim_id else claims.run_of(add, drop)
    claim_id = claim_id or (ended.id if ended else None)
    on_roster = {p.player_id for p in board.players}
    if (ended is not None and ended.won) or (ended is None and add in on_roster):
        if drop is None and meant_to_drop is not None:
            # The claim went in as an add alone: the one to drop had left already, or is protected and still here
            return Standing("won", claim_id, reason="drop_protected" if meant_to_drop in on_roster else "drop_missing")
        return Standing("won", claim_id, reason="claim_won")
    if ended is None:
        return Standing("unseen", claim_id)
    if add in on_roster:
        return Standing("lost", claim_id, reason="already_on_roster")
    if ended.canceled:
        return Standing("lost", claim_id, reason="claim_canceled")      # by its owner, on ESPN
    reason = LOST.get(ended.why)
    return Standing("lost", claim_id, reason=reason or CLAIM_FAILED, says=None if reason else ended.why)


def may_give_up(row, reason: Optional[str], now: datetime) -> bool:
    """Whether a pickup that is out of attempts may end. One whose claim is in, or may be, goes on looking while ESPN says that
    the claim waits, and until a day after its run whatever else keeps it from finding out: a pickup that has ended can't be
    called off, and the claim would still bring one player and drop the other."""
    may_be_in = row.audit_id is not None and getattr(row, "claim_on_waivers", False)
    return not may_be_in or (reason != CLAIM_IN and now >= fantasy_day_start(row.nba_date) + GIVE_UP)


def is_gone(nba_date: date, now: datetime) -> bool:
    """Whether a claim that was in, and that ESPN now has neither in nor ended, is gone for good. Until then ESPN may be
    running it. The pickup ends with it and is never made a plain add: its owner may have taken it back on ESPN's own site."""
    return now >= fantasy_day_start(nba_date) + RUN_BY


def next_look(nba_date: date, runs_at: Optional[datetime], now: datetime) -> datetime:
    """When to look at a claim that waits: from half an hour before ESPN runs it, since the player it drops may have been
    protected, until ESPN says how it ended."""
    first = (runs_at or fantasy_day_start(nba_date)) - FIRST_LOOK
    return first if now < first else now + LOOK_AGAIN
