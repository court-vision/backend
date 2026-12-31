"""
services.measures.move_metrics: what a move sent to ESPN is recorded as, by itself and through both write chains.

What matters here is the line between a normal no, which must never alert, and a sign that ESPN no longer takes our
moves, which must.
"""

import asyncio

import pytest
from cv_core.errors import ProviderTimeout
from metrics_client import recording

from schemas.common import FantasyProvider
from services.moves import lineup_editor_service, roster_transaction_service
from services.clients.fantasy_writer_client import FantasyWriterAuthRejected, FantasyWriterRejected, FantasyWriterUnavailable
from services.measures.move_metrics import MOVE_SHOWN, MOVES, UNREAD, recorded
from services.leagues.providers.capabilities import ProviderCapabilityMissing
from tests.unit import test_lineup_editor_service as lineup
from tests.unit import test_roster_transaction_service as transaction

lineup_chain = lineup.harness
transaction_chain = transaction.harness


def of(points, metric):
    return [p for p in points if p["metric"] == metric.name]


def sent(error=None):
    """The one point of a move that ended this way."""
    with recording() as points:
        if error is None:
            with recorded(source="scheduled", team_id=21, kind="transaction"):
                pass
        else:
            with pytest.raises(type(error)) as raised, recorded(source="scheduled", team_id=21, kind="transaction"):
                raise error
            assert raised.value is error          # whatever it is, the write chain still gets it
    assert len(points) <= 1
    return points[0] if points else None


@pytest.mark.unit
def test_a_move_espn_took():
    point = sent()
    assert (point["metric"], point["outcome"], point["subject"]) == ("espn.move", "ok", "scheduled")
    assert point["labels"] == {"team": "21", "kind": "transaction"}
    assert point["value"] >= 0 and "why" not in point


@pytest.mark.unit
@pytest.mark.parametrize("error, why", [
    (FantasyWriterRejected("Roster is full.", espn_status=400, espn_error_code="TRAN_ROSTER_FULL"), "TRAN_ROSTER_FULL"),
    (FantasyWriterAuthRejected("nope", espn_status=401), "sign-in expired"),
])
def test_a_normal_no_is_refused(error, why):
    point = sent(error)
    assert (point["outcome"], point["why"]) == ("refused", why)


@pytest.mark.unit
@pytest.mark.parametrize("error, why", [
    (FantasyWriterRejected("ESPN rejected the change", espn_status=400), "ESPN answered 400 without a code"),
    (FantasyWriterRejected("Not Found", espn_status=404, espn_error_code="GENERAL_NOT_FOUND"), "ESPN answered 404 GENERAL_NOT_FOUND"),
    (FantasyWriterRejected("duplicate player"), "no answer from ESPN: our writer said no"),
    (FantasyWriterUnavailable("down", espn_status=503), "ESPN answered 503"),
    (FantasyWriterUnavailable("down"), "no usable answer"),
    (KeyError("x"), "KeyError"),
])
def test_anything_else_is_a_failure(error, why):
    point = sent(error)
    assert (point["outcome"], point["why"]) == ("failed", why)


@pytest.mark.unit
@pytest.mark.parametrize("status", [409, None])
def test_the_words_of_an_answer_are_not_recorded(status):
    """They can name a player or somebody's team. The moves table has them."""
    assert "Wembanyama" not in str(sent(FantasyWriterRejected("Victor Wembanyama is locked.", espn_status=status)))


@pytest.mark.unit
def test_a_move_that_was_never_sent_is_not_recorded():
    assert sent(ProviderCapabilityMissing(FantasyProvider.YAHOO, "roster_changes")) is None


@pytest.mark.unit
def test_one_that_was_called_off_is_no_failure():
    point = sent(asyncio.CancelledError())
    assert (point["outcome"], point["why"]) == ("refused", "called off")


