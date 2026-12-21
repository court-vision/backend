"""
services/steering.py: Dime's holds as inputs to the planners (the Dime autopilot plan, step 4),
and how the planners take them, without Postgres or ESPN.

Covers the rules (`lane_steer`, `blocking`, `share_on`), the words and the read (off by default,
and never raising). The plans that read them run on the features service: the fill's pinned and
sitting lists are `day_plan.held`'s (tests/unit/test_day_plan.py), the lanes' keeps, blocks and
shares the stream planner's inputs (tests/unit/test_stream_lane_rules.py).
"""

import asyncio
from datetime import date
from types import SimpleNamespace

import pytest

from services import steering
from services.steering import BLOCK, KEEP, NO_STEER, OVERRIDE, PIN, Hold

PG, SG, SF, PF, C, G, F, UT, BE, IR = 0, 1, 2, 3, 4, 5, 6, 11, 12, 13
D0 = date(2026, 11, 16)
D1, D2, D3 = date(2026, 11, 17), date(2026, 11, 18), date(2026, 11, 19)


def hold(kind, pid, start=D0, end=None, *, share=None, hid=1, reason="why"):
    return Hold(id=hid, kind=kind, player_id=pid, starts_on=start, ends_on=end or start, share=share, reason=reason,
                name=f"Player {pid}")


# ---- the rules ------------------------------------------------------------------------------


@pytest.mark.unit
def test_a_hold_covers_its_days_and_no_others():
    h = hold(KEEP, 1, D1, D2)
    assert [h.covers(d) for d in (D0, D1, D2, D3)] == [False, True, True, False]
    assert steering.on_day([h, hold(PIN, 2, D0)], D1) == [h]
    assert steering.on_day([h, hold(PIN, 2, D1)], D1, PIN)[0].player_id == 2


@pytest.mark.unit
def test_a_players_share_is_his_overrides_or_one_and_the_later_override_counts():
    holds = [hold(OVERRIDE, 1, D0, D2, share=0.5, hid=1), hold(OVERRIDE, 1, D1, share=0.0, hid=2),
             hold(KEEP, 1, D0, D3, hid=3)]
    assert [steering.share_on(holds, 1, d) for d in (D0, D1, D2, D3)] == [0.5, 0.0, 0.5, 1.0]
    assert steering.share_on(holds, 2, D0) == 1.0
    # The live list is by start day: a newer override that starts earlier still wins its days.
    by_start = [hold(OVERRIDE, 1, D0, D2, share=0.5, hid=8), hold(OVERRIDE, 1, D1, D2, share=0.0, hid=7)]
    assert [steering.share_on(by_start, 1, d) for d in (D0, D1, D2)] == [0.5, 0.5, 0.5]


@pytest.mark.unit
def test_the_lanes_see_shares_by_day_blocks_and_keeps_by_day_index_and_no_pins():
    days = [D0, D1, D2]
    holds = [hold(OVERRIDE, 1, D1, share=0.5), hold(OVERRIDE, 4, D3, share=0.0), hold(BLOCK, 2, D0, D1),
             hold(KEEP, 3, D2, D3), hold(PIN, 5, D0)]
    s = steering.lane_steer(holds, days)
    assert s.shares == {1: (1.0, 0.5, 1.0)}           # 4's override falls outside the horizon
    assert s.no_add == {2: frozenset({0, 1})} and s.kept == {3: frozenset({2})}
    assert s.share(1, 1) == 0.5 and s.share(9, 0) == 1.0 and not s.empty
    assert steering.lane_steer([], days) is NO_STEER and NO_STEER.empty
    assert steering.lane_steer([hold(PIN, 5, D0)], days).empty


@pytest.mark.unit
def test_a_proposed_move_runs_into_a_block_on_its_add_or_a_keep_on_its_drop():
    holds = [hold(BLOCK, 10, D0, D1, hid=1), hold(KEEP, 20, D1, hid=2)]
    assert steering.blocking(holds, add=10, drop=None, day=D0).id == 1
    assert steering.blocking(holds, add=None, drop=20, day=D1).id == 2
    assert steering.blocking(holds, add=10, drop=20, day=D2) is None
    assert steering.blocking(holds, add=20, drop=10, day=D1) is None    # a keep doesn't stop his add


@pytest.mark.unit
def test_the_words():
    assert steering.day_span(D0, D0) == "Mon 11/16"
    assert steering.day_span(D0, D2) == "Mon 11/16 to Wed 11/18"
    assert steering.kind_words(OVERRIDE, 0) == "expected to miss"
    assert steering.kind_words(OVERRIDE, 0.5) == "counted at 50% of his value"
    assert steering.kind_words(PIN) == "pinned in his slot"


# ---- the read -------------------------------------------------------------------------------


def _row(**kw):
    base = dict(id=7, kind=KEEP, player_id=1, starts_on=D0, ends_on=D1, share=None, reason="r", player_name="A")
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.mark.unit
def test_the_live_holds_are_read_and_a_failed_read_is_no_holds(monkeypatch):
    async def rows(team_id, today=None):
        return [_row(), _row(id=8, kind=OVERRIDE, share=0.5)]
    monkeypatch.setattr(steering, "live_rows", rows)
    got = asyncio.run(steering.holds_for(21, D0))
    assert [(h.id, h.kind, h.share) for h in got] == [(7, KEEP, None), (8, OVERRIDE, 0.5)]

    async def broken(team_id, today=None):
        raise RuntimeError("db down")
    monkeypatch.setattr(steering, "live_rows", broken)
    assert asyncio.run(steering.holds_for(21, D0)) == []


