"""What we measure about the moves we send to ESPN, and when that is a problem.

Every lineup change, every add / drop and every waiver claim goes through one door (services/moves/move_door.py), which records here how it went.
`usr.roster_moves` stays the user's own record;
this is what tells James when moves stop working, and nothing in the app reads it back.

What counts as what:

- ESPN took it: ok. Its value is how long ESPN and the writer took.
- ESPN said no by one of its own rules for a move (roster full, player locked: a `TRAN_...` code), or the user's sign-in
  has expired: refused. A normal no, about one team, which no rule counts.
- Any other no from ESPN, one that our own writer wouldn't send, or nothing usable back: failed. Three of those in a row,
  each from another team with no success between, is an alert: one team can have a league with odd settings, three can't.
- Called off, by a caller who left: refused. It may have gone through or not.

Moves that fail now and then, and moves that ESPN takes slowly, are a warning in the morning's email.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator, Literal

from metrics_client import check, in_a_row, metric, often, over

from services.clients.fantasy_writer_client import FantasyWriterAuthRejected, FantasyWriterError, FantasyWriterRejected
from services.leagues.providers.capabilities import ProviderCapabilityMissing

Kind = Literal["lineup", "transaction", "claim", "claim_cancel"]
ESPN_RULE_CODE = "TRAN_"      # how the codes start that ESPN gives for a move its rules don't allow

MOVES = metric(
    "espn.move", "A lineup change, an add / drop or a waiver claim that we sent to ESPN", subject="source", unit="ms",
    alert=[
        in_a_row(3, across="team", level="critical", title="ESPN isn't taking our moves",
                 do="ESPN may have changed its write API. Check one move by hand."),
        often(5, of=20, level="warning", title="Moves often don't reach ESPN",
              do="The reasons are on the metric's page. One code again and again is a kind of move that ESPN no longer takes "
                 "the way we send it. No usable answer: the writer's log on Railway."),
        # A move takes 0.1 to 0.3 s
        over(2000, count=5, of=10, level="warning", title="Moves to ESPN are slow",
             do="Look whether ESPN's own app is slow too, and then at the writer's log on Railway. A slow move can miss the "
                "tip-off it was made for."),
    ])

MOVE_SHOWN = check(
    "espn.move_shown", "A move that ESPN took shows on the team's board", subject="source", level="warning",
    title="Moves that ESPN took don't show on the board", in_a_row_of=3,
    do="Compare one team's board on ESPN with ours: ESPN may be slow today, or may answer yes to moves it doesn't make.")
UNREAD = "the board couldn't be read"         # said with MOVE_SHOWN.refused: counted, and no sign either way


@contextmanager
def recorded(*, source: str, team_id: int, kind: Kind) -> Iterator[None]:
    """Around the call to the writer, and nothing else: records how the move went, and lets whatever is raised go on.
    Never the words of an answer, which can name a player or a team: `usr.roster_moves` has them."""
    with MOVES.timed(source=source, team=team_id, kind=kind) as move:
        try:
            yield
        except ProviderCapabilityMissing:
            move.leave_out()                        # nothing was sent, and nothing is wrong
            raise
        except FantasyWriterRejected as exc:
            code = exc.espn_error_code or ""
            if code.startswith(ESPN_RULE_CODE):
                move.refused(code)
            elif exc.espn_status is None:
                move.failed("no answer from ESPN: our writer said no")
            else:
                move.failed(f"ESPN answered {exc.espn_status} {code or 'without a code'}")
            raise
        except FantasyWriterAuthRejected:
            move.refused("sign-in expired")
            raise
        except FantasyWriterError as exc:
            move.failed("no usable answer" if exc.espn_status is None else f"ESPN answered {exc.espn_status}")
            raise
