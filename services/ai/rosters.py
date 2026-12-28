"""
Each team's roster as Dime last read it (usr.autopilot_rosters, migration 0075).

Dime reads a team's roster from ESPN (services/ai/events.roster_ids), so without these rows the
database couldn't tell whether a news item or a verdict change is about a player Dime cares for, and
every team would be asked about every one of them (125 calls on 2026-12-17, none of which recorded
anything). The data platform reads them at each look at the news and the availability: the functions
usr.dime_teams_of_players and usr.dime_teams_of_news (migration 0083) name the teams that listen
(unpaused, still its owner's, Late scratches at AI) and have the player on the roster stored here,
and only those are looked at (services/team_flow.py).

The rows follow the roster three ways:
- every fresh ESPN read of a team's board in `events.roster_ids` writes the whole roster
  (`remember`): the event path, Dime's own tool, and each check-in look of a team that listens;
- every add or drop Court Vision sends moves it (`moved`, from RosterTransactionService._write,
  which every one goes through), so Dime's own pickups and the owner's moves made here count at once;
- a team that starts to listen is looked at at once (services/ai/levels.py), and the look reads it.
A move made on ESPN itself shows at the team's next look, three or more a day.

The look stays the judge: services/ai/events.receive reads the live roster again before it
records anything, and goes by the one stored here when ESPN can't be read (`last_read`). A team the
server would not run (its owner without CV AI access, or the kill switches off) has its rows dropped
there (`drop`, `drop_all`), so its players start nothing.

None of these raises: a failed write is logged, and the roster is written again at the next read.
"""

from __future__ import annotations

from datetime import datetime
from typing import Iterable, Optional

from cv_core.logging import get_logger
from db.base import db, db_operation

log = get_logger("ai_rosters")


def _remember(team_id: int, player_ids: Iterable[int], read_since: Optional[datetime] = None) -> int:
    ids = sorted({int(p) for p in player_ids if p})
    if not ids:
        return 0        # an empty read is a bad read: the last good roster stands
    with db.atomic():
        # A player stored after the read began (an add Court Vision sent meanwhile) stays: the read
        # may have been made before ESPN took it
        db.execute_sql(
            "DELETE FROM usr.autopilot_rosters WHERE team_id = %s AND NOT (player_id = ANY (%s))"
            " AND (%s::timestamptz IS NULL OR read_at < %s::timestamptz)",
            (team_id, ids, read_since, read_since))
        db.execute_sql(
            "INSERT INTO usr.autopilot_rosters (team_id, player_id, read_at)"
            " SELECT %s, p, now() FROM unnest(%s::integer[]) AS p"
            " ON CONFLICT (team_id, player_id) DO UPDATE SET read_at = EXCLUDED.read_at",
            (team_id, ids))
    return len(ids)


@db_operation("ai.rosters_remember")
def _remember_op(team_id: int, player_ids: list[int], read_since: Optional[datetime] = None) -> int:
    return _remember(team_id, player_ids, read_since)


async def remember(team_id: int, player_ids: Iterable[int], read_since: Optional[datetime] = None) -> None:
    """Store the team's roster as just read (NBA ids). An empty read changes nothing. `read_since`, when
    the read began: a player stored after it (an add sent meanwhile) is kept though the read lacks him."""
    try:
        await _remember_op(team_id, list(player_ids), read_since)
    except Exception as exc:
        log.warning("ai_roster_remember_failed", team_id=team_id, error=f"{type(exc).__name__}: {exc}")


def _is_stored(team_id: int) -> bool:
    return bool(db.execute_sql(
        "SELECT EXISTS (SELECT 1 FROM usr.autopilot_rosters WHERE team_id = %s)", (team_id,)).fetchone()[0])


def having(player_ids: Iterable[int], team_ids: Iterable[int]) -> dict[int, set[int]]:
    """Which of these players each of these teams has, by its stored roster: {team: players}. Blocking DB."""
    out: dict[int, set[int]] = {}
    for team_id, player_id in db.execute_sql(
            "SELECT team_id, player_id FROM usr.autopilot_rosters WHERE team_id = ANY (%s) AND player_id = ANY (%s)",
            (sorted(team_ids), sorted(player_ids))).fetchall():
        out.setdefault(team_id, set()).add(player_id)
    return out


