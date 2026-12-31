"""
The draft board in season (services/drafts/draft_in_season.py): which rooms value
in season, and the day a room drafts. The blend of this season's games, the
calendar from today and the games left are the features service's (Rust plan
step 5d; `fantasy/tests/draft.rs`).
"""

from datetime import date, datetime

import pytest

from services.drafts import draft_in_season as ins

pytestmark = pytest.mark.unit

OPENING = date(2026, 10, 20)
END = date(2027, 4, 11)
TODAY = date(2026, 11, 15)


# ---- which rooms ----

def test_a_draft_in_season_counts_from_today():
    assert ins.games_from(TODAY, OPENING, END) == TODAY
    assert ins.games_from(TODAY, OPENING, END, kind="live", started=TODAY) == TODAY
    assert ins.games_from(OPENING, OPENING, END, kind="mock", started=OPENING) == OPENING


def test_a_draft_before_opening_night_keeps_the_preseason_valuation():
    assert ins.games_from(date(2026, 10, 1), OPENING, END) is None
    # A room that drafted in October keeps October's values when it is read now
    assert ins.games_from(TODAY, OPENING, END, kind="live", started=date(2026, 10, 12)) is None
    # An import records a draft that already happened, whenever it is imported
    assert ins.games_from(TODAY, OPENING, END, kind="import", started=TODAY) is None
    # After the regular season, and with no calendar
    assert ins.games_from(date(2027, 5, 1), OPENING, END) is None
    assert ins.games_from(TODAY, None, None) is None


def test_a_recap_goes_by_the_day_the_room_was_drafted():
    drafted = date(2026, 12, 31)
    assert ins.draft_day(OPENING, END, kind="live", started=drafted) == drafted
    assert ins.draft_day(OPENING, END, kind="mock", started=OPENING) == OPENING
    # A preseason draft, an import, a room whose day nobody knows, and no calendar
    assert ins.draft_day(OPENING, END, kind="live", started=date(2026, 10, 12)) is None
    assert ins.draft_day(OPENING, END, kind="import", started=drafted) is None
    assert ins.draft_day(OPENING, END, kind="live", started=None) is None
    assert ins.draft_day(None, None, kind="live", started=drafted) is None


def test_the_day_a_room_drafts():
    made = datetime(2026, 10, 1, 12)
    # The first pick says when
    assert ins.drafted_on(datetime(2026, 11, 14, 23), made, "active", TODAY) == date(2026, 11, 14)
    # A room made in October still waiting for its first pick drafts now
    assert ins.drafted_on(None, made, "active", TODAY) == TODAY
    # A finished room that never recorded one drafted when it was made
    assert ins.drafted_on(None, made, "completed", TODAY) == date(2026, 10, 1)
    assert ins.drafted_on(None, None, "completed", TODAY) is None


def test_a_room_s_stored_utc_times_count_on_the_fantasy_day():
    # 9 PM ET on the eve of opening night is stored as 01:00 UTC on opening night
    eve = datetime(2026, 10, 20, 1)
    assert ins.fantasy_day(eve) == date(2026, 10, 19)
    assert ins.games_from(TODAY, OPENING, END, kind="live", started=ins.drafted_on(eve, None, "completed", TODAY)) is None
    # Before 3 AM ET is still the day before; from 3 AM it is the new day
    assert ins.fantasy_day(datetime(2026, 11, 15, 7, 59)) == date(2026, 11, 14)
    assert ins.fantasy_day(datetime(2026, 11, 15, 8, 0)) == date(2026, 11, 15)
    # The made-at fallback converts the same way
    assert ins.drafted_on(None, eve, "completed", TODAY) == date(2026, 10, 19)
