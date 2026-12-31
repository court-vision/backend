"""
services.leagues.write_readback: a write chain reads the board again, a little later each
time, while ESPN's read still shows the board from before the write.
"""

import asyncio

import httpx
import pytest

from cv_core.errors import ProviderTimeout
from services.leagues import write_readback
from services.clients.fantasy_writer_client import FantasyWriterUnavailable


def board(version):
    """`read_until_shown` hands boards through untouched; a stand-in names which read it was."""
    return {"version": version}


def reader(*answers):
    seen = []
    queue = list(answers)

    async def read():
        seen.append(len(seen) + 1)
        nxt = queue.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    return read, seen


@pytest.fixture
def slept(monkeypatch):
    naps = []

    async def nap(seconds):
        naps.append(seconds)

    monkeypatch.setattr(write_readback.asyncio, "sleep", nap)
    return naps


def run(read, shows, **kw):
    return asyncio.run(write_readback.read_until_shown(read, shows, **kw))


@pytest.mark.unit
def test_a_write_that_shows_at_once_is_read_once(slept):
    read, seen = reader(board("v2"))
    assert run(read, lambda b: b["version"] == "v2", delays=(0.5, 1.0)) == (board("v2"), True, 1)
    assert seen == [1] and slept == []


@pytest.mark.unit
def test_a_trailing_read_is_asked_again_until_it_shows(slept):
    read, seen = reader(board("v1"), board("v1"), board("v2"))
    assert run(read, lambda b: b["version"] == "v2", delays=(0.5, 1.0, 1.5)) == (board("v2"), True, 3)
    assert slept == [0.5, 1.0]   # the third delay is never slept


@pytest.mark.unit
def test_a_write_that_never_shows_comes_back_unconfirmed_with_the_last_read(slept):
    read, seen = reader(board("v1"), board("v1b"), board("v1c"))
    assert run(read, lambda b: False, delays=(0.5, 1.0)) == (board("v1c"), False, 3)
    assert slept == [0.5, 1.0]


@pytest.mark.unit
def test_a_failed_reread_ends_the_wait_with_the_board_in_hand(slept):
    read, seen = reader(board("v1"), ProviderTimeout("espn"), board("v2"))
    assert run(read, lambda b: b["version"] == "v2", delays=(0.5, 1.0)) == (board("v1"), False, 1)
    assert seen == [1, 2]


@pytest.mark.unit
def test_the_first_reads_failure_is_the_callers(slept):
    read, _ = reader(ProviderTimeout("espn"))
    with pytest.raises(ProviderTimeout):
        run(read, lambda b: True, delays=(0.5,))


@pytest.mark.unit
def test_the_default_wait_is_five_seconds_at_most(slept, monkeypatch):
    monkeypatch.setattr(write_readback, "READBACK_DELAYS_S", (0.5, 1.0, 1.5, 2.0))
    read, seen = reader(*[board("v1")] * 5)
    assert run(read, lambda b: False)[1:] == (False, 5)
    assert sum(slept) == 5.0


def no_answer(cause=None):
    exc = FantasyWriterUnavailable("The roster writer is down", espn_status=502)
    exc.__cause__ = cause
    return exc


def after(exc, read):
    return asyncio.run(write_readback.after_no_answer(exc, read, lambda b: b["version"] == "v2"))


@pytest.mark.unit
def test_a_write_that_never_left_is_not_looked_for(slept):
    read, seen = reader()
    found = after(no_answer(httpx.ConnectError("refused")), read)
    assert (found.board, found.known, found.says) == (None, True, "The roster writer is down")
    assert seen == [] and slept == []


@pytest.mark.unit
@pytest.mark.parametrize("cause", [None, httpx.ReadTimeout("no answer")])
def test_a_write_with_no_answer_is_looked_for_on_the_board(slept, monkeypatch, cause):
    monkeypatch.setattr(write_readback, "READBACK_DELAYS_S", (0.5,))
    read, seen = reader(board("v1"), board("v2"))
    found = after(no_answer(cause), read)
    assert (found.board, found.known) == (board("v2"), True)
    assert seen == [1, 2]


@pytest.mark.unit
def test_a_write_the_board_never_shows_was_not_made(slept, monkeypatch):
    monkeypatch.setattr(write_readback, "READBACK_DELAYS_S", (0.5,))
    read, seen = reader(board("v1"), board("v1"))
    found = after(no_answer(), read)
    assert (found.board, found.known) == (None, True)
    assert seen == [1, 2]


@pytest.mark.unit
@pytest.mark.parametrize("answers", [
    [ProviderTimeout("espn")],
    [board("v1"), ProviderTimeout("espn")],     # the first read may have been too early to show it
])
def test_when_the_board_cant_be_read_nobody_knows(slept, monkeypatch, answers):
    monkeypatch.setattr(write_readback, "READBACK_DELAYS_S", (0.5, 1.0))
    read, _ = reader(*answers)
    found = after(no_answer(), read)
    assert (found.board, found.known) == (None, False)


@pytest.mark.unit
@pytest.mark.parametrize("first", [[], [board("v1")]])
def test_a_look_that_takes_too_long_is_ended_and_nobody_knows(monkeypatch, first):
    """The website stops waiting 45 s after the press, and the write itself may have taken 30 of them."""
    monkeypatch.setattr(write_readback, "READBACK_DELAYS_S", (0,) * 4)
    monkeypatch.setattr(write_readback, "LOOK_S", 0.05)
    answers = list(first)

    async def read():
        return answers.pop(0) if answers else await asyncio.Event().wait()     # ESPN takes the call and says nothing

    found = after(no_answer(), read)
    assert (found.board, found.known, found.says) == (None, False, write_readback.MAY_BE_MADE)


@pytest.mark.unit
def test_an_unanswered_write_and_the_look_for_it_end_before_the_website_stops_waiting():
    from core.settings import Settings
    assert Settings.model_fields["fantasy_writer_timeout_seconds"].default + write_readback.LOOK_S <= 40