def _moved(team_id: int, added_espn: Optional[int], dropped_espn: Optional[int]) -> None:
    """An add or drop sent for the team (ESPN ids), on a team whose roster is stored here."""
    with db.atomic():
        # Read before the drop: a swap of the last stored player still stores the one added
        stored = _is_stored(team_id)
        if dropped_espn:
            db.execute_sql(
                "DELETE FROM usr.autopilot_rosters r USING nba.players p"
                " WHERE r.team_id = %s AND r.player_id = p.id AND p.espn_id = %s",
                (team_id, dropped_espn))
        if added_espn and stored:
            # A player already stored (a drop made on ESPN itself that no read has seen yet) takes the
            # add's time too, so a read that began before the add can't take him away
            db.execute_sql(
                "INSERT INTO usr.autopilot_rosters (team_id, player_id, read_at)"
                " SELECT %s, p.id, now() FROM nba.players p WHERE p.espn_id = %s"
                " ON CONFLICT (team_id, player_id) DO UPDATE SET read_at = EXCLUDED.read_at",
                (team_id, added_espn))


@db_operation("ai.rosters_moved")
def _moved_op(team_id: int, added_espn: Optional[int], dropped_espn: Optional[int]) -> None:
    _moved(team_id, added_espn, dropped_espn)


async def moved(team_id: int, added_espn: Optional[int], dropped_espn: Optional[int]) -> None:
    """Follow an add or drop ESPN took (ESPN ids). Only a team whose roster is stored (one Dime has
    read) is changed; the others wait for their first read."""
    if not added_espn and not dropped_espn:
        return
    try:
        await _moved_op(team_id, added_espn, dropped_espn)
    except Exception as exc:
        log.warning("ai_roster_move_failed", team_id=team_id, add=added_espn, drop=dropped_espn,
                    error=f"{type(exc).__name__}: {exc}")


@db_operation("ai.rosters_stored")
def _stored_op(team_id: int) -> bool:
    return _is_stored(team_id)


async def stored(team_id: int) -> bool:
    """Whether the team's roster is stored. True when the database can't say (a look then reads only
    as it would have)."""
    try:
        return await _stored_op(team_id)
    except Exception as exc:
        log.warning("ai_roster_stored_failed", team_id=team_id, error=f"{type(exc).__name__}: {exc}")
        return True


@db_operation("ai.rosters_last_read")
def _last_read_op(team_id: int) -> frozenset[int]:
    return frozenset(p for (p,) in db.execute_sql(
        "SELECT player_id FROM usr.autopilot_rosters WHERE team_id = %s", (team_id,)).fetchall())


async def last_read(team_id: int) -> Optional[frozenset[int]]:
    """The team's stored roster (NBA ids), for when ESPN can't be read. None when none is stored, or the
    database can't say."""
    try:
        return await _last_read_op(team_id) or None
    except Exception as exc:
        log.warning("ai_roster_last_read_failed", team_id=team_id, error=f"{type(exc).__name__}: {exc}")
        return None


@db_operation("ai.rosters_drop")
def _drop_op(team_ids: list[int]) -> int:
    if not team_ids:
        return 0
    return db.execute_sql("DELETE FROM usr.autopilot_rosters WHERE team_id = ANY (%s)", (team_ids,)).rowcount


async def drop(team_ids: Iterable[int]) -> None:
    """Forget the rosters of teams Dime does not run: their players start nothing."""
    ids = sorted({int(t) for t in team_ids})
    if not ids:
        return
    try:
        n = await _drop_op(ids)
        if n:
            log.info("ai_rosters_dropped", teams=ids, rows=n)
    except Exception as exc:
        log.warning("ai_roster_drop_failed", teams=ids, error=f"{type(exc).__name__}: {exc}")


@db_operation("ai.rosters_drop_all")
def _drop_all_op() -> int:
    return db.execute_sql("DELETE FROM usr.autopilot_rosters").rowcount


async def drop_all() -> None:
    """Forget every roster: the server's switches are off, so nothing Dime hears is answered. Each
    team's roster is read again at its first look once they are back on."""
    try:
        n = await _drop_all_op()
        if n:
            log.info("ai_rosters_dropped_all", rows=n)
    except Exception as exc:
        log.warning("ai_roster_drop_failed", teams="all", error=f"{type(exc).__name__}: {exc}")
