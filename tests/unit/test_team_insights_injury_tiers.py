"""
Team insights sorts a roster's injury statuses with the same out set the lineup
planner reads (cv-core's `OUT_STATUSES`).

Its own copy left INJURY_RESERVE out, so a player ESPN had on injured reserve
showed as healthy here while the planner, the overview and data-platform all
counted him out.
"""

import pytest

from services.lineup_planner import OUT_STATUSES
from services.team_insights_service import _classify_injury

pytestmark = pytest.mark.unit


def test_injury_reserve_is_out():
    assert _classify_injury("INJURY_RESERVE") == "out"


@pytest.mark.parametrize("status", sorted(OUT_STATUSES))
def test_every_status_the_planner_counts_out_is_out_here(status):
    assert _classify_injury(status) == "out"
    assert _classify_injury(status.lower()) == "out"


@pytest.mark.parametrize("status, tier", [
    ("DAY_TO_DAY", "day_to_day"),
    ("DTD", "day_to_day"),
    ("GTD", "game_time_decision"),
    ("QUESTIONABLE", "game_time_decision"),
    ("DOUBTFUL", "game_time_decision"),
    ("ACTIVE", "healthy"),
    ("PROBABLE", "healthy"),
    (None, "healthy"),
    ("", "healthy"),
])
def test_the_other_tiers_are_unchanged(status, tier):
    assert _classify_injury(status) == tier
