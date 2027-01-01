"""The INIT decoder and its derived views, against two fixture payloads."""

from pathlib import Path

import pytest

from cv_core.sports import MLB, NBA, NFL
from utils.espn_draft_init import (
    decode_init,
    draft_type_of,
    espn_front,
    made_picks,
    my_slot_of,
    pick_order_of,
    position_limits_of,
    rounds_of,
    sport_of_draft,
    strip_init_prefix,
    team_count,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def _decode(name: str) -> dict:
    return decode_init(strip_init_prefix((FIXTURES / name).read_text()))


@pytest.fixture
def roomopen() -> dict:
    return _decode("espn_draft_init_roomopen.b64")


@pytest.fixture
def inprogress() -> dict:
    return _decode("espn_draft_init_inprogress_45picks.b64")


@pytest.mark.unit
def test_both_fixtures_decode_byte_exact(roomopen, inprogress):
    for d in (roomopen, inprogress):
        assert d["_bytes_consumed"] == d["_bytes_total"]


@pytest.mark.unit
def test_room_open_header(roomopen):
    assert (roomopen["leagueId"], roomopen["teamId"]) == (35392660, 5)
    assert team_count(roomopen) == 8
    assert len(pick_order_of(roomopen)) == 8
    assert pick_order_of(roomopen) == [1, 2, 3, 4, 5, 6, 7, 8]
    assert my_slot_of(roomopen) == 5
    assert rounds_of(roomopen) == 13
    assert draft_type_of(roomopen) == "snake"
    assert made_picks(roomopen) == []
    assert espn_front(roomopen) == 1
    assert position_limits_of(roomopen) == {"C": 4}


@pytest.mark.unit
def test_in_progress_header_and_picks(inprogress):
    assert (inprogress["leagueId"], inprogress["teamId"]) == (588175580, 4)
    assert my_slot_of(inprogress) == 4
    assert rounds_of(inprogress) == 13
    made = made_picks(inprogress)
    assert len(made) == 45
    assert espn_front(inprogress) == 46
    first = made[0]
    assert (first["pickNumber"], first["teamId"], first["playerId"], first["slotId"]) == (1, 1, 3112335, 5)
    assert first["isKeeper"] is False
    # by_me is derived downstream from teamId == the connecting team (4).
    assert any(p["teamId"] == 4 for p in made)


@pytest.mark.unit
def test_strip_prefix_tolerates_the_init_token():
    assert strip_init_prefix("INIT AAAA==") == "AAAA=="
    assert strip_init_prefix("  AAAA==  ") == "AAAA=="


@pytest.mark.unit
def test_garbage_and_truncation_raise():
    with pytest.raises(ValueError):
        decode_init("bm90IGEgZHJhZnQgcGF5bG9hZA==")  # valid base64, wrong bytes: no presence flag
    with pytest.raises(EOFError):
        decode_init("AAAAAQ==")  # truncated after the presence flag


@pytest.mark.unit
def test_int32_decodes_the_signed_boundary():
    from utils.espn_draft_init import Reader

    assert Reader(b"\x80\x00\x00\x00").int32() == -(1 << 31)   # INT32_MIN, inclusive boundary
    assert Reader(b"\x7f\xff\xff\xff").int32() == (1 << 31) - 1
    assert Reader(b"\xff\xff\xff\xff").int32() == -1            # the "unset" sentinel


@pytest.mark.unit
def test_a_rooms_sport_is_known_by_its_bench_and_injured_list(roomopen, inprogress):
    assert sport_of_draft(roomopen) is sport_of_draft(inprogress) is NBA
    rules = roomopen["league"]["draftRules"]
    for sport in (MLB, NFL):
        rules.update(benchSlotCategoryId=sport.bench_slot_id, injurySlotCategoryId=sport.ir_slot_id)
        assert sport_of_draft(roomopen) is sport
    rules.update(benchSlotCategoryId=99)
    assert sport_of_draft(roomopen) is None
    assert sport_of_draft({}) is None


@pytest.mark.unit
def test_a_cap_is_by_the_sports_own_positions(roomopen):
    """ESPN's position 5 is a center in basketball and a third baseman in baseball."""
    assert position_limits_of(roomopen, MLB) == {"3B": 4}
