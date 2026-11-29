"""Resolve a fantasy provider's player ids to NBA (nba_api) player ids.

Rosters, matchups and free-agent lists are addressed by the provider's own
player id, but everything that reads `nba.*` -- and every terminal panel --
addresses players by `nba.players.id`. These helpers bridge the two in one
batched query rather than per-player lookups; the adapter's `nba_ids()`
decides which to use and keys the answer the way the provider keys players.

ESPN ids map directly through `nba.players.espn_id`. Yahoo ids have no column
of their own yet (docs/YAHOO_PARITY_PLAN.md P3) and share no namespace with
ESPN's, so Yahoo resolves by normalized name; matching a Yahoo id against
`espn_id` would silently return a different player.
"""

import threading
import time
from typing import Optional

from db.models.nba.players import Player as PlayerModel
from services.player_service import _normalize_name

# ESPN id -> NBA id answers kept for ESPN_ID_MEMO_SECONDS. One page load asks for the
# same roster's ids several times (a Week desk /week read three), and the map changes
# only when data-platform links a player. Only found ids are kept: an id with no
# nba.players row is asked again every time, so a newly linked player resolves at once.
ESPN_ID_MEMO_SECONDS = 300.0
ESPN_ID_MEMO_MAX = 20_000
_espn_memo: dict[int, int] = {}
_espn_memo_started = 0.0
_espn_memo_lock = threading.Lock()


def clear_espn_id_memo() -> None:
    global _espn_memo_started
    with _espn_memo_lock:
        _espn_memo.clear()
        _espn_memo_started = 0.0


def nba_ids_by_espn_id(espn_ids: list[int]) -> dict[int, int]:
    """Map ESPN player ID -> NBA player ID for the ids given."""
    global _espn_memo_started
    if not espn_ids:
        return {}
    found: dict[int, int] = {}
    missing: list[int] = []
    with _espn_memo_lock:
        now = time.monotonic()
        if now - _espn_memo_started >= ESPN_ID_MEMO_SECONDS or len(_espn_memo) >= ESPN_ID_MEMO_MAX:
            _espn_memo.clear()
            _espn_memo_started = now
        for espn_id in espn_ids:
            nba_id = _espn_memo.get(espn_id)
            if nba_id is None:
                missing.append(espn_id)
            else:
                found[espn_id] = nba_id
    if not missing:
        return found
    read = {
        row.espn_id: row.id
        for row in PlayerModel.select(PlayerModel.id, PlayerModel.espn_id)
        .where(PlayerModel.espn_id.in_(missing))
    }
    with _espn_memo_lock:
        _espn_memo.update(read)
    found.update(read)
    return found


def nba_ids_by_name(names: list[str]) -> dict[str, int]:
    """Map normalized player name -> NBA player ID.

    Only players in play count (`Player.in_play`): nba.players also holds
    retired players from the game-history load. Names shared by more than one
    of them are dropped rather than guessed: an absent id costs the caller
    navigation, while a wrong one silently points at another player's stat line.

    Callers must key lookups with `normalize`, the same normalization the
    stored-stat lookups use.
    """
    if not names:
        return {}
    resolved: dict[str, Optional[int]] = {}
    for row in (
        PlayerModel.select(PlayerModel.id, PlayerModel.name_normalized)
        .where(PlayerModel.name_normalized.in_(names) & PlayerModel.in_play())
    ):
        # A second sighting of a name makes it ambiguous; blank it out.
        resolved[row.name_normalized] = (
            None if row.name_normalized in resolved else row.id
        )
    return {name: pid for name, pid in resolved.items() if pid is not None}


def normalize(name: str) -> str:
    """Re-exported so callers need not reach into `player_service`."""
    return _normalize_name(name)
