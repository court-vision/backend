"""The Draft Recap endpoint: a finished room, read back.

The features service works the recap out (`services.drafts.draft_recap_engine`, Rust
plan steps 5b and 5d): the backend reads the room's board facts and its picks,
sends them, and lays the answer out. The board's request is the recap's too, so
the recap and the room can never disagree about what a player was worth. No
Python works a recap out: when the service can't answer, the recap is an error
(503 `PRICING_UNAVAILABLE`).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from schemas.draft import DraftRecapResp
from services.drafts import draft_recap_engine

if TYPE_CHECKING:  # pragma: no cover
    from services.leagues.owned_teams import OwnedDraftSessionContext
    from services.scoring.resolver import ResolvedScoring


class DraftRecapService:

    @staticmethod
    async def get_recap(scoring: "ResolvedScoring", session: "OwnedDraftSessionContext") -> DraftRecapResp:
        """Every pick priced, every seat graded, the standings projected.

        Deliberately not gated on `status`: the arithmetic is defined for a room
        that stopped halfway, and refusing one would only add a way to fail. The
        response says how far the draft got (`complete`, `picks_made`) and the
        page caveats itself.

        Raises `fantasy_client.unavailable()` (503) when the features service
        can't answer or its answer can't be laid out.
        """
        return await draft_recap_engine.recap(scoring, session)
