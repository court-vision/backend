"""
How far people get, from a look at their league to a move on their own team (Backboard row `website-analytics`).

Each step is counted here by the code that does it and not by a page, so an ad blocker hides none and nobody can make one
up, but for `guest_signed_in`: that a guest ended by signing in is their page's word, once for each guest.

A person counts at a step the first time only: when what they just made is the only one they have. That is a look and no
lock, since nobody's move should wait for a count. So somebody who removes their only team and adds another counts twice,
and of two first times in the same instant both may count, or neither.

No point says who it was, as the privacy page promises, so how many went on from one step to the next is read by putting
their totals side by side.
"""

from __future__ import annotations

from functools import wraps
from typing import Callable, ParamSpec

from metrics_client import metric

from cv_core.db.models.provider_connections import ProviderConnection
from cv_core.db.models.teams import Team
from cv_core.db.saved_teams import of_an_account
from cv_core.logging import get_logger
from db.base import db

STEPS = metric("signup.step", "Somebody's first time at a step, from a look at their league to a move on their own team",
               subject="step")

GUEST = "opened a league as a guest"
SIGNED_IN = "signed in from being a guest"      # to a new account or to one they had
ACCOUNT = "made an account"
TEAM = "added a team"
ESPN = "connected ESPN"
MOVE = "sent a move"

# The moves somebody asked for. The rest are automation's, which a new team may have on from the start.
BY_HAND = ("manual", "scheduled")
SENT = ("applied", "applied_unverified")

P = ParamSpec("P")
log = get_logger("signup_steps")


def guest_started(visitor: str) -> None:
    """`visitor` (core/visitors.code_of): every league that they open makes them a new guest, and they count once a day."""
    STEPS.ok(step=GUEST, once=visitor)


def guest_signed_in() -> None:
    STEPS.ok(step=SIGNED_IN)


def account_made() -> None:
    STEPS.ok(step=ACCOUNT)


def _on_the_side(count: Callable[P, None]) -> Callable[P, None]:
    """For the steps below, which read the database: call them where it is open, once the row is there. Whatever goes
    wrong here never reaches the thing that is counted, nor the transaction that it may be in."""
    @wraps(count)
    def counted(*args: P.args, **kwargs: P.kwargs) -> None:
        try:
            with db.atomic():
                count(*args, **kwargs)
        except Exception:
            log.exception("signup_step_not_counted", step=count.__name__)
    return counted


@_on_the_side
def team_made(user_id: int) -> None:
    if _only_one(Team.select(Team.team_id).where((Team.user_id == user_id) & of_an_account())):
        STEPS.ok(step=TEAM)


@_on_the_side
def connection_made(user_id: int, provider: str) -> None:
    if provider == "espn" and _only_one(ProviderConnection.select(ProviderConnection.id).where(
            (ProviderConnection.user == user_id) & (ProviderConnection.provider == provider))):
        STEPS.ok(step=ESPN)


@_on_the_side
def move_sent(audit_id: int) -> None:
    """`audit_id` is the move's row in usr.roster_moves, once ESPN has taken it."""
    from db.models.roster_moves import RosterMove
    move = RosterMove.get_by_id(audit_id)
    if move.source not in BY_HAND:
        return
    theirs = Team.select(Team.team_id).where(Team.user_id == move.user_id)
    if _only_one(RosterMove.select(RosterMove.id).where(
            RosterMove.team.in_(theirs) & RosterMove.source.in_(BY_HAND) & RosterMove.status.in_(SENT))):
        STEPS.ok(step=MOVE)


def _only_one(rows) -> bool:
    return len(rows.limit(2)) == 1
