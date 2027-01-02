"""
ESPN's own record of a league's roster moves: the `mTransactions2` view of the league
endpoint (the union with ESPN, step 1). Court Vision keeps every move it sends
(usr.roster_moves); this is the other half, the moves made on ESPN itself.

What ESPN gives, as read on a public points league of the 2025-26 season and, since
2026-12-03, on private leagues of this one. A trade has not been seen yet, so the parse keeps
what it knows and drops the rest without failing:

  * One call is one fantasy day (`scoringPeriodId`) for the whole league, a few kilobytes
    in 0.1 to 0.4 s. No call spans days and no filter widens it.
  * A transaction is filed under the day it counts for, not the day it was made: an add, a
    drop or a same-day change under the day it was made, a lineup set ahead under the day it
    is for. `proposedDate` (milliseconds) is when it was made.
  * `type` is FREEAGENT (an add, usually with its drop), WAIVER (a claim), ROSTER (a same-day
    change: a drop, a lineup move) or FUTURE_ROSTER (a lineup set ahead). `status` is
    EXECUTED, CANCELED for a claim the manager withdrew, or FAILED_ and ESPN's word for why
    it didn't grant one. How a claim ended is a row of its own, which names the claim
    (`relatedTransactionId`); services/leagues/espn_claims.py follows one.
  * `items` are ADD, DROP and LINEUP, each with the player and the lineup slots he left and
    took (-1 off the roster).
  * On a league with daily lineups, a lineup set ahead comes back a second time: as its day
    begins (08:00 UTC) ESPN files it again in that day's list, with `proposedDate` that
    moment and `scoringPeriodId` 0. The parse keeps it as it came; the reader of the list
    tells it from a move someone made (services/desks/team_activity_service.py, `is_replay`).

Nothing is stored. A day's list is kept in this process (`read_day`): a day ESPN has moved
past for hours, since nothing is filed under it any more, today's for a minute, a day ahead
for a few. Those last two only while the league is at the same mark
(services/leagues/league_reader.py), so a page that was told of a move reads the list with it. A
league whose read just failed is left alone for half a minute, so a page that asks again
doesn't wait on ESPN again.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Optional

from cv_core.logging import get_logger
from cv_core.sports import sport_of
from schemas.common import LeagueInfo

log = get_logger(__name__)

VIEW = "mTransactions2"
ITEM_KINDS = {"ADD": "add", "DROP": "drop", "LINEUP": "lineup"}

# How long a day's list is kept, by where the day stands against ESPN's own
SETTLED_TTL_S = 6 * 3600.0        # a day ESPN has moved past
TODAY_TTL_S = 60.0
AHEAD_TTL_S = 300.0               # lineups set ahead: nobody waits on these
FAILED_PAUSE_S = 30.0
MAX_KEPT = 4000                   # days kept, over every league

# One window's reads: a few at a time, so a team's log never takes every ESPN slot, and done
# (or given up on) inside the deadline
AT_ONCE = 4
READ_TIMEOUT_S = 3.0
DEADLINE_S = 4.0


@dataclass(frozen=True)
class Item:
    kind: str                         # add | drop | lineup
    player_id: int                    # ESPN player id
    from_slot_id: Optional[int]       # the lineup slot he left; None off the roster
    to_slot_id: Optional[int]


@dataclass(frozen=True)
class Transaction:
    id: str                           # ESPN's own id for it
    team_id: int                      # ESPN's team id inside the league
    at: datetime                      # when it was made
    scoring_period_id: int            # the day it counts for
    type: str                         # FREEAGENT | WAIVER | ROSTER | FUTURE_ROSTER | one not seen yet
    status: str                       # EXECUTED | CANCELED | one not seen yet
    items: tuple[Item, ...]           # the items this build knows; a trade's are not among them
    unread_items: int = 0             # items of a kind it doesn't
    related_id: Optional[str] = None  # the claim that a WAIVER row ended


def _slot(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _item(raw: Any) -> Optional[Item]:
    if not isinstance(raw, Mapping):
        return None
    kind, player_id = ITEM_KINDS.get(raw.get("type")), raw.get("playerId")
    if kind is None or not isinstance(player_id, int) or isinstance(player_id, bool):
        return None
    return Item(kind=kind, player_id=player_id, from_slot_id=_slot(raw.get("fromLineupSlotId")),
                to_slot_id=_slot(raw.get("toLineupSlotId")))


def parse(payload: Any) -> tuple[Transaction, ...]:
    """A day's transactions off ESPN's payload. A row missing what every row has (its id,
    team, day or time) is left out; an item of a kind not known here is counted, not kept."""
    rows = payload.get("transactions") if isinstance(payload, Mapping) else None
    out: list[Transaction] = []
    for raw in rows if isinstance(rows, list) else []:
        if not isinstance(raw, Mapping):
            continue
        tx_id, team_id, period, made = (raw.get("id"), raw.get("teamId"), raw.get("scoringPeriodId"),
                                        raw.get("proposedDate"))
        if (not isinstance(tx_id, str) or not tx_id
                or any(not isinstance(v, int) or isinstance(v, bool) for v in (team_id, period, made))):
            continue
        try:
            at = datetime.fromtimestamp(made / 1000, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            continue
        raw_items = raw.get("items") if isinstance(raw.get("items"), list) else []
        items = tuple(i for i in (_item(r) for r in raw_items) if i is not None)
        related = raw.get("relatedTransactionId")
        out.append(Transaction(id=tx_id, team_id=team_id, at=at, scoring_period_id=period,
                               type=str(raw.get("type") or ""), status=str(raw.get("status") or ""),
                               items=items, unread_items=len(raw_items) - len(items),
                               related_id=related if isinstance(related, str) else None))
    return tuple(out)


# ------------------------------- the read ------------------------------- #

_kept: dict[tuple, tuple[float, tuple[Transaction, ...]]] = {}
_failed: dict[tuple, float] = {}


def _league_key(league_info: LeagueInfo) -> tuple:
    """A league as one set of cookies reads it. The cookies are in the key, hashed, so what one
    account read is never handed to another."""
    who = hashlib.sha256(f"{league_info.swid or ''}|{league_info.espn_s2 or ''}".encode()).hexdigest()
    return (sport_of(league_info).key, int(league_info.year), int(league_info.league_id), who)


def _settled(period: int, today: int) -> bool:
    # The day before today's is still today's on ESPN until its day turns (3 AM ET)
    return period < today - 1


def _ttl(period: int, today: int) -> float:
    if _settled(period, today):
        return SETTLED_TTL_S
    return TODAY_TTL_S if period <= today else AHEAD_TTL_S


def _keep(key: tuple, until: float, found: tuple[Transaction, ...], now: float) -> None:
    if len(_kept) >= MAX_KEPT:
        for stale in [k for k, (expires, _) in _kept.items() if expires <= now]:
            del _kept[stale]
        while len(_kept) >= MAX_KEPT:
            del _kept[next(iter(_kept))]
    _kept[key] = (until, found)


def _day_key(league: tuple, period: int, today: int, mark: str) -> tuple:
    return (*league, period, None if _settled(period, today) else mark)


async def read_day(league_info: LeagueInfo, period: int, *, today: int, mark: str = ""
                   ) -> tuple[Transaction, ...]:
    """The league's transactions filed under one ESPN day, kept as the module says. `mark`: the league's
    (services/leagues/league_reader.py). Raises what the provider read raises (a refused cookie, an outage, a full queue)."""
    from services.leagues.espn_service import EspnService
    from services.leagues.providers.http import provider_get
    from utils.constants import espn_league_url

    league = _league_key(league_info)
    key, now = _day_key(league, int(period), today, mark), time.monotonic()
    kept = _kept.get(key)
    if kept is not None and now < kept[0]:
        return kept[1]
    payload = await provider_get(
        "espn", espn_league_url(league_info),
        params={"view": [VIEW], "scoringPeriodId": int(period)},
        cookies=EspnService._cookies(league_info), timeout=READ_TIMEOUT_S)
    found = parse(payload)
    _keep(key, time.monotonic() + _ttl(int(period), today), found, now)
    return found


async def read_days(league_info: LeagueInfo, periods: Iterable[int], *, today: int, mark: str = ""
                    ) -> tuple[list[Transaction], bool]:
    """The league's transactions filed under `periods`, and whether every day was read. A day
    that failed, or wasn't in by the deadline, is left out and the read says so; one day's
    failure never costs the others, and the days already kept are given either way."""
    wanted = sorted({int(p) for p in periods if int(p) >= 1})
    league, now = _league_key(league_info), time.monotonic()
    found: list[Transaction] = []
    missing: list[int] = []
    for period in wanted:
        kept = _kept.get(_day_key(league, period, today, mark))
        if kept is not None and now < kept[0]:
            found.extend(kept[1])
        else:
            missing.append(period)
    if not missing:
        return found, True
    if now < _failed.get(league, 0.0):
        return found, False
    gate = asyncio.Semaphore(AT_ONCE)

    async def one(period: int) -> tuple[Transaction, ...]:
        async with gate:
            return await read_day(league_info, period, today=today, mark=mark)

    tasks = {asyncio.ensure_future(one(p)): p for p in missing}  # noqa: TID251 reads side by side, stopped at the deadline
    done, late = await asyncio.wait(tasks, timeout=DEADLINE_S)
    for task in late:
        task.cancel()
    failed: dict[int, str] = {tasks[t]: "deadline" for t in late}
    for task in done:
        exc = task.exception()
        if exc is None:
            found.extend(task.result())
        else:
            failed[tasks[task]] = type(exc).__name__
    if failed:
        if len(_failed) >= MAX_KEPT:
            _failed.clear()
        _failed[league] = time.monotonic() + FAILED_PAUSE_S
        log.warning("espn_transactions_unread", league_id=league_info.league_id, days=len(missing),
                    failed={str(day): why for day, why in sorted(failed.items())})
    return found, not failed


def forget() -> None:
    """Drop everything kept (tests)."""
    _kept.clear()
    _failed.clear()
