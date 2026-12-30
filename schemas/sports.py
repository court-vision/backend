"""The sports a league can play, as the clients read them (`cv_core.sports.table`).

Slots, positions, stats and the length of a lineup are named once, in cv-core; a client draws a
league by the `sport` on it and this table, never by a list of its own.
"""

from __future__ import annotations

from typing import Literal

from cv_core.sports import SportKey
from schemas.common import ApiModel, BaseResponse


class SportSlot(ApiModel):
    id: int                                      # ESPN's
    name: str
    kind: Literal["start", "bench", "ir", "other"]


class SportStat(ApiModel):
    key: str                                     # as in `stats` on a player's line
    label: str
    higher_is_better: bool
    is_rate: bool


class SportTable(ApiModel):
    key: SportKey
    name: str                                    # "Football"
    league: str                                  # "NFL"
    lineup_period: Literal["day", "week"]        # how long one lineup counts for
    flex_slot: str                               # the starting slot that takes the most players
    slots: list[SportSlot]                       # in the order a lineup is drawn
    positions: list[str]
    stats: list[SportStat]


class SportsResp(BaseResponse):
    data: list[SportTable]
