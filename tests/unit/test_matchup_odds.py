"""
How much a matchup's week is still in play, read off its win chance (services/numbers/matchup_odds.py): the
Home desk's colour and order.
"""

import pytest

from services.numbers import matchup_odds as odds

pytestmark = pytest.mark.unit


def test_closeness_peaks_at_a_coin_flip_and_a_settled_week_is_decided():
    assert odds.closeness(0.5) == 1.0 and odds.closeness(0.0) == odds.closeness(1.0) == 0.0
    assert odds.closeness(0.75) == odds.closeness(0.25) == 0.5
    assert odds.closeness(None) == 0.5                                 # unknown: half in play
    assert odds.decided(0.98) and odds.decided(0.02) and odds.decided(1.0)
    assert not odds.decided(0.9) and not odds.decided(0.5) and not odds.decided(None)
