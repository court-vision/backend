"""The scheduled pickups that a team still has to make: each will take one of the league's adds, which ESPN's own counter
doesn't show yet. Whoever asks whether an add still fits counts them (`services.leagues.acquisitions.budget_block`)."""

from __future__ import annotations

from datetime import date
from typing import Optional

from db.models.scheduled_pickups import ScheduledPickup


def days(team_id: int, besides: Optional[int] = None) -> list[date]:
    """The day each of them is for, whoever scheduled it. One whose move is out at ESPN isn't counted: ESPN has it by now,
    and its counter shows it. `besides`: the player whose own pickup isn't counted, for a question about that very pickup."""
    where = ((ScheduledPickup.team == team_id) & (ScheduledPickup.status == "pending")
             & ScheduledPickup.audit_id.is_null(True))
    if besides is not None:
        where &= ScheduledPickup.add_player_id != besides
    return [row.nba_date for row in ScheduledPickup.select(ScheduledPickup.nba_date).where(where)]