@pytest.mark.unit
def test_only_three_teams_in_a_row_are_critical():
    in_a_row, often, slow = MOVES.said["rules"]
    assert (in_a_row["count"], in_a_row["across"], in_a_row["level"]) == (3, "team", "critical")
    assert (often["kind"], often["count"], often["of"], often["level"]) == ("often", 5, 20, "warning")
    assert (slow["kind"], slow["limit"], slow["count"], slow["of"], slow["level"]) == ("over", 2000, 5, 10, "warning")
    assert MOVE_SHOWN.said["rules"][0]["level"] == "warning"


@pytest.mark.unit
def test_an_add_and_drop_is_recorded_once_it_shows(transaction_chain):
    t = transaction
    transaction_chain.pool = {t.KAWHI: t.pool()}
    transaction_chain.reads = [t.state(t.board()), t.state([t.player(t.JOKIC, "Nikola Jokic"),
                                                            t.player(t.KAWHI, "Kawhi Leonard", t.BE, team="LAC")])]
    with recording() as points:
        t.apply(t.req(add=t.KAWHI, drop=t.EDWARDS))
    move, = of(points, MOVES)
    shown, = of(points, MOVE_SHOWN)
    assert (move["outcome"], move["subject"], move["labels"]) == ("ok", "manual", {"team": "21", "kind": "transaction"})
    assert (shown["outcome"], shown["labels"]) == ("ok", {"team": "21", "kind": "transaction"})


@pytest.mark.unit
def test_an_add_that_espn_refuses_is_recorded_and_never_checked_for(transaction_chain):
    t = transaction
    transaction_chain.pool = {t.KAWHI: t.pool()}
    transaction_chain.reads = [t.state(t.board())]
    transaction_chain.writer = [FantasyWriterRejected("Roster is full.", espn_status=400, espn_error_code="TRAN_ROSTER_FULL")]
    with recording() as points, pytest.raises(roster_transaction_service.RosterWriteRejected):
        t.apply(t.req(add=t.KAWHI))
    assert [(p["metric"], p["outcome"]) for p in points] == [("espn.move", "refused")]


@pytest.mark.unit
def test_a_lineup_that_never_shows_fails_the_check_and_not_the_move(lineup_chain, monkeypatch):
    lineup_chain.reads = [lineup.state(lineup.board()) for _ in range(6)]
    monkeypatch.setattr("services.leagues.write_readback.READBACK_DELAYS_S", (0, 0))
    with recording() as points:
        asyncio.run(lineup_editor_service.LineupEditorService.apply_manual(lineup.TEAM, lineup.LEAGUE, lineup.manual(lineup.SWAP)))
    move, = of(points, MOVES)
    shown, = of(points, MOVE_SHOWN)
    assert (move["outcome"], move["labels"]["kind"]) == ("ok", "lineup")
    assert (shown["outcome"], shown["why"]) == ("failed", "not after 3 reads")


def says_nothing_either_way(points, kind):
    move, = of(points, MOVES)
    shown, = of(points, MOVE_SHOWN)
    assert (move["outcome"], shown["outcome"], shown["why"], shown["labels"]["kind"]) == ("ok", "refused", UNREAD, kind)


@pytest.mark.unit
def test_a_lineup_whose_board_cannot_be_read(lineup_chain):
    lineup_chain.reads = [lineup.state(lineup.board()), ProviderTimeout("espn")]
    with recording() as points:
        asyncio.run(lineup_editor_service.LineupEditorService.apply_manual(lineup.TEAM, lineup.LEAGUE, lineup.manual(lineup.SWAP)))
    says_nothing_either_way(points, "lineup")


@pytest.mark.unit
def test_an_add_whose_board_cannot_be_read(transaction_chain):
    t = transaction
    transaction_chain.pool = {t.KAWHI: t.pool()}
    transaction_chain.reads = [t.state(t.board()), ProviderTimeout("espn")]
    with recording() as points:
        t.apply(t.req(add=t.KAWHI, drop=t.EDWARDS))
    says_nothing_either_way(points, "transaction")
