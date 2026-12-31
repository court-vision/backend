"""
The lineup planner's shapes and the Week desk's check of a move (services.leagues.lineup_planner): the
tiers, and `validate_moves`. The planner itself runs on the features service (services/moves/day_plan.py),
whose own tests cover its rules.

Slot ids are ESPN's: 0 PG, 1 SG, 2 SF, 3 PF, 4 C, 5 G, 6 F, 11 UT, 12 BE, 13 IR.
Slot counts come from the real ESPN settings fixture (1 of each position, 1 G,
1 F, 3 UT, 3 BE, 1 IR) so the tests speak the league's own vocabulary.
"""

import json
from pathlib import Path

import pytest

from services.leagues.lineup_planner import (
    TIER_A,
    TIER_A2,
    TIER_B,
    TIER_C,
    Move,
    PlannerPlayer,
    apply_moves,
    validate_moves,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
SETTINGS = json.loads((FIXTURES / "espn_settings_h2h_category.json").read_text())
SLOT_COUNTS = {int(k): v for k, v in SETTINGS["settings"]["rosterSettings"]["lineupSlotCounts"].items()}

PG, SG, SF, PF, C, G, F, UT, BE, IR = 0, 1, 2, 3, 4, 5, 6, 11, 12, 13
GUARD = frozenset({PG, SG, G, UT, BE})
WING = frozenset({SF, PF, F, UT, BE})
BIG = frozenset({C, PF, F, UT, BE})


def player(pid, slot, eligible=GUARD, *, game=True, status=None, locked=False, value=10.0, name=None,
           previous=None):
    return PlannerPlayer(
        player_id=pid, name=name or f"P{pid}", slot_id=slot, eligible_slot_ids=frozenset(eligible),
        has_game=game, injury_status=status, locked=locked, value=value,
        game_note="vs LAL · 7:30 PM" if game else None, previous_status=previous,
    )


def full_lineup(overrides=None):
    """A legal 13-man roster: one starter per slot, three UT, three bench, nobody on IR."""
    base = {
        1: player(1, PG), 2: player(2, SG), 3: player(3, SF, WING), 4: player(4, PF, WING), 5: player(5, C, BIG),
        6: player(6, G), 7: player(7, F, WING), 8: player(8, UT), 9: player(9, UT, WING), 10: player(10, UT, BIG),
        11: player(11, BE), 12: player(12, BE, WING), 13: player(13, BE, BIG),
    }
    base.update(overrides or {})
    return list(base.values())


# ---- plan_fill ---------------------------------------------------------------------


# ---- the doubtful tier (A2) ---------------------------------------------------------------

NO_GAME_BENCH = {11: player(11, BE, game=False), 12: player(12, BE, WING, game=False),
                 13: player(13, BE, BIG, game=False)}


@pytest.mark.unit
@pytest.mark.parametrize("previous", [None, "QUESTIONABLE", "DOUBTFUL", "ACTIVE"])
def test_doubtful_without_an_out_before_it_is_a2(previous):
    p = player(5, C, BIG, status="DOUBTFUL", previous=previous)
    assert p.tier == TIER_A2 and not p.playable


# ---- plan_reaction: the late-scratch pass ------------------------------------------


@pytest.mark.unit
def test_tiers():
    assert player(1, PG).tier == TIER_A
    assert player(1, PG, status="QUESTIONABLE").tier == TIER_A
    assert player(1, PG, status="doubtful", previous="OUT").tier == TIER_A
    assert player(1, PG, status="DOUBTFUL").tier == TIER_A2
    assert player(1, PG, status="OUT").tier == TIER_B
    assert player(1, PG, status="DOUBTFUL", game=False).tier == TIER_C


# ---- validate_moves / apply_moves ---------------------------------------------------------


def codes(errors):
    return [e.code for e in errors]


@pytest.mark.unit
def test_valid_swap_passes_and_apply_moves_reassigns():
    roster = full_lineup()
    moves = [Move(11, BE, UT), Move(8, UT, BE)]
    assert validate_moves(roster, SLOT_COUNTS, moves) == []
    after = {p.player_id: p.slot_id for p in apply_moves(roster, moves)}
    assert after[11] == UT and after[8] == BE


@pytest.mark.unit
@pytest.mark.parametrize("moves, expected", [
    ([Move(99, BE, UT)], ["UNKNOWN_PLAYER"]),
    ([Move(11, BE, UT), Move(11, BE, G)], ["DUPLICATE_PLAYER"]),
    ([Move(11, BE, BE)], ["SAME_SLOT"]),
    ([Move(11, 14, UT)], ["UNTOUCHABLE_SLOT"]),
    ([Move(11, UT, BE)], ["STALE_SLOT"]),
    ([Move(11, BE, SF)], ["INELIGIBLE"]),
    ([Move(11, BE, IR)], ["INELIGIBLE"]),                 # 13 not in eligible_slot_ids => ESPN would refuse
    ([Move(11, BE, UT)], ["CAPACITY"]),                    # 4 in UT
])
def test_each_validation_code(moves, expected):
    roster = full_lineup()
    assert codes(validate_moves(roster, SLOT_COUNTS, moves)) == expected


@pytest.mark.unit
def test_the_bench_is_unbounded():
    """ESPN lets any starter be benched, leaving his spot empty: a 4th bench player is fine."""
    assert validate_moves(full_lineup(), SLOT_COUNTS, [Move(1, PG, BE)]) == []
    assert validate_moves(full_lineup(), SLOT_COUNTS, [Move(1, PG, BE), Move(2, SG, BE)]) == []


@pytest.mark.unit
def test_coming_off_ir_needs_a_roster_spot():
    full = full_lineup() + [player(14, IR, IR_GUARD)]
    errors = validate_moves(full, SLOT_COUNTS, [Move(14, IR, BE)])
    assert codes(errors) == ["ROSTER_FULL"] and errors[0].player_id is None
    # Trading places with an injured starter keeps the count: fine.
    hurt = without(full, 5) + [player(5, C, IR_BIG, status="OUT")]
    assert validate_moves(hurt, SLOT_COUNTS, [Move(14, IR, BE), Move(5, C, IR)]) == []
    # With a spot free (a bench player gone), he may come back.
    assert validate_moves(without(full, 13), SLOT_COUNTS, [Move(14, IR, BE)]) == []


@pytest.mark.unit
def test_locked_player_cannot_be_moved():
    roster = full_lineup({8: player(8, UT, locked=True)})
    assert codes(validate_moves(roster, SLOT_COUNTS, [Move(8, UT, BE), Move(11, BE, UT)])) == ["LOCKED"]


@pytest.mark.unit
def test_ir_needs_an_injured_player_not_just_the_slot_in_the_list():
    """ESPN lists 13 for everyone and refuses healthy players at transaction time
    (TRAN_ROSTER_INELIGIBLE_IR_NOT_INJURED, captured 2026-09-08) — so we refuse first."""
    everyone_ir = frozenset({PG, UT, IR, BE})
    healthy = full_lineup({8: player(8, UT, everyone_ir)})
    errors = validate_moves(healthy, SLOT_COUNTS, [Move(8, UT, IR), Move(11, BE, UT)])
    assert codes(errors) == ["INELIGIBLE"] and "IR" in errors[0].message and "injured" in errors[0].message
    out = full_lineup({8: player(8, UT, everyone_ir, status="OUT")})
    assert validate_moves(out, SLOT_COUNTS, [Move(8, UT, IR), Move(11, BE, UT)]) == []
    flagged = full_lineup({8: PlannerPlayer(8, "P8", UT, everyone_ir, True, "DAY_TO_DAY", False, 10.0, injured=True)})
    assert validate_moves(flagged, SLOT_COUNTS, [Move(8, UT, IR), Move(11, BE, UT)]) == []


@pytest.mark.unit
def test_a_suspension_is_not_an_injury_so_it_does_not_open_ir():
    """SUSPENSION sits in OUT_STATUSES for tiering, but ESPN still refuses the IR move."""
    everyone_ir = frozenset({PG, UT, IR, BE})
    suspended = player(8, UT, everyone_ir, status="SUSPENSION")
    assert suspended.is_out is True and suspended.ir_eligible is False   # unavailable, not injured
    errors = validate_moves(full_lineup({8: suspended}), SLOT_COUNTS, [Move(8, UT, IR), Move(11, BE, UT)])
    assert codes(errors) == ["INELIGIBLE"] and "injured" in errors[0].message

    # ESPN's own flag still wins: a suspended player it also marks injured may go on IR.
    also_hurt = PlannerPlayer(8, "P8", UT, everyone_ir, True, "SUSPENSION", False, 10.0, injured=True)
    assert also_hurt.ir_eligible is True
    assert validate_moves(full_lineup({8: also_hurt}), SLOT_COUNTS, [Move(8, UT, IR), Move(11, BE, UT)]) == []


@pytest.mark.unit
def test_capacity_holds_after_a_three_move_chain():
    roster = full_lineup({5: player(5, C, frozenset({C, UT, BE})), 13: player(13, BE, frozenset({C, BE}))})
    chain = [Move(13, BE, C), Move(5, C, UT), Move(8, UT, BE)]
    assert validate_moves(roster, SLOT_COUNTS, chain) == []
    broken = [Move(13, BE, C), Move(5, C, UT)]  # nobody leaves UT: 4 in UT
    assert codes(validate_moves(roster, SLOT_COUNTS, broken)) == ["CAPACITY"]


# ---- plan_ir ---------------------------------------------------------------------

# ESPN lists slot 13 for everyone; the fixture sets above leave it out so the
# eligibility rule is explicit in every test that needs it.
IR_GUARD = GUARD | {IR}
IR_BIG = BIG | {IR}


def without(roster, pid):
    return [p for p in roster if p.player_id != pid]


# ---- IR wins over a start ------------------------------------------------------------
# An OUT bench player with a game is tier B, so the fill would start him over a starter with no
# game; when IR has an open seat he goes there instead, and only with IR full does the fill start him.
