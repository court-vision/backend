"""
Locks in Postgres that a piece of work holds for as long as it runs.

A lock belongs to a database session of its own. So every worker and every container sees it, and Postgres
lets go of it when the process that held it dies, however it died. Whoever asks for one that is held waits
for it, and then finds what the other did.

Keys are (namespace, id) in Postgres's two-int space. The data platform's pipelines hold theirs in the same
database, under a namespace of their own (its core/locks.py).
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import psycopg2
from psycopg2.errors import LockNotAvailable

from core.settings import settings

CHECKIN = 0x43564349        # "CVCI": one of Dime's check-ins (usr.ai_checkins.id)
PRE_GAME = 0x43565047       # "CVPG": what is done on a team before a first tip (usr.teams.team_id)


class StillHeld(Exception):
    """The lock was held for as long as the caller would wait."""


def _take(namespace: int, key: int, wait_seconds: float) -> Any:
    """A session that holds the lock. Blocks while another one does."""
    session = psycopg2.connect(settings.database_url, connect_timeout=10, keepalives=1, keepalives_idle=30,
                               keepalives_interval=10, keepalives_count=3)
    try:
        session.autocommit = True       # no transaction stays open while the work runs
        with session.cursor() as cursor:
            cursor.execute("SELECT set_config('lock_timeout', %s, false)", (f"{round(wait_seconds * 1000)}ms",))
            cursor.execute("SELECT pg_advisory_lock(%s, %s)", (namespace, key))
    except LockNotAvailable as exc:
        session.close()
        raise StillHeld(f"lock {namespace:x}/{key} was held for {wait_seconds:.0f} s") from exc
    except BaseException:
        session.close()
        raise
    return session


@asynccontextmanager
async def held(namespace: int, key: int, *, wait_seconds: float) -> AsyncIterator[None]:
    """Hold the lock for the body, waiting up to `wait_seconds` for it (StillHeld past them)."""
    session = await asyncio.to_thread(_take, namespace, key, wait_seconds)
    try:
        yield
    finally:
        await asyncio.to_thread(session.close)      # the session's end is what lets go
