"""The provider boundary for roster writes.

Every write goes to the private fantasy-writer, which is the only process that
speaks a provider's write protocol. This module fills in what each of its
routes takes (`typestry.fantasy_writer`), so the editor and the transaction
service ask a `RosterWriter` for the write and never build a payload themselves.
The audit row, the idempotency key and the verify-by-re-read stay with the
services; the writer client (`fantasy_writer_client`) stays the transport.
"""

from __future__ import annotations

from typing import Optional, Protocol, Sequence, runtime_checkable

from typestry import fantasy_writer

from schemas.common import FantasyProvider, LeagueInfo
from schemas.lineup_editor import LineupState
from services.clients import fantasy_writer_client
from services.clients.fantasy_writer_client import FantasyWriterRejected, WriterResult
from services.leagues.lineup_planner import Move
from services.leagues.providers.capabilities import ProviderCapabilityMissing


@runtime_checkable
class RosterWriter(Protocol):
    provider: FantasyProvider

    async def apply_lineup(
        self, league_info: LeagueInfo, state: LineupState, moves: Sequence[Move], key: str
    ) -> WriterResult: ...

    async def apply_transaction(
        self, league_info: LeagueInfo, state: LineupState, add: Optional[int], drop: Optional[int], key: str
    ) -> WriterResult: ...

    async def apply_claim(
        self, league_info: LeagueInfo, state: LineupState, add: int, drop: Optional[int], key: str
    ) -> WriterResult: ...

    async def cancel_claim(
        self, league_info: LeagueInfo, state: LineupState, claim_id: str, key: str
    ) -> WriterResult: ...


def _held[Value](value: Optional[Value], name: str) -> Value:
    """Something every write to ESPN carries. Without it nothing is sent, and the services record a refused write."""
    if not value:
        raise FantasyWriterRejected(f"Nothing was sent to ESPN: this team has no {name} stored")
    return value


def _cookies(league_info: LeagueInfo) -> fantasy_writer.EspnCredentials:
    return {"espn_s2": _held(league_info.espn_s2, "ESPN sign-in"), "swid": _held(league_info.swid, "ESPN sign-in")}


def espn_lineup_payload(league_info: LeagueInfo, state: LineupState, moves: Sequence[Move],
                        key: str) -> fantasy_writer.LineupWriteRequest:
    payload: fantasy_writer.LineupWriteRequest = {
        "season": league_info.year,
        "league_id": league_info.league_id,
        "espn_team_id": _held(state.espn_team_id, "ESPN team"),
        "member_id": _held(league_info.swid, "ESPN sign-in"),
        "credentials": _cookies(league_info),
        "scoring_period_id": _held(state.scoring_period_id, "scoring period"),
        "moves": [{"player_id": m.player_id, "from_slot_id": m.from_slot_id, "to_slot_id": m.to_slot_id} for m in moves],
        "idempotency_key": key,
    }
    if state.future:
        # The writer sends a later day as FUTURE_ROSTER; today's writes leave the field out.
        payload["current_scoring_period_id"] = state.current_scoring_period_id
    return payload


def espn_transaction_payload(league_info: LeagueInfo, state: LineupState, add: Optional[int], drop: Optional[int],
                             key: str) -> fantasy_writer.TransactionWriteRequest:
    """An add/drop is today's only, so it says no other day."""
    return {
        "season": league_info.year,
        "league_id": league_info.league_id,
        "espn_team_id": _held(state.espn_team_id, "ESPN team"),
        "member_id": _held(league_info.swid, "ESPN sign-in"),
        "credentials": _cookies(league_info),
        "scoring_period_id": _held(state.scoring_period_id, "scoring period"),
        "add_player_id": add,
        "drop_player_id": drop,
        "idempotency_key": key,
    }


def espn_claim_payload(league_info: LeagueInfo, state: LineupState, add: int, drop: Optional[int],
                       key: str) -> fantasy_writer.ClaimWriteRequest:
    return {
        "season": league_info.year,
        "league_id": league_info.league_id,
        "espn_team_id": _held(state.espn_team_id, "ESPN team"),
        "member_id": _held(league_info.swid, "ESPN sign-in"),
        "credentials": _cookies(league_info),
        "scoring_period_id": _held(state.scoring_period_id, "scoring period"),
        "add_player_id": add,
        "drop_player_id": drop,
        "idempotency_key": key,
    }


def espn_claim_cancel_payload(league_info: LeagueInfo, state: LineupState, claim_id: str,
                              key: str) -> fantasy_writer.ClaimCancelRequest:
    return {
        "season": league_info.year,
        "league_id": league_info.league_id,
        "espn_team_id": _held(state.espn_team_id, "ESPN team"),
        "member_id": _held(league_info.swid, "ESPN sign-in"),
        "credentials": _cookies(league_info),
        "scoring_period_id": _held(state.scoring_period_id, "scoring period"),
        "claim_id": claim_id,
        "idempotency_key": key,
    }


class EspnRosterWriter:
    provider = FantasyProvider.ESPN

    async def apply_lineup(self, league_info, state, moves, key):
        # Looked up on the module at call time so a test can stand in for the transport.
        return await fantasy_writer_client.apply_lineup(espn_lineup_payload(league_info, state, moves, key))  # noqa: TID251 the moves' way to ESPN

    async def apply_transaction(self, league_info, state, add, drop, key):
        return await fantasy_writer_client.apply_transaction(  # noqa: TID251 the moves' way to ESPN
            espn_transaction_payload(league_info, state, add, drop, key)
        )

    async def apply_claim(self, league_info, state, add, drop, key):
        return await fantasy_writer_client.apply_claim(  # noqa: TID251 the moves' way to ESPN
            espn_claim_payload(league_info, state, add, drop, key)
        )

    async def cancel_claim(self, league_info, state, claim_id, key):
        return await fantasy_writer_client.cancel_claim(  # noqa: TID251 the moves' way to ESPN
            espn_claim_cancel_payload(league_info, state, claim_id, key)
        )


class YahooRosterWriter:
    """Not built yet; refuses before anything is sent."""

    provider = FantasyProvider.YAHOO

    async def apply_lineup(self, league_info, state, moves, key):
        raise ProviderCapabilityMissing(self.provider, "lineup_changes")

    async def apply_transaction(self, league_info, state, add, drop, key):
        raise ProviderCapabilityMissing(self.provider, "roster_changes")

    async def apply_claim(self, league_info, state, add, drop, key):
        raise ProviderCapabilityMissing(self.provider, "roster_changes")

    async def cancel_claim(self, league_info, state, claim_id, key):
        raise ProviderCapabilityMissing(self.provider, "roster_changes")


_WRITERS: dict[FantasyProvider, RosterWriter] = {
    FantasyProvider.ESPN: EspnRosterWriter(),
    FantasyProvider.YAHOO: YahooRosterWriter(),
}


def get_roster_writer(provider: FantasyProvider | str) -> RosterWriter:
    return _WRITERS[FantasyProvider(provider)]
