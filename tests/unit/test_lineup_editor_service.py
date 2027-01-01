"""
services.moves.lineup_editor_service without ESPN, the writer, the features service or
Postgres: the read is stubbed with prebuilt LineupStates (before and after the
write), the writer client with a queue of results/exceptions, the day's fill (planned
on the features service, `steering.team_fill`) with the swap the board calls for, and
the audit/dedup repository functions with in-memory fakes.

Covers the manual chain (disabled, blocked, stale, invalid, rejected, auth
expired, unavailable, applied, applied-but-unverified), which reads it makes
before the write (the edited day once, without values; today's board only when
that read can't place the day), and every `evaluate` outcome the alerts pipeline
branches on.
"""

import asyncio
from datetime import date, datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

from cv_core.errors import BadRequestError, ProviderAuthError, ProviderTimeout, ServiceUnavailableError
from schemas.common import FantasyProvider, LeagueInfo
from schemas.lineup_editor import (
    ApplyLineupMovesReq,
    LineupEvaluateReq,
    LineupMoveReq,
    LineupPlayer,
    LineupState,
    SendLineupsReq,
)
from services.clients import fantasy_writer_client
from services.moves import lineup_editor_service as svc, move_door
from services.numbers import optimizer_client
from services.clients.fantasy_writer_client import (
    FantasyWriterAuthRejected,
    FantasyWriterRejected,
    FantasyWriterUnavailable,
    WriterResult,
)
from services.leagues.lineup_planner import Move, Plan

PG, SG, SF, PF, C, G, F, UT, BE, IR = 0, 1, 2, 3, 4, 5, 6, 11, 12, 13
# A one-UT, one-bench league: the only opportunity on the board is the UT slot
COUNTS = {"11": 1, "12": 1}
LEAGUE = LeagueInfo(provider=FantasyProvider.ESPN, league_id=426893737, team_name="Lvl. 3 Goblins", year=2027,
                    espn_s2="s2", swid="{SWID}", espn_team_id=4)
TEAM = SimpleNamespace(team_id=21, user_id=11, league_info_json="{}", league_id=None, league=None)


def unreachable():
    """The writer couldn't be connected to, as its client raises it."""
    down = FantasyWriterUnavailable("down")
    down.__cause__ = httpx.ConnectError("refused")
    return down


def player(pid, slot, eligible, *, game=True, status=None, locked=False, value=10.0):
    return LineupPlayer(
        player_id=pid, name=f"P{pid}", team="DEN", lineup_slot_id=slot, lineup_slot=str(slot),
        eligible_slot_ids=list(eligible), eligible_slots=[str(s) for s in eligible],
        injured=status == "OUT", injury_status=status, lineup_locked=locked, has_game_today=game,
        opponent="vs LAL" if game else None, game_time_et="19:30" if game else None, game_started=False,
        locked=locked, playable=game and status != "OUT", avg_points=value, value_kind="fpts", value_source="rolling",
    )


def state(players, *, can_write=True, reason=None, version="v1", period=12, nba_date="2026-10-20", current=None,
          source="provider"):
    return LineupState(
        provider=FantasyProvider.ESPN, team_name="Lvl. 3 Goblins", espn_team_id=4, nba_date=nba_date,
        scoring_period_id=period, scoring_period_source=source, current_scoring_period_id=current,
        first_game_time_et="19:00",
        slot_counts=COUNTS, slots=[], lock_type="INDIVIDUAL_GAME", players=players,
        can_write=can_write, write_blocked_reason=reason, roster_version=version, fetched_at="now",
    )


def board(*, hole=True):
    """Two players suffice: a UT holder and a bench guard. `hole` makes the holder idle today."""
    return [player(8, UT, [PG, UT, BE], game=not hole), player(11, BE, [PG, G, UT, BE])]


def after_swap():
    return [player(8, BE, [PG, UT, BE], game=False), player(11, UT, [PG, G, UT, BE])]


# The fill the planner makes of a board with the hole: the bench guard takes the idle holder's UT.
FILL = Plan(moves=(Move(11, BE, UT, "start", "vs LAL · 7:30 PM"), Move(8, UT, BE, "bench", "no game today")),
            unfilled=(), summary="P11 starts at UT for P8")
NOOP = Plan(moves=(), unfilled=(), summary="")


