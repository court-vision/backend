"""
Reading a write back from ESPN until the board shows it.

ESPN answers reads from a copy that can trail its writes: a lineup read made
right after a write may still show the board from before it. From 2026-11-06 to
11-12 in production, 8 of 38 lineup writes and 1 of 5 add / drops read back
that way (`verified=false` in `lineup_write_applied` /
`roster_transaction_applied`). Twice James reloaded the Week desk about 7 s
after one and the move was there: the response had carried the pre-write board,
so the desk showed the old lineup until a reload or its next poll.

So the write chain (`LineupEditorService._write`, `RosterTransactionService._write`)
reads again, a little later each time, while the board doesn't show the write
yet, and only then calls it unconfirmed. A write that shows on the first read
costs nothing extra; the wait is spent only while ESPN is behind.

The board is also what says whether a write that got no answer was made after
all (`after_no_answer`).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional, Sequence

from cv_core.logging import get_logger
from schemas.lineup_editor import LineupState
from services.clients.fantasy_writer_client import FantasyWriterUnavailable, never_sent

log = get_logger("write_readback")

# Seconds slept before each read after the first: 5 s at most in all. Each read is
# ~0.2-0.5 s, so a write ESPN never shows answers ~6-7 s after it went out.
READBACK_DELAYS_S: tuple[float, ...] = (0.5, 1.0, 1.5, 2.0)

# The most that a look for an unanswered write may take in all. The write has waited up to 30 s by then
# (`fantasy_writer_timeout_seconds`), and the website and auto-lineup stop waiting for us after 45.
LOOK_S = 10.0

# What the move log says of a write that nobody saw made or not made
MAY_BE_MADE = "No answer from ESPN, and the roster couldn't be read: it may have gone through"


async def read_until_shown(
    read: Callable[[], Awaitable[LineupState]],
    shows: Callable[[LineupState], bool],
    *,
    delays: Optional[Sequence[float]] = None,
) -> tuple[LineupState, bool, int]:
    """Read the board, and read it again after each of `delays` (default
    `READBACK_DELAYS_S`) while `shows(board)` is false.

    Returns the last board read, whether it shows the write, and how many reads
    that took. The first read's failure is the caller's to handle (the write
    chain settles its audit row as applied but unverified); a later read that
    fails ends the wait with the board already in hand.
    """
    board = await read()
    reads = 1
    if shows(board):
        return board, True, reads
    for delay in READBACK_DELAYS_S if delays is None else delays:
        await asyncio.sleep(delay)  # noqa: TID251 ESPN's board takes a moment to show a move
        try:
            board = await read()
        except Exception as exc:  # the write went out; one failed re-read is no reason to fail it
            log.warning("write_readback_reread_failed", reads=reads, error=str(exc))
            break
        reads += 1
        if shows(board):
            return board, True, reads
    return board, False, reads


@dataclass(frozen=True)
class NoAnswer:
    """What came of a write that got no usable answer: made, not made, or not known."""

    board: Optional[LineupState]    # the board that shows the write: it was made
    known: bool                     # False: it may have been made, and ESPN couldn't be read to see
    says: str                       # for the audit row


async def after_no_answer(
    exc: FantasyWriterUnavailable, read: Callable[[], Awaitable[LineupState]], shows: Callable[[LineupState], bool],
) -> NoAnswer:
    """Ask the board, unless the write never left. ESPN can take longer than we wait for it and make the write all the
    same: called a failure, the move log would be wrong and the user would send a move that is there already.

    A look that isn't over in `LOOK_S` couldn't tell. A caller cancelled during it settles its row as `MAY_BE_MADE`."""
    if never_sent(exc):
        return NoAnswer(None, True, exc.message)
    unread: list[Exception] = []

    async def reading() -> LineupState:
        try:
            return await read()
        except Exception as error:
            unread.append(error)
            raise

    try:
        async with asyncio.timeout(LOOK_S):
            board, shown, _ = await read_until_shown(reading, shows)
    except Exception as error:      # the first read failed, or the time is up
        board, shown = None, False
        unread.append(error)
    log.warning("write_unanswered", made=shown or (None if unread else False), espn_status=exc.espn_status,
                error=repr(unread[0]) if unread else None)
    if shown:
        return NoAnswer(board, True, "No answer from ESPN, but the roster shows it")
    if unread:  # an old board read before that proves nothing: ESPN's reads can trail a write
        return NoAnswer(None, False, MAY_BE_MADE)
    return NoAnswer(None, True, "No answer from ESPN, and the roster doesn't show it")