@pytest.mark.unit
def test_a_sent_lineup_chip_pins_only_the_players_it_benched_who_play_that_day(monkeypatch):
    made = []

    class FakeHold:
        @staticmethod
        def create(**kw):
            made.append(kw)

    import db.models.team_holds as model
    monkeypatch.setattr(model, "TeamHold", FakeHold)
    row = SimpleNamespace(id=31, team_id=21, user_id=11, nba_date=D0, reason="Rest night", moves=[
        {"espn_id": 1, "name": "A", "role": "bench", "team": "DEN"},
        {"espn_id": 2, "name": "B", "role": "start"},
        {"espn_id": 3, "name": "C", "role": "shift"},
        {"espn_id": 4, "name": "D", "role": "bench"},   # no game that day, or out: the fill never starts him
    ])
    playable = frozenset({1, 2, 3})
    assert steering._pin_benched.__wrapped__(row, None, "user", playable) == 1  # the repository function, without run_db
    assert [(m["kind"], m["player_id"], m["starts_on"], m["ends_on"], m["proposal_id"], m["reason"], m["applied_by"])
            for m in made] == [(PIN, 1, D0, D0, 31, "Rest night", "user")]
    steering._pin_benched.__wrapped__(row, None, "dime", playable)             # a chip Dime sent itself
    assert made[-1]["applied_by"] == "dime"
    # Nobody benched plays that day: no pin at all
    assert steering._pin_benched.__wrapped__(row, None, "user", frozenset({2, 3})) == 0


def _board_player(pid, *, game=True, status="ACTIVE", nba_id=None):
    return SimpleNamespace(player_id=pid, name=f"P{pid}", lineup_slot_id=12, eligible_slot_ids=[0, 12],
                           has_game_today=game, game_time_et="19:00" if game else None, opponent="GSW" if game else None,
                           injury_status=status, nba_player_id=nba_id, locked=False, avg_points=30.0, injured=False)


@pytest.mark.unit
def test_a_player_with_a_game_who_isnt_out_counts_as_playing():
    board = SimpleNamespace(players=[
        _board_player(1), _board_player(2, game=False), _board_player(3, status="OUT"),
        _board_player(4, status="DOUBTFUL"), _board_player(5, status="QUESTIONABLE"),
        _board_player(6, game=False, status="OUT"),
    ])
    # A doubtful player (4) counts: the fill can start him over an idle or out starter
    assert steering.playable_ids(board) == frozenset({1, 4, 5})


@pytest.mark.unit
def test_a_player_counts_as_playing_when_espn_or_our_verdict_has_him_playing():
    board = SimpleNamespace(players=[
        _board_player(1, status="OUT", nba_id=101), _board_player(2, nba_id=102), _board_player(3, status="OUT", nba_id=103),
        _board_player(4, game=False, nba_id=104),
    ])
    verdicts = {101: ("available", "out"), 102: ("out", None), 104: ("available", None)}
    # ESPN still lists 1 as out but we've cleared him: the fill (on our verdicts) can start him again.
    # 2 is out by our verdict only: he keeps the pin ESPN's word gave him. 3 is out by both, 4 has no game.
    assert steering.playable_ids(board, verdicts) == frozenset({1, 2})
    assert steering.playable_ids(board) == frozenset({2})


@pytest.mark.unit
def test_a_sent_chip_s_pins_read_our_verdicts_for_its_day(monkeypatch):
    seen = {}

    async def run_db(name, fn, *a):
        return SimpleNamespace(id=31, kind="lineup")

    async def today(nba_ids, day):
        from schemas.availability import Verdict
        seen["asked"] = (sorted(nba_ids), day)
        return [Verdict(nba_player_id=101, game_date=day.isoformat(), verdict="available", previous_verdict="out")]

    async def pin(row, now, by, playable):
        seen["playable"] = playable
        return 1
    monkeypatch.setattr(steering, "run_db", run_db)
    monkeypatch.setattr(steering, "_pin_benched", pin)
    from services import availability_service
    monkeypatch.setattr(availability_service.AvailabilityService, "today", staticmethod(today))
    board = SimpleNamespace(nba_date=D0.isoformat(), players=[_board_player(1, status="OUT", nba_id=101)])
    asyncio.run(steering.pin_benched(31, board))
    assert seen == {"asked": ([101], D0), "playable": frozenset({1})}


@pytest.mark.unit
def test_a_pin_that_cant_be_made_never_fails_the_lineup_write(monkeypatch):
    async def broken(*a, **kw):
        raise RuntimeError("db down")
    monkeypatch.setattr(steering, "run_db", broken)
    asyncio.run(steering.pin_benched(31, SimpleNamespace(players=[])))


@pytest.mark.unit
def test_only_a_lineup_chip_pins(monkeypatch):
    reads, made = [], []

    async def run_db(name, fn, *a):
        reads.append(name)
        return SimpleNamespace(id=31, kind="transaction")

    async def pin(row, now, by, playable):
        made.append(row.id)
        return 1
    monkeypatch.setattr(steering, "run_db", run_db)
    monkeypatch.setattr(steering, "_pin_benched", pin)
    asyncio.run(steering.pin_benched(31, SimpleNamespace(players=[])))
    assert reads == ["steering.pin_row"] and made == []
