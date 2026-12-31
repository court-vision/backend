"""The recap's facts the backend keeps: whose board grades the seats.

The arithmetic (pick pricing, seat grades, projected standings) is the features service's since
Rust plan step 5d; its own suite checks it (`fantasy/tests/recap.rs` and the unit tests of
`fantasy/src/recap.rs` in the features repo).
"""

from types import SimpleNamespace
from typing import get_args

import pytest

from schemas.draft import GradeBasisReason
from services.drafts.draft_recap import RecapPick, grade_basis_for

pytestmark = pytest.mark.unit


def test_grade_basis_follows_the_room_and_falls_back_when_nothing_is_priced():
    espn = SimpleNamespace(provider="espn")
    yahoo = SimpleNamespace(provider="yahoo")
    unpriced = {1: {"overall_rank": 1, "auction_value": None}, 2: {"overall_rank": 2, "auction_value": None}}
    priced = {1: {"overall_rank": 1, "auction_value": 0.0}, 2: {"overall_rank": 2, "auction_value": None}}

    assert grade_basis_for(espn, None, priced, "standard") == ("espn", "espn_league")
    assert grade_basis_for(espn, None, unpriced, "standard") == ("cv", "no_auction_values")
    assert grade_basis_for(espn, None, unpriced, "standard", draft_type="auction") == ("cv", "no_auction_values")
    assert grade_basis_for(espn, None, {}, "standard") == ("cv", "no_market_snapshot")
    assert grade_basis_for(None, None, priced, "standard") == ("espn", "league_less_room")
    assert grade_basis_for(yahoo, None, priced, "standard") == ("cv", "provider_not_espn")
    assert grade_basis_for(yahoo, 42, priced, "standard") == ("espn", "linked_espn_draft")


def test_every_reason_a_basis_gives_is_one_the_response_names():
    espn, yahoo = SimpleNamespace(provider="espn"), SimpleNamespace(provider="yahoo")
    priced = {1: {"overall_rank": 1, "auction_value": 12.0}}
    reasons = {grade_basis_for(league, linked, market, "standard")[1]
               for league in (espn, yahoo, None) for linked in (None, 42) for market in (priced, {})}
    assert reasons <= set(get_args(GradeBasisReason))


def test_a_pick_as_recorded_needs_only_its_number():
    pick = RecapPick(overall_pick=3)
    assert (pick.slot, pick.player_id, pick.by_me, pick.source, pick.bid) == (None, None, False, "manual", None)
