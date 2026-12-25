"""What we measure about the moves we send to ESPN, and when that is a problem.

Every lineup change and every add / drop goes through one of two write chains (`LineupEditorService._write`,
`RosterTransactionService._write`), and both record here how it went. `usr.roster_moves` stays the user's own record;
this is what tells James when moves stop working, and nothing in the app reads it back.

What counts as what:

- ESPN took it: ok. Its value is how long ESPN and the writer took.
- ESPN said no by one of its own rules for a move (roster full, player locked: a `TRAN_...` code), or the user's sign-in
  has expired: refused. A normal no, about one team, which no rule counts.
- Any other no from ESPN, one that our own writer wouldn't send, or nothing usable back: failed. Three of those in a row,
  each from another team with no success between, is an alert: one team can have a league with odd settings, three can't.
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from typing import Iterator, Literal

from metrics_client import check, in_a_row, metric

from services.fantasy_writer_client import FantasyWriterAuthRejected, FantasyWriterError, FantasyWriterRejected
from services.providers.capabilities import ProviderCapabilityMissing

Kind = Literal["lineup", "transaction"]
ESPN_RULE_CODE = "TRAN_"      # how the codes start that ESPN gives for a move its rules don't allow

MOVES = metric(
    "espn.move", "A lineup change or an add / drop that we sent to ESPN", subject="source", unit="ms",
    alert=in_a_row(3, across="team", level="critical", title="ESPN isn't taking our moves",
                   do="ESPN may have changed its write API. Check one move by hand."))

MOVE_SHOWN = check(
    "espn.move_shown", "A move that ESPN took shows on the team's board", subject="source", level="warning",
    title="Moves that ESPN took don't show on the board", in_a_row_of=3,
    do="Compare one team's board on ESPN with ours: ESPN may be slow today, or may answer yes to moves it doesn't make.")
UNREAD = "the board couldn't be read"         # said with MOVE_SHOWN.refused: counted, and no sign either way


@contextmanager
def recorded(*, source: str, team_id: int, kind: Kind) -> Iterator[None]:
    """Around the call to the writer, and nothing else: records how the move went, and lets whatever is raised go on.
    Never the words of an answer, which can name a player or a team: `usr.roster_moves` has them."""
    started = time.perf_counter()

    def labels() -> dict:
        return {"value": round((time.perf_counter() - started) * 1000), "source": source, "team": team_id, "kind": kind}

    try:
        yield
    except ProviderCapabilityMissing:
        raise                                   # nothing was sent, and nothing is wrong
    except FantasyWriterRejected as exc:
        code = exc.espn_error_code or ""
        if code.startswith(ESPN_RULE_CODE):
            MOVES.refused(code, **labels())
        elif exc.espn_status is None:
            MOVES.failed("no answer from ESPN: our writer said no", **labels())
        else:
            MOVES.failed(f"ESPN answered {exc.espn_status} {code or 'without a code'}", **labels())
        raise
    except FantasyWriterAuthRejected:
        MOVES.refused("sign-in expired", **labels())
        raise
    except FantasyWriterError as exc:
        MOVES.failed("no usable answer" if exc.espn_status is None else f"ESPN answered {exc.espn_status}", **labels())
        raise
    except Exception as exc:                    # not a cancellation, which says nothing about the move
        MOVES.failed(type(exc).__name__, **labels())
        raise
    MOVES.ok(**labels())
