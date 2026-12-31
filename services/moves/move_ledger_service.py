"""
The move ledger's route: a team's moves (the AI desk's "How moves went", and Dime's
`get_move_outcomes`). The reading is services/moves/move_ledger.py; the data platform's
`move_ledger` pipeline writes the rows.
"""

from __future__ import annotations

from datetime import date
from typing import Optional

from services.leagues.owned_teams import OwnedTeamContext
from cv_core.errors import NotFoundError
from db.base import run_db
from schemas.common import ApiStatus, FantasyProvider
from schemas.move_outcomes import MoveOutcomeListData, MoveOutcomeListResp
from services.moves import move_ledger
from services.leagues.lineup_snapshot_service import league_ref, public_league_info

NOT_FOUND = "MOVE_LEDGER_NOT_FOUND"


async def query_for_team(team: OwnedTeamContext, *, scope: str = "team", sources: tuple[str, ...] = (),
                         nba_player_id: Optional[int] = None, since: Optional[date] = None,
                         limit: int = 20) -> move_ledger.OutcomeQuery:
    info = public_league_info(team)
    if info.provider != FantasyProvider.ESPN:
        raise NotFoundError(NOT_FOUND, "The move ledger is kept for ESPN teams only")
    key = league_ref(info)
    own = await run_db("move_ledger.own_team", move_ledger.own_provider_team_id, key, info)
    return move_ledger.OutcomeQuery(
        team_id=team.team_id, key=key, provider_team_id=own, scope=scope, sources=tuple(sources),
        nba_player_id=nba_player_id, since=since, limit=limit,
    )


class MoveLedgerService:

    @staticmethod
    async def for_team(team: OwnedTeamContext, *, scope: str = "team", sources: tuple[str, ...] = (),
                       nba_player_id: Optional[int] = None, since: Optional[date] = None,
                       limit: int = 50) -> MoveOutcomeListResp:
        """The team's moves (or its whole league's), newest first, with a per-source summary."""
        q = await query_for_team(team, scope=scope, sources=sources, nba_player_id=nba_player_id,
                                 since=since, limit=limit)
        found = await run_db("move_ledger.read", move_ledger.read_outcomes, q)
        return MoveOutcomeListResp(
            status=ApiStatus.SUCCESS,
            message="Move outcomes retrieved",
            data=MoveOutcomeListData(team_id=team.team_id, scope=scope, **found),
        )
