"""
A team's waiver claims as ESPN has them: the ones that wait, and how the others ended.

Seen on ESPN on 2027-01-02, with claims of our own:

  * What waits is the league's `mPendingTransactions` view, for its own manager alone: the claim is there on the first read
    after it is sent, and gone on the first read after it is taken back. Each says when ESPN will run it (`processDate`,
    3 AM ET of the day his waivers end; the run itself came between 3:10 and 4:30 in the leagues we have seen). The field
    isn't there at all for a team with nothing to say, which reads as nothing pending.
  * How one ended is in the league's list of transactions, `mTransactions2` (services/leagues/espn_transactions.py), as a
    WAIVER row of its own that names the claim (`relatedTransactionId`), under the day ESPN ran it: `executionType`
    PROCESS with the status EXECUTED, or FAILED_ and why; or CANCEL. The claim's own row goes on saying PENDING there
    whatever became of it, so that row says nothing. Asked for a day that has no rows, ESPN answers with today's, so what
    counts is the claim's id and never the day.

A claim is its manager's alone. So it is read for the one team, and never goes in the league's shared copy
(services/leagues/league_reader.py) or to anybody else.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

from schemas.common import LeagueInfo

VIEWS = ("mPendingTransactions", "mTransactions2")
WAIVER, WON, FAILED, CANCELED = "WAIVER", "EXECUTED", "FAILED_", "CANCELED"


@dataclass(frozen=True)
class PendingClaim:
    id: str
    add: int                              # ESPN player ids
    drop: Optional[int]
    runs_at: Optional[datetime] = None    # when ESPN means to run it; None when it doesn't say


@dataclass(frozen=True)
class EndedClaim:
    id: str                               # the claim's own id, not the row's
    status: str                           # EXECUTED | FAILED_<why> | CANCELED
    add: int
    drop: Optional[int]

    @property
    def won(self) -> bool:
        return self.status == WON

    @property
    def canceled(self) -> bool:
        return self.status == CANCELED

    @property
    def why(self) -> str:
        """What ESPN says of a lost one: INVALIDPLAYERSOURCE, ROSTERLIMIT, ..."""
        return self.status.removeprefix(FAILED)


@dataclass(frozen=True)
class Claims:
    """One team's, as of one read."""
    pending: tuple[PendingClaim, ...] = ()
    ended: tuple[EndedClaim, ...] = ()    # of the ESPN day that was read

    def waiting(self, claim_id: Optional[str], add: int, drop: Optional[int]) -> Optional[PendingClaim]:
        """The one with that id, or without one (the answer to it was lost) the one for those two players. ESPN takes no
        second claim for the same two."""
        return next((c for c in self.pending if (c.id == claim_id if claim_id else (c.add, c.drop) == (add, drop))), None)

    def end_of(self, claim_id: str) -> Optional[EndedClaim]:
        return next((c for c in self.ended if c.id == claim_id), None)

    def run_of(self, add: int, drop: Optional[int]) -> Optional[EndedClaim]:
        """How ESPN ran a claim for those two players, when its id isn't known. One that was taken back isn't it: the same
        claim may have been put in again after."""
        return next((c for c in self.ended if (c.add, c.drop) == (add, drop) and not c.canceled), None)


def _players(items: Any) -> tuple[Optional[int], Optional[int]]:
    """Who a claim adds, and who goes for him."""
    who: dict[str, int] = {}
    for item in items if isinstance(items, list) else []:
        if isinstance(item, Mapping) and isinstance(item.get("playerId"), int):
            who.setdefault(str(item.get("type")), item["playerId"])
    return who.get("ADD"), who.get("DROP")


def _rows(payload: Mapping[str, Any], field: str, team_id: int) -> list[Mapping[str, Any]]:
    rows = payload.get(field)
    return [r for r in (rows if isinstance(rows, list) else [])
            if isinstance(r, Mapping) and r.get("type") == WAIVER and r.get("teamId") == team_id]


def _moment(ms: Any) -> Optional[datetime]:
    if not isinstance(ms, int) or isinstance(ms, bool) or ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def parse(payload: Mapping[str, Any], team_id: int) -> Claims:
    """A row that lacks what every claim has is left out."""
    pending, ended = [], []
    for row in _rows(payload, "pendingTransactions", team_id):
        add, drop = _players(row.get("items"))
        if isinstance(row.get("id"), str) and add is not None:
            pending.append(PendingClaim(row["id"], add, drop, _moment(row.get("processDate"))))
    for row in _rows(payload, "transactions", team_id):
        add, drop = _players(row.get("items"))
        claim_id, status = row.get("relatedTransactionId"), str(row.get("status") or "")
        if isinstance(claim_id, str) and add is not None and (status in (WON, CANCELED) or status.startswith(FAILED)):
            ended.append(EndedClaim(claim_id, status, add, drop))
    return Claims(tuple(pending), tuple(ended))


async def read(league_info: LeagueInfo, team_id: int, *, scoring_period_id: Optional[int] = None) -> Claims:
    """The claims of ESPN's team `team_id`, straight from ESPN: nothing of this is kept. `scoring_period_id`: the day whose
    ended ones are wanted, when that isn't ESPN's today. Raises what the provider read raises."""
    from services.leagues.espn_service import EspnService
    from services.leagues.providers.http import provider_get
    from utils.constants import espn_league_url

    params: dict[str, Any] = {"view": list(VIEWS), "rosterForTeamId": team_id}
    if scoring_period_id is not None:
        params["scoringPeriodId"] = scoring_period_id
    return parse(await provider_get("espn", espn_league_url(league_info), params=params,
                                    cookies=EspnService._cookies(league_info)), team_id)
