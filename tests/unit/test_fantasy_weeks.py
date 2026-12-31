"""
The fantasy calendar's weeks as their readers pass them on (services/scoring/fantasy_weeks.py): a week is
its days, and a day is the set of NBA teams with a game.
"""

import pytest

from services.scoring.fantasy_weeks import NON_STARTING_SLOTS, SampleWeek, week_from_calendar

pytestmark = pytest.mark.unit


def test_week_from_calendar_reads_only_the_days_inside_the_span():
    week = week_from_calendar(
        3, 3, {"DEN": {"0": True, "2": True, "5": True}, "BOS": {"1": True}, "LAL": {}}
    )
    assert week.number == 3
    assert week.days == (frozenset({"DEN"}), frozenset({"BOS"}), frozenset({"DEN"}))
    # Integer day keys are tolerated; an idle team is simply absent.
    assert week_from_calendar(1, 2, {"DEN": {0: True}}).days == (frozenset({"DEN"}), frozenset())


def test_a_week_with_no_games_keeps_its_days():
    assert week_from_calendar("4", "2", {}) == SampleWeek(number=4, days=(frozenset(), frozenset()))
    assert week_from_calendar(4, 2, None).days == (frozenset(), frozenset())
    # a day marked false is no game
    assert week_from_calendar(4, 1, {"DEN": {"0": False}}).days == (frozenset(),)


def test_the_slots_nobody_starts_in():
    assert NON_STARTING_SLOTS == {"BE", "IR", "Rookie", ""}