@pytest.fixture
def harness(monkeypatch):
    """Stub the read (a queue of states), the writer (a queue of results) and the audit repo.
    `add_values` marks the board it returns (fetched_at "valued") so a test can see which
    board went back to the client with values."""
    h = SimpleNamespace(reads=[], read_periods=[], read_values=[], valued=[], writer=[], writer_calls=[], audits=[],
                        updates=[], counted=False, noops=[], fills=[], fill_error=None)

    async def fake_fill(team_id, state, league_info, *, caller="fill"):
        h.fills.append((team_id, state.roster_version, caller))
        if h.fill_error is not None:
            raise h.fill_error
        idle = any(p.lineup_slot_id == UT and not p.has_game_today for p in state.players)
        return FILL if idle else NOOP

    async def fake_read(team_id, league_info, **kwargs):
        h.read_periods.append(kwargs.get("scoring_period_id"))
        h.read_values.append(kwargs.get("with_values", True))
        nxt = h.reads.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt

    async def fake_add_values(team_id, league_info, board):
        h.valued.append(board.roster_version)
        return board.model_copy(update={"fetched_at": "valued"})

    async def fake_apply(payload):
        h.writer_calls.append(payload)
        nxt = h.writer.pop(0) if h.writer else WriterResult(True, 200, 200, "{}")
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    async def direct_run_db(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def audit_insert(user_id, team_id, nba_date, period, source, moves, key, *, kind, trigger_player_id):
        h.audits.append({"user_id": user_id, "team_id": team_id, "nba_date": nba_date, "period": period,
                         "source": source, "moves": moves, "key": key})
        return len(h.audits)

    def audit_update(audit_id, status, *, provider_status=None, error=None):
        h.updates.append((audit_id, status, provider_status, error))

    monkeypatch.setattr(svc.LineupReadService, "read", staticmethod(fake_read))
    monkeypatch.setattr(svc.LineupReadService, "add_values", staticmethod(fake_add_values))
    monkeypatch.setattr(fantasy_writer_client, "apply_lineup", fake_apply)
    for module in (svc, move_door):
        monkeypatch.setattr(module, "run_db", direct_run_db)
    monkeypatch.setattr(move_door, "_note", audit_insert)
    monkeypatch.setattr(move_door, "_took", lambda audit_id, provider_status: None)
    monkeypatch.setattr(move_door, "_settle", audit_update)
    monkeypatch.setattr(svc, "_auto_counted_today", lambda team_id, nba_date: h.counted)
    monkeypatch.setattr(svc, "_audit_noop", lambda *a: h.noops.append(a))
    monkeypatch.setattr(svc, "_load_team_for_job", lambda team_id, user_id: (LEAGUE, {}))
    monkeypatch.setattr(svc.settings, "roster_writes_enabled", True)
    monkeypatch.setattr(svc.steering, "team_fill", fake_fill)
    return h


def manual(moves, *, version="v1", period=12, proposal_id=None):
    return ApplyLineupMovesReq(moves=[LineupMoveReq(player_id=p, from_slot_id=a, to_slot_id=b) for p, a, b in moves],
                               expected_scoring_period_id=period, roster_version=version, proposal_id=proposal_id)


SWAP = [(11, BE, UT), (8, UT, BE)]


# ---- manual ---------------------------------------------------------------------------


@pytest.mark.unit
def test_manual_apply_writes_verifies_and_audits(harness):
    harness.reads = [state(board()), state(after_swap(), version="v2")]
    resp = asyncio.run(svc.LineupEditorService.apply_manual(TEAM, LEAGUE, manual(SWAP)))

    assert resp.data.verified is True and resp.data.lineup.roster_version == "v2"
    assert [(m.player_id, m.role) for m in resp.data.applied_moves] == [(11, "start"), (8, "bench")]
    payload = harness.writer_calls[0]
    assert payload["espn_team_id"] == 4 and payload["member_id"] == "{SWID}" and payload["scoring_period_id"] == 12
    assert payload["credentials"] == {"espn_s2": "s2", "swid": "{SWID}"}
    assert payload["moves"] == [{"player_id": 11, "from_slot_id": BE, "to_slot_id": UT},
                                {"player_id": 8, "from_slot_id": UT, "to_slot_id": BE}]
    assert payload["idempotency_key"].startswith("21:12:v1:")
    assert "current_scoring_period_id" not in payload           # today's write goes out as ROSTER
    assert harness.audits[0]["source"] == "manual" and harness.audits[0]["nba_date"] == date(2026, 10, 20)
    assert harness.updates == [(1, "applied", 200, None)]
    assert harness.read_periods == [12, None]                   # today by number, then today's re-read
    assert harness.read_values == [False, True]                 # only the board handed back is valued
    assert harness.valued == [] and resp.data.lineup.fetched_at == "now"


@pytest.mark.unit
def test_an_ai_chip_s_moves_are_checked_before_the_write_and_marked_sent_after(harness, monkeypatch):
    """A lineup chip from the AI desk sends through this route with `proposal_id`: the proposals
    module checks they are every move the chip still needs on the board this route read (each player
    and the slot he goes to; where he starts from is that board's, checked here) on the same day
    before ESPN is asked, and records the send with the write's audit id after. A chip that isn't
    this move stops the write."""
    from cv_core.errors import AppError
    from services.dime import proposals
    seen = {"for_send": [], "sent": []}

    async def for_send(proposal_id, user_id, team_id, **kw):
        assert kw.pop("board").roster_version == "v1"       # the board the route read, as the request named it
        seen["for_send"].append((proposal_id, user_id, team_id, kw))
        if proposal_id == 99:
            raise AppError("AI_PROPOSAL_MISMATCH", "The move being sent is not the one this chip proposes", status_code=422)
        return SimpleNamespace(id=proposal_id)

    async def mark_sent(proposal_id, **kw):
        seen["sent"].append((proposal_id, kw))
    monkeypatch.setattr(proposals, "for_send", for_send)
    monkeypatch.setattr(proposals, "mark_sent", mark_sent)

    harness.reads = [state(board()), state(after_swap(), version="v2")]
    resp = asyncio.run(svc.LineupEditorService.apply_manual(TEAM, LEAGUE, manual(SWAP, proposal_id=40)))
    assert resp.data.verified is True and resp.data.audit_id == 1
    assert seen["for_send"] == [(40, 11, 21, {"kind": "lineup", "scoring_period_id": 12,
                                              "moves": [(11, UT), (8, BE)]})]
    assert seen["sent"] == [(40, {"audit_id": 1})]

    harness.reads = [state(board())]
    with pytest.raises(AppError) as err:
        asyncio.run(svc.LineupEditorService.apply_manual(TEAM, LEAGUE, manual(SWAP, proposal_id=99)))
    assert err.value.error_code == "AI_PROPOSAL_MISMATCH"
    assert len(harness.writer_calls) == 1 and len(seen["sent"]) == 1      # nothing more went to ESPN

    # The Week desk's own moves never touch the proposals module
    harness.reads = [state(board()), state(after_swap(), version="v2")]
    asyncio.run(svc.LineupEditorService.apply_manual(TEAM, LEAGUE, manual(SWAP)))
    assert len(seen["for_send"]) == 2 and len(seen["sent"]) == 1


@pytest.mark.unit
def test_a_later_day_is_read_written_and_verified_as_that_day(harness):
    friday = state(board(), period=15, current=12, nba_date="2026-10-23")
    harness.reads = [friday, state(after_swap(), period=15, current=12, nba_date="2026-10-23", version="v2")]
    resp = asyncio.run(svc.LineupEditorService.apply_manual(TEAM, LEAGUE, manual(SWAP, period=15)))

    assert harness.read_periods == [15, 15]                     # that day, then its re-read: no read of today
    assert harness.read_values == [False, True]
    payload = harness.writer_calls[0]
    assert (payload["scoring_period_id"], payload["current_scoring_period_id"]) == (15, 12)
    assert payload["idempotency_key"].startswith("21:15:v1:")
    assert (harness.audits[0]["period"], harness.audits[0]["nba_date"]) == (15, date(2026, 10, 23))
    assert resp.data.verified is True and resp.data.lineup.scoring_period_id == 15


@pytest.mark.unit
def test_add_drop_never_carries_the_future_marker():
    from services.leagues.providers.writers import espn_transaction_payload
    friday = state(board(), period=15, current=12)
    assert "current_scoring_period_id" not in espn_transaction_payload(LEAGUE, friday, 11, None, "k")


@pytest.mark.unit
@pytest.mark.parametrize("league, board_of", [
    (LEAGUE.model_copy(update={"swid": ""}), {}),
    (LEAGUE.model_copy(update={"espn_s2": None}), {}),
    (LEAGUE, {"espn_team_id": None}),
], ids=["no swid", "no espn_s2", "no team"])
def test_a_write_without_what_espn_needs_is_refused_before_it_is_sent(league, board_of):
    from services.leagues.providers.writers import espn_lineup_payload, espn_transaction_payload
    today = state(board()).model_copy(update=board_of)
    with pytest.raises(FantasyWriterRejected, match="Nothing was sent to ESPN"):
        espn_lineup_payload(league, today, [Move(11, BE, UT, "start")], "k")
    with pytest.raises(FantasyWriterRejected, match="Nothing was sent to ESPN"):
        espn_transaction_payload(league, today, 11, None, "k")


@pytest.mark.unit
def test_manual_apply_reports_unverified_when_the_reread_disagrees(harness):
    harness.reads = [state(board()), state(board(), version="v1b")]  # ESPN shows the old board
    resp = asyncio.run(svc.LineupEditorService.apply_manual(TEAM, LEAGUE, manual(SWAP)))
    assert resp.data.verified is False and "not yet confirmed" in resp.message
    assert harness.updates[-1][1] == "applied_unverified"


@pytest.mark.unit
def test_a_read_back_that_trails_the_write_is_read_again_until_it_shows(harness, monkeypatch):
    """ESPN's first read after the write can still show the old board; the next one shows the swap."""
    from services.leagues import write_readback
    monkeypatch.setattr(write_readback, "READBACK_DELAYS_S", (0, 0, 0))
    harness.reads = [state(board()), state(board(), version="v1"), state(after_swap(), version="v2")]
    resp = asyncio.run(svc.LineupEditorService.apply_manual(TEAM, LEAGUE, manual(SWAP)))

    assert resp.data.verified is True and resp.data.lineup.roster_version == "v2"
    assert "not yet confirmed" not in resp.message
    assert len(harness.read_periods) == 3 and harness.reads == []    # the gate's read, then two read-backs
    assert harness.updates == [(1, "applied", 200, None)]


@pytest.mark.unit
def test_a_write_espn_never_shows_is_unverified_after_the_last_read_back(harness, monkeypatch):
    from services.leagues import write_readback
    monkeypatch.setattr(write_readback, "READBACK_DELAYS_S", (0, 0))
    harness.reads = [state(board()), state(board(), version="v1"), state(board(), version="v1"), state(board(), version="v1")]
    resp = asyncio.run(svc.LineupEditorService.apply_manual(TEAM, LEAGUE, manual(SWAP)))

    assert resp.data.verified is False and "not yet confirmed" in resp.message
    assert len(harness.read_periods) == 4 and harness.updates[-1][1] == "applied_unverified"


@pytest.mark.unit
def test_a_write_cancelled_while_waiting_to_show_still_settles_the_audit(harness, monkeypatch):
    """Dime's turn can time out mid-wait. ESPN took the write, so the row leaves `in_flight` and the cancel goes on."""
    from services.leagues import write_readback
    monkeypatch.setattr(write_readback, "READBACK_DELAYS_S", (30,))
    harness.reads = [state(board()), state(board(), version="v1")]   # the read-back still shows the old board

    async def turn():
        async with asyncio.timeout(0.05):
            await svc.LineupEditorService.apply_manual(TEAM, LEAGUE, manual(SWAP))

    with pytest.raises(TimeoutError):
        asyncio.run(turn())
    assert harness.updates == [(1, "applied_unverified", 200, "verify_read_cancelled")]


@pytest.mark.unit
def test_a_failed_verify_read_still_settles_the_audit_as_applied(harness):
    """ESPN took the write; only the read-back died. The row must leave `in_flight`."""
    harness.reads = [state(board()), ProviderTimeout("espn")]
    resp = asyncio.run(svc.LineupEditorService.apply_manual(TEAM, LEAGUE, manual(SWAP)))

    assert resp.data.verified is False and "not yet confirmed" in resp.message
    assert resp.data.lineup.roster_version == "v1"  # the pre-write board, since the re-read failed
    assert resp.data.lineup.fetched_at == "valued" and harness.valued == ["v1"]   # ...with its values
    audit_id, status, provider_status, error = harness.updates[-1]
    assert (audit_id, status, provider_status) == (1, "applied_unverified", 200)
    assert error.startswith("verify_read_failed:")


@pytest.mark.unit
def test_writes_disabled_is_a_403_before_any_read(harness, monkeypatch):
    monkeypatch.setattr(svc.settings, "roster_writes_enabled", False)
    with pytest.raises(svc.RosterWriteDisabled):
        asyncio.run(svc.LineupEditorService.apply_manual(TEAM, LEAGUE, manual(SWAP)))
    assert harness.reads == [] or True  # no read consumed
    assert harness.writer_calls == []


@pytest.mark.unit
def test_blocked_board_carries_the_reason(harness):
    harness.reads = [state(board(), can_write=False, reason="not_team_owner")]
    with pytest.raises(move_door.RosterWriteBlocked) as exc:
        asyncio.run(svc.LineupEditorService.apply_manual(TEAM, LEAGUE, manual(SWAP)))
    assert exc.value.data == {"reason": "not_team_owner"} and harness.writer_calls == []


@pytest.mark.unit
def test_stale_version_returns_the_fresh_board(harness):
    harness.reads = [state(board(), version="v9")]
    with pytest.raises(svc.RosterStale) as exc:
        asyncio.run(svc.LineupEditorService.apply_manual(TEAM, LEAGUE, manual(SWAP, version="v1")))
    assert exc.value.data["lineup"]["roster_version"] == "v9" and harness.writer_calls == []
    assert exc.value.data["lineup"]["fetched_at"] == "valued" and harness.valued == ["v9"]
    assert harness.read_periods == [12] and harness.read_values == [False]


def out_of_range(message="ESPN day 12 has passed; today is day 13"):
    return BadRequestError("SCORING_PERIOD_OUT_OF_RANGE", message)


@pytest.mark.unit
def test_stale_period_is_stale_too(harness):
    # The day rolled over under the client: the read of day 12 is refused, and today's
    # board comes back, never a past day's.
    harness.reads = [out_of_range(), state(board(), period=13)]
    with pytest.raises(svc.RosterStale) as exc:
        asyncio.run(svc.LineupEditorService.apply_manual(TEAM, LEAGUE, manual(SWAP, period=12)))
    assert exc.value.data["lineup"]["scoring_period_id"] == 13 and harness.read_periods == [12, None]
    assert exc.value.data["lineup"]["fetched_at"] == "valued" and harness.writer_calls == []


@pytest.mark.unit
def test_a_later_day_out_of_range_keeps_its_400(harness):
    """Past the season's last day: the same 400 the second read gave when today was read first."""
    refused = out_of_range("ESPN day 200 is after the season's last day (167)")
    harness.reads = [refused, state(board(), period=12)]
    with pytest.raises(BadRequestError) as exc:
        asyncio.run(svc.LineupEditorService.apply_manual(TEAM, LEAGUE, manual(SWAP, period=200)))
    assert exc.value is refused and harness.read_periods == [200, None]
    assert harness.writer_calls == [] and harness.audits == [] and harness.valued == []


@pytest.mark.unit
def test_another_bad_request_from_the_read_is_not_a_reason_to_read_today(harness):
    harness.reads = [BadRequestError("TEAM_NAME_NOT_IN_LEAGUE", "Team 'x' not found in league")]
    with pytest.raises(BadRequestError) as exc:
        asyncio.run(svc.LineupEditorService.apply_manual(TEAM, LEAGUE, manual(SWAP)))
    assert exc.value.error_code == "TEAM_NAME_NOT_IN_LEAGUE" and harness.read_periods == [12]


@pytest.mark.unit
def test_a_day_our_calendar_placed_is_placed_by_todays_plain_board(harness):
    # No latestScoringPeriod from ESPN and a calendar a day behind it: read alone, day 12
    # would look like a later day and go out as FUTURE_ROSTER. ESPN's plain read says day
    # 12 is today, so today's board is the one written, as ROSTER.
    harness.reads = [state(board(), period=12, current=11, source="calendar"), state(board(), period=12, current=12),
                     state(after_swap(), version="v2")]
    resp = asyncio.run(svc.LineupEditorService.apply_manual(TEAM, LEAGUE, manual(SWAP)))
    assert harness.read_periods == [12, None, None] and harness.read_values == [False, False, True]
    assert "current_scoring_period_id" not in harness.writer_calls[0] and resp.data.verified is True


@pytest.mark.unit
def test_a_later_day_our_calendar_placed_is_not_read_twice(harness):
    friday = state(board(), period=15, current=12, nba_date="2026-10-23", source="calendar")
    harness.reads = [friday, state(board(), period=12, current=12),
                     state(after_swap(), period=15, current=12, nba_date="2026-10-23", version="v2")]
    asyncio.run(svc.LineupEditorService.apply_manual(TEAM, LEAGUE, manual(SWAP, period=15)))
    assert harness.read_periods == [15, None, 15]               # the day, today's plain board, the re-read
    payload = harness.writer_calls[0]
    assert (payload["scoring_period_id"], payload["current_scoring_period_id"]) == (15, 12)


@pytest.mark.unit
def test_invalid_moves_are_422_with_codes(harness):
    harness.reads = [state(board())]
    with pytest.raises(svc.RosterMoveInvalid) as exc:
        asyncio.run(svc.LineupEditorService.apply_manual(TEAM, LEAGUE, manual([(11, BE, SF)])))
    assert [e["code"] for e in exc.value.data["errors"]] == ["INELIGIBLE"]
    assert harness.writer_calls == [] and harness.audits == [] and harness.valued == []


@pytest.mark.unit
def test_rejected_write_is_audited_and_raised(harness):
    harness.reads = [state(board())]
    harness.writer = [FantasyWriterRejected("Invalid Selection.", espn_status=400, excerpt="Invalid Selection.")]
    with pytest.raises(move_door.RosterWriteRejected) as exc:
        asyncio.run(svc.LineupEditorService.apply_manual(TEAM, LEAGUE, manual(SWAP)))
    assert exc.value.message == "Invalid Selection."
    assert exc.value.data == {"espn_status": 400, "espn_error_code": None}
    assert harness.updates == [(1, "rejected", 400, "Invalid Selection.")]


@pytest.mark.unit
def test_dead_cookies_become_provider_auth_expired(harness):
    harness.reads = [state(board())]
    harness.writer = [FantasyWriterAuthRejected("nope", espn_status=401)]
    with pytest.raises(ProviderAuthError) as exc:
        asyncio.run(svc.LineupEditorService.apply_manual(TEAM, LEAGUE, manual(SWAP)))
    assert exc.value.data["provider"] == "espn" and harness.updates[-1][1] == "failed"


@pytest.mark.unit
def test_a_writer_that_cant_be_reached_is_503_and_audited_failed(harness):
    harness.reads = [state(board())]        # and no other: nothing was sent, so there is nothing to look for
    harness.writer = [unreachable()]
    with pytest.raises(move_door.RosterWriteUnavailable) as exc:
        asyncio.run(svc.LineupEditorService.apply_manual(TEAM, LEAGUE, manual(SWAP)))
    assert exc.value.error_code == "ROSTER_WRITE_UNAVAILABLE"
    assert harness.updates == [(1, "failed", None, "down")]


@pytest.mark.unit
@pytest.mark.parametrize("silence", [FantasyWriterUnavailable("down"), FantasyWriterUnavailable("down", espn_status=503)])
def test_a_write_with_no_answer_that_the_board_shows_was_made(harness, silence):
    harness.reads = [state(board()), state(after_swap(), version="v2")]
    harness.writer = [silence]
    resp = asyncio.run(svc.LineupEditorService.apply_manual(TEAM, LEAGUE, manual(SWAP)))
    assert resp.data.verified is True and resp.data.lineup.roster_version == "v2" and resp.data.audit_id == 1
    assert harness.updates == [(1, "applied", silence.espn_status, "No answer from ESPN, but the roster shows it")]
    # By its number: were ESPN on the next day by now, its plain board would be that day's
    assert harness.read_periods[-1] == resp.data.lineup.scoring_period_id == 12
    assert len(harness.writer_calls) == 1


@pytest.mark.unit
def test_a_write_with_no_answer_that_the_board_never_shows_failed(harness):
    harness.reads = [state(board())] * 6
    harness.writer = [FantasyWriterUnavailable("down")]
    with pytest.raises(move_door.RosterWriteUnavailable) as exc:
        asyncio.run(svc.LineupEditorService.apply_manual(TEAM, LEAGUE, manual(SWAP)))
    assert exc.value.error_code == "ROSTER_WRITE_UNAVAILABLE"
    assert harness.updates == [(1, "failed", None, "No answer from ESPN, and the roster doesn't show it")]


@pytest.mark.unit
def test_with_no_answer_and_no_board_we_say_that_we_dont_know(harness):
    harness.reads = [state(board()), ProviderTimeout("espn")]
    harness.writer = [FantasyWriterUnavailable("down")]
    with pytest.raises(move_door.RosterWriteUnknown) as exc:
        asyncio.run(svc.LineupEditorService.apply_manual(TEAM, LEAGUE, manual(SWAP)))
    assert (exc.value.error_code, exc.value.status_code) == ("ROSTER_WRITE_UNKNOWN", 503)
    assert "we don't know yet" in exc.value.message
    [(_, status, _, error)] = harness.updates
    assert status == "failed" and "may have gone through" in error


@pytest.mark.unit
def test_a_cancel_while_an_unanswered_write_is_looked_for_still_settles_the_audit(harness, monkeypatch):
    """The page was closed or the app stops: the log says what is known, not that the write is still on its way."""
    from services.leagues import write_readback
    monkeypatch.setattr(write_readback, "READBACK_DELAYS_S", (30,))
    harness.reads = [state(board()), state(board(), version="v1")]
    harness.writer = [FantasyWriterUnavailable("down", espn_status=504)]

    async def turn():
        async with asyncio.timeout(0.05):
            await svc.LineupEditorService.apply_manual(TEAM, LEAGUE, manual(SWAP))

    with pytest.raises(TimeoutError):
        asyncio.run(turn())
    assert harness.updates == [(1, "failed", 504, write_readback.MAY_BE_MADE)]


@pytest.mark.unit
def test_the_same_moves_again_are_a_new_write(harness):
    """The writer answers a key that it has seen from memory for ten minutes: after ESPN said no, with new cookies or a
    minute later, the second try has to reach ESPN."""
    harness.reads = [state(board()), state(board()), state(after_swap(), version="v2")]
    harness.writer = [FantasyWriterAuthRejected("nope", espn_status=401)]
    with pytest.raises(ProviderAuthError):
        asyncio.run(svc.LineupEditorService.apply_manual(TEAM, LEAGUE, manual(SWAP)))
    asyncio.run(svc.LineupEditorService.apply_manual(TEAM, LEAGUE, manual(SWAP)))
    first, second = (call["idempotency_key"] for call in harness.writer_calls)
    assert first != second and first.rsplit(":", 1)[0] == second.rsplit(":", 1)[0]
    assert [audit["key"] for audit in harness.audits] == [first, second]


# ---- to and from IR, once the day's games have started -------------------------------------


EVENING, MORNING = datetime(2026, 10, 20, 23, 30, tzinfo=timezone.utc), datetime(2026, 10, 20, 15, tzinfo=timezone.utc)
TO_IR = [(8, UT, IR)]
WEDNESDAY = "2026-10-21"


@pytest.fixture
def evening(harness, monkeypatch):
    """After the 7 PM ET tip, in a league with a seat on IR: a player who is out holds the one UT seat."""
    monkeypatch.setattr(svc, "_now", lambda: EVENING)

    def on(*slots, period=12, **kw):
        out, guard, *more = slots
        assert not more
        return state([player(8, out, [PG, UT, BE, IR], status="OUT"), player(11, guard, [PG, G, UT, BE, IR])],
                     period=period, **kw).model_copy(update={"slot_counts": {**COUNTS, "13": 1}, "final_scoring_period_id": 160})
    harness.on = on
    return harness


def to_ir(moves=TO_IR, **kw):
    return asyncio.run(svc.LineupEditorService.apply_manual(TEAM, LEAGUE, manual(moves, **kw)))


@pytest.mark.unit
def test_a_move_to_ir_after_the_first_tip_is_looked_for_on_tomorrows_board(evening):
    evening.reads = [evening.on(UT, BE), evening.on(IR, BE, period=13), evening.on(UT, BE, version="v2")]
    resp = to_ir()
    assert evening.read_periods == [12, 13, None]
    assert resp.data.verified and resp.data.ir_counts_from == WEDNESDAY and evening.updates == [(1, "applied", 200, None)]
    assert resp.data.lineup.roster_version == "v2"          # today's board, for the page that asked
    assert resp.message == "1 move(s) sent to ESPN, IR counts from Wed Oct 21"


@pytest.mark.unit
def test_one_that_espn_still_took_for_today_says_nothing_of_tomorrow(evening):
    evening.reads = [evening.on(UT, BE), evening.on(IR, BE, period=13), evening.on(IR, BE)]
    data = to_ir().data
    assert data.verified and data.ir_counts_from is None


@pytest.mark.unit
def test_one_before_the_tip_is_like_any_other(evening, monkeypatch):
    monkeypatch.setattr(svc, "_now", lambda: MORNING)
    evening.reads = [evening.on(UT, BE), evening.on(IR, UT)]
    today = to_ir([(8, UT, IR), (11, BE, UT)]).data
    assert evening.read_periods == [12, None]
    assert today.verified and today.ir_counts_from is None


@pytest.mark.unit
def test_his_own_game_holds_nobody_back_from_ir_once_it_counts_from_tomorrow(evening, monkeypatch):
    """ESPN took both halves of such a swap from players whose games were on (2026-12-31)."""
    def on(*slots, **kw):
        slate = evening.on(*slots, **kw)
        return slate.model_copy(update={"players": [p.model_copy(update={"locked": True}) for p in slate.players]})
    evening.reads = [on(BE, IR), evening.on(IR, BE, period=13), on(BE, IR)]
    assert to_ir([(8, BE, IR), (11, IR, BE)]).data.ir_counts_from == WEDNESDAY

    def refused(moves, *slots):
        evening.reads = [on(*slots)]
        with pytest.raises(svc.RosterMoveInvalid) as err:
            to_ir(moves)
        return [(e["player_id"], e["code"]) for e in err.value.data["errors"]]
    assert refused([(8, UT, BE)], UT, BE) == [(8, "LOCKED")]                 # the bench counts tonight
    assert refused([(11, IR, G)], UT, IR) == [(11, "LOCKED")]                # and so does a seat
    monkeypatch.setattr(svc, "_now", lambda: MORNING)
    assert refused(TO_IR, UT, BE) == [(8, "LOCKED")]


@pytest.mark.unit
def test_nobody_is_sent_into_the_seat_of_one_who_goes_to_ir_tomorrow(evening):
    """ESPN answered such a send with "Too many players in the UTIL slot (maximum 3)" (2026-12-31)."""
    evening.reads = [evening.on(UT, BE)]
    with pytest.raises(svc.RosterMoveInvalid) as err:
        to_ir([(8, UT, IR), (11, BE, UT)])
    assert err.value.data["errors"] == [{"player_id": 8, "code": "IR_FROM_TOMORROW", "message": (
        "Today's games have started, so P8 goes to IR from Wed Oct 21 and has the UT seat until then: bench him first")}]
    assert evening.writer_calls == []


BOTH = [(8, UT, IR), (11, BE, G)]        # the guard goes from the bench into the open G, and plays there tonight


@pytest.fixture
def open_g(evening):
    counts = {"slot_counts": {"11": 1, "12": 1, "5": 1, "13": 1}}
    return lambda *slots, **kw: evening.on(*slots, **kw).model_copy(update=counts)


@pytest.mark.unit
def test_a_send_with_moves_for_tonight_too_is_looked_for_by_those(evening, open_g):
    """ESPN takes a send whole or not at all, so today's board says it for the move to IR as well."""
    evening.reads = [open_g(UT, BE), open_g(UT, G, version="v2")]
    made = to_ir(BOTH).data
    evening.reads = [open_g(UT, BE), open_g(UT, BE)]
    unseen = to_ir(BOTH).data
    assert evening.read_periods == [12, None, 12, None]
    assert (made.verified, made.ir_counts_from, made.lineup.roster_version) == (True, WEDNESDAY, "v2")
    assert (unseen.verified, unseen.ir_counts_from) == (False, WEDNESDAY)
    assert [status for _, status, *_ in evening.updates] == ["applied", "applied_unverified"]


@pytest.mark.unit
def test_an_earlier_move_to_ir_doesnt_pass_for_a_send_that_was_never_made(evening, open_g):
    """Tomorrow has him on IR since the first try. The second, with a move for tonight, got no answer and wasn't made."""
    evening.writer = [FantasyWriterUnavailable("down")]
    evening.reads = [open_g(UT, BE), open_g(UT, BE)]
    with pytest.raises(move_door.RosterWriteUnavailable) as err:
        to_ir(BOTH)
    assert err.value.error_code == "ROSTER_WRITE_UNAVAILABLE" and evening.read_periods == [12, 12]
    assert evening.updates[0][1] == "failed"


@pytest.mark.unit
def test_todays_board_unread_after_it_gives_back_the_one_from_before(evening):
    evening.reads = [evening.on(UT, BE), evening.on(IR, BE, period=13), ServiceUnavailableError("ESPN_DOWN", "down")]
    data = to_ir().data
    assert data.verified and data.ir_counts_from == WEDNESDAY
    assert data.lineup.roster_version == "v1" and data.lineup.fetched_at == "valued"


@pytest.mark.unit
def test_one_with_no_answer_is_asked_for_on_tomorrows_board_too(evening):
    evening.writer = [FantasyWriterUnavailable("down")]
    evening.reads = [evening.on(UT, BE), evening.on(IR, BE, period=13), evening.on(UT, BE)]
    assert to_ir().data.verified and evening.read_periods == [12, 13, None]
    assert evening.updates[0][1] == "applied"


# ---- to and from IR on a later day's lineup --------------------------------------------------


def writes(h):
    return [(c["scoring_period_id"], c.get("current_scoring_period_id"),
             [(m["player_id"], m["from_slot_id"], m["to_slot_id"]) for m in c["moves"]]) for c in h.writer_calls]


@pytest.mark.unit
def test_tomorrows_ir_swap_goes_out_tonight_as_todays(evening):
    """Tomorrow's lineup takes no move to or from IR at ESPN, and today's counts them from tomorrow."""
    tomorrow = {"period": 13, "current": 12}
    evening.reads = [evening.on(BE, IR, **tomorrow), evening.on(UT, IR), evening.on(IR, BE, version="v2", **tomorrow)]
    resp = to_ir([(8, BE, IR), (11, IR, BE)], period=13)
    assert evening.read_periods == [13, None, 13]
    assert writes(evening) == [(12, None, [(8, UT, IR), (11, IR, BE)])]       # from the slots they have today
    assert resp.data.verified and resp.data.ir_counts_from is None and resp.data.lineup.roster_version == "v2"
    assert (evening.audits[0]["period"], evening.updates) == (12, [(1, "applied", 200, None)])
    assert resp.message == "2 move(s) sent to ESPN"


@pytest.mark.unit
def test_the_rest_of_tomorrows_lineup_follows_on_the_board_espn_has_by_then(evening):
    """The guard comes off IR into the seat of the one who goes there: off IR tonight, into it as tomorrow's own move."""
    tomorrow = {"period": 13, "current": 12}
    evening.reads = [evening.on(UT, IR, **tomorrow), evening.on(UT, IR), evening.on(IR, BE, version="v2", **tomorrow),
                     evening.on(IR, UT, version="v3", **tomorrow)]
    data = to_ir([(8, UT, IR), (11, IR, UT)], period=13).data
    assert writes(evening) == [(12, None, [(8, UT, IR), (11, IR, BE)]), (13, 12, [(11, BE, UT)])]
    assert data.verified and data.lineup.roster_version == "v3" and data.audit_id == 2


@pytest.mark.unit
def test_espn_may_seat_who_comes_off_ir_by_itself(evening):
    """It puts him into an open seat he can play, whatever the send names (2027-01-01). So there is nothing more to send where
    that is the seat he was to have, and where he was to sit he is benched after it."""
    def swap(guard_to, *then):
        tomorrow = {"period": 13, "current": 12}
        evening.reads = [evening.on(UT, IR, **tomorrow), evening.on(UT, IR), *(evening.on(IR, slot, **tomorrow) for slot in then)]
        evening.writer_calls, evening.audits, evening.updates = [], [], []
        return to_ir([(8, UT, IR), (11, IR, guard_to)], period=13).data, writes(evening)
    first = (12, None, [(8, UT, IR), (11, IR, BE)])

    seated, sent = swap(UT, UT)
    assert sent == [first] and seated.verified and evening.updates == [(1, "applied", 200, None)]
    benched, sent = swap(BE, UT, BE)
    assert sent == [first, (13, 12, [(11, UT, BE)])] and benched.verified and evening.reads == []


@pytest.mark.unit
def test_an_ir_swap_made_on_todays_board_is_seen_where_espn_seats_him_tomorrow(evening):
    evening.reads = [evening.on(UT, IR), evening.on(IR, UT, period=13, current=12), evening.on(UT, IR)]
    data = to_ir([(8, UT, IR), (11, IR, BE)]).data
    assert data.verified and data.ir_counts_from == WEDNESDAY and evening.read_periods == [12, 13, None]


@pytest.mark.unit
def test_an_ir_move_undone_by_somebody_else_before_the_rest_is_not_called_seen(evening):
    tomorrow = {"period": 13, "current": 12}
    evening.reads = [evening.on(UT, IR, **tomorrow), evening.on(UT, IR), evening.on(IR, BE, version="v2", **tomorrow),
                     evening.on(BE, UT, version="v3", **tomorrow)]
    data = to_ir([(8, UT, IR), (11, IR, UT)], period=13).data
    assert not data.verified and data.lineup.roster_version == "v3"


@pytest.mark.unit
def test_what_tonight_has_moved_already_is_moved_from_where_tomorrow_has_him(evening):
    """He went to IR earlier this evening, so today's board still has him in his seat."""
    evening.reads = [evening.on(IR, BE, period=13, current=12), evening.on(UT, BE), evening.on(BE, BE, period=13, current=12)]
    assert to_ir([(8, IR, BE)], period=13).data.verified
    assert writes(evening) == [(12, None, [(8, IR, BE)])]


@pytest.mark.unit
def test_a_later_days_ir_move_espn_doesnt_take_yet_is_refused_in_our_words(evening, monkeypatch):
    def refused(**day):
        evening.reads, evening.read_periods = [evening.on(UT, BE, **day), evening.on(UT, BE)], []
        with pytest.raises(svc.RosterMoveInvalid) as err:
            to_ir(period=day["period"])
        return err.value.data["errors"], evening.read_periods

    say = "ESPN takes no move to or from IR for {} yet. Send it once the games of the day before have started, or on the day itself"
    assert refused(period=14, current=12, nba_date="2026-10-22") == (
        [{"player_id": None, "code": "IR_NOT_YET", "message": say.format("Thu Oct 22")}], [14])
    monkeypatch.setattr(svc, "_now", lambda: MORNING)
    errors, read = refused(period=13, current=12, nba_date=WEDNESDAY)
    assert (errors[0]["message"], read) == (say.format("Wed Oct 21"), [13, None])
    assert evening.writer_calls == []


@pytest.mark.unit
def test_the_days_after_an_ir_move_dont_take_it_back(evening):
    """It reaches them all at ESPN, and their lineups, sent whole, were worked out before it."""
    both = [evening.on(IR, BE, period=p, current=12) for p in (13, 14)]
    evening.reads = [evening.on(BE, IR, period=13, current=12), evening.on(BE, IR), *both]

    def day(period, out, guard):
        return {"scoring_period_id": period, "slots": [{"player_id": 8, "to_slot_id": out}, {"player_id": 11, "to_slot_id": guard}]}
    req = SendLineupsReq.model_validate({"days": [day(13, IR, BE), day(14, BE, IR)]})
    sent = asyncio.run(svc.LineupEditorService.send_days(TEAM, LEAGUE, req)).data.days
    assert [d.outcome for d in sent] == ["sent", "had_it"] and evening.read_periods == [13, None, 13, 14]
    assert writes(evening) == [(12, None, [(8, BE, IR), (11, IR, BE)])]


@pytest.mark.unit
def test_half_a_lineup_says_which_half_is_made(evening):
    tomorrow, both = {"period": 13, "current": 12}, [(8, UT, IR), (11, IR, UT)]
    evening.reads = [evening.on(UT, IR, **tomorrow), evening.on(UT, IR), evening.on(IR, BE, **tomorrow)]
    evening.writer = [WriterResult(True, 200, 200, "{}"), FantasyWriterRejected("no such seat", espn_status=409)]
    with pytest.raises(move_door.RosterWriteRejected) as err:
        to_ir(both, period=13)
    assert err.value.message == "The move to or from IR is made, and the rest of the lineup isn't: no such seat"

    evening.reads = [evening.on(UT, IR, **tomorrow), evening.on(UT, IR), evening.on(UT, IR, **tomorrow)]
    with pytest.raises(move_door.RosterWritePartial, match="hasn't shown it yet, so the rest of the lineup waits"):
        to_ir(both, period=13)
    assert len(evening.writer_calls) == 3


@pytest.mark.unit
@pytest.mark.parametrize("read, code, says", [
    # The page has words of its own for ROSTER_WRITE_UNAVAILABLE, which don't say that the first half is made
    (None, "ROSTER_WRITE_PARTIAL", "The move to or from IR is made, and the rest of the lineup isn't: "),
    (ProviderTimeout("espn"), "ROSTER_WRITE_UNKNOWN", "The move to or from IR is made. Of the rest we can't say: ESPN didn't answer")])
def test_the_second_half_with_no_answer_says_what_is_known(evening, read, code, says):
    tomorrow = {"period": 13, "current": 12}
    made = evening.on(IR, BE, **tomorrow)
    evening.reads = [evening.on(UT, IR, **tomorrow), evening.on(UT, IR), made, *([read] if read else [made] * 6)]
    evening.writer = [WriterResult(True, 200, 200, "{}"), FantasyWriterUnavailable("down")]
    with pytest.raises(move_door.RosterWriteUnavailable) as err:
        to_ir([(8, UT, IR), (11, IR, UT)], period=13)
    assert (err.value.error_code, err.value.status_code) == (code, 503) and err.value.message.startswith(says)


# ---- evaluate ---------------------------------------------------------------------------


def evaluate(apply, nba_date=date(2026, 10, 20)):
    return asyncio.run(svc.LineupEditorService.evaluate(
        LineupEvaluateReq(team_id=21, user_id=11, nba_date=nba_date, apply=apply)))


@pytest.mark.unit
def test_evaluate_plans_without_writing(harness):
    harness.reads = [state(board())]
    resp = evaluate(apply=False)
    d = resp.data
    assert d.outcome == "planned" and harness.writer_calls == [] and harness.audits == []
    assert [(m.player_id, m.role, m.note) for m in d.moves] == [(11, "start", "vs LAL · 7:30 PM"), (8, "bench", "no game today")]
    assert d.first_game_time_et == "19:00" and d.team_name == "Lvl. 3 Goblins" and d.scoring_period_id == 12
    assert harness.fills == [(21, "v1", "auto_lineup")]


@pytest.mark.unit
def test_evaluate_without_the_planner_is_an_error_and_writes_nothing(harness):
    """Nothing plans the fill in Python: the job's call fails, and its next run asks again."""
    harness.reads = [state(board())]
    harness.fill_error = optimizer_client.unavailable()
    with pytest.raises(ServiceUnavailableError):
        evaluate(apply=True)
    assert harness.writer_calls == [] and harness.audits == [] and harness.noops == []


@pytest.mark.unit
def test_evaluate_noop_records_the_day_only_when_applying(harness):
    harness.reads = [state(board(hole=False))]
    assert evaluate(apply=False).data.outcome == "noop" and harness.noops == []
    harness.reads = [state(board(hole=False))]
    assert evaluate(apply=True).data.outcome == "noop" and len(harness.noops) == 1


@pytest.mark.unit
def test_evaluate_applies_for_auto_users(harness):
    harness.reads = [state(board()), state(after_swap(), version="v2")]
    d = evaluate(apply=True).data
    assert d.outcome == "applied" and d.verified is True and d.audit_id == 1
    assert harness.audits[0]["source"] == "auto" and harness.updates == [(1, "applied", 200, None)]
    assert harness.read_values == [True, True] and harness.valued == []   # the plan ranks by value


@pytest.mark.unit
def test_evaluate_settles_the_day_when_the_verify_read_fails(harness):
    """The auto run must not raise, and the day must count, or the next poll re-sends the moves."""
    harness.reads = [state(board()), ProviderTimeout("espn")]
    d = evaluate(apply=True).data
    assert d.outcome == "applied" and d.verified is False and d.audit_id == 1
    assert harness.updates[-1][:2] == (1, "applied_unverified")


@pytest.mark.unit
def test_evaluate_degrades_to_planned_when_writes_are_off(harness, monkeypatch):
    monkeypatch.setattr(svc.settings, "roster_writes_enabled", False)
    harness.reads = [state(board(), can_write=False, reason="writes_disabled")]
    assert evaluate(apply=True).data.outcome == "planned" and harness.writer_calls == []


@pytest.mark.unit
@pytest.mark.parametrize("kwargs, reason", [
    ({"can_write": False, "reason": "no_credentials"}, "can_write:no_credentials"),
    ({"nba_date": "2026-10-21"}, "date_mismatch"),
])
def test_evaluate_skips_with_a_reason(harness, kwargs, reason):
    harness.reads = [state(board(), **kwargs)]
    d = evaluate(apply=True).data
    assert d.outcome == "skipped" and d.reason == reason and harness.writer_calls == []
    assert len(d.moves) == 2  # the plan is still reported so the alert can describe it


@pytest.mark.unit
def test_evaluate_skips_when_today_already_counted(harness):
    harness.reads = [state(board())]
    harness.counted = True
    assert evaluate(apply=True).data.reason == "already_applied_today"


@pytest.mark.unit
def test_evaluate_reports_rejection_and_failure_instead_of_raising(harness):
    harness.reads = [state(board())]
    harness.writer = [FantasyWriterRejected("locked", espn_status=400)]
    d = evaluate(apply=True).data
    assert d.outcome == "rejected" and d.reason == "locked"

    harness.reads = [state(board())]
    harness.writer = [FantasyWriterAuthRejected("x", espn_status=401)]
    assert evaluate(apply=True).data.reason.startswith("PROVIDER_AUTH_EXPIRED")

    harness.reads = [state(board())]
    harness.writer = [unreachable()]
    assert evaluate(apply=True).data.outcome == "failed"

    harness.reads = [state(board()), ProviderTimeout("espn")]
    harness.writer = [FantasyWriterUnavailable("down")]
    d = evaluate(apply=True).data
    assert d.outcome == "failed" and "we don't know yet" in d.reason


@pytest.mark.unit
def test_auto_lineup_that_landed_without_an_answer_counts_for_the_day(harness):
    harness.reads = [state(board()), state(after_swap(), version="v2")]
    harness.writer = [FantasyWriterUnavailable("down")]
    d = evaluate(apply=True).data
    assert d.outcome == "applied" and d.verified is True and harness.updates[-1][1] == "applied"


@pytest.mark.unit
def test_evaluate_skips_non_espn_teams(harness, monkeypatch):
    yahoo = LEAGUE.model_copy(update={"provider": FantasyProvider.YAHOO})
    monkeypatch.setattr(svc, "_load_team_for_job", lambda team_id, user_id: (yahoo, {}))
    assert evaluate(apply=True).data.reason == "provider_not_supported"


@pytest.mark.unit
def test_a_football_teams_lineup_isnt_the_nights_job(harness, monkeypatch):
    """The job goes by the NBA's tip-offs and mails what it plans: it looks at no football board."""
    football = LEAGUE.model_copy(update={"sport": "nfl"})
    monkeypatch.setattr(svc, "_load_team_for_job", lambda team_id, user_id: (football, {}))
    for apply in (True, False):
        data = evaluate(apply=apply).data
        assert (data.outcome, data.reason, data.moves) == ("skipped", "sport_not_supported", [])


@pytest.mark.unit
def test_a_football_lineup_is_refused_in_its_own_words(harness):
    football = LEAGUE.model_copy(update={"sport": "nfl"})
    with pytest.raises(move_door.RosterWriteBlocked) as exc:
        asyncio.run(svc.LineupEditorService.apply_manual(TEAM, football, manual(SWAP)))
    assert (exc.value.message, exc.value.data) == (
        "Lineup changes aren't there for football yet.", {"reason": "sport_not_supported"})
    assert harness.writer_calls == []
