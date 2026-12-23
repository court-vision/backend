"""Draft Recap: what a finished draft was worth, seat by seat.

A room can be filled four ways (by hand, from a live ESPN room, from an import,
or by the autopicker) and all four land in `usr.draft_picks`, so the recap reads
one shape (`RecapPick`) and never asks where the picks came from.

The arithmetic is the features service's (`fantasy::recap`, asked through
`services.draft_recap_engine`; no Python works a recap out since Rust plan step
5d). Three questions, in the order the page asks them:

- **What was each pick worth?** `value_over_slot` prices a pick against the board
  itself -- the player CV ranked at that overall pick number. Positive means the
  seat beat the slot it was drafting from. `surplus_cv` and `surplus_market` say
  the same thing in rank terms, one against our board and one against ESPN's ADP.
- **Who drafted well?** Seats are graded A-F on the sum of their picks'
  `value_over_slot`, ranked against the other seats in the same room. The grade
  is a claim about this league and nothing else, and the page says so.
- **Who is projected to win what?** Category leagues get each seat's per-category
  z-sum ranked into roto points, plus the head-to-head matrix those z-sums imply.
  Points leagues get projected season value.

Ties take the average of the positions they occupy everywhere in a recap. The
standings are a z-sum approximation of a roto finish, not a season simulation
(what `standings_basis` on the response exists to admit). Nothing drops a pick:
one whose player never resolved, or who has neither a projection nor a baseline
to score, is carried with `value=None`, left out of its seat's sum, and counted
in `unscored`.

What stays here is what only the backend knows about the room: the pick as it
was recorded, and whose board grades the seats (`grade_basis_for`), which is
sent with the request.
"""

from dataclasses import dataclass
from typing import Mapping, Optional

from schemas.draft import GradeBasis, GradeBasisReason, PickSource
from services.draft_market import market_auction_of, market_ladder, market_rank_of, room_basis_for


@dataclass(frozen=True)
class RecapPick:
    """One recorded pick, as the recap reads it — `usr.draft_picks` minus the
    columns the arithmetic has no use for."""

    overall_pick: int
    round: Optional[int] = None
    slot: Optional[int] = None
    by_me: bool = False
    source: PickSource = "manual"
    player_id: Optional[int] = None
    espn_player_id: Optional[int] = None
    espn_team_id: Optional[int] = None
    player_name: Optional[str] = None
    bid: Optional[float] = None


GRADE_BASIS_REASONS = (
    "espn_league", "league_less_room", "linked_espn_draft", "provider_not_espn",
    "no_market_snapshot", "no_auction_values",
)


def grade_basis_for(
    league,
    espn_league_id: Optional[int],
    market: Mapping[int, Mapping],
    rank_type: str,
    draft_type: str = "snake",
) -> tuple[GradeBasis, GradeBasisReason]:
    """Whose board grades the seats, and why.

    The board's own rule (`room_basis_for`) first: an ESPN room grades on ESPN's
    board. Then one more way to fall back — a snapshot can rank players without
    pricing them, and a ladder with nothing on its rungs prices every pick at
    nothing, so a room with no auction values at all grades on CV instead and
    says so rather than handing every seat the same letter.
    """
    has_market = any(market_rank_of(row, rank_type) is not None for row in market.values())
    basis, reason = room_basis_for(league, espn_league_id, has_market)
    if basis != "espn":
        return basis, reason
    if draft_type == "auction":
        priced = any(market_auction_of(row, rank_type) is not None for row in market.values())
    else:
        priced = any(value is not None for _pid, value in market_ladder(market, rank_type))
    if not priced:
        return "cv", "no_auction_values"
    return basis, reason
