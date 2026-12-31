"""Players out now, on the days of a later week (`availability_service.returns`)."""

from datetime import date

import pytest

from cv_core.db.models.nba.availability import AvailabilityReport, OnEspnList

from services.nba import availability_service as svc

pytestmark = pytest.mark.unit

TODAY, MON, WED = date(2026, 12, 28), date(2027, 1, 4), date(2027, 1, 6)
DAYS = ["2027-01-04", "2027-01-05", "2027-01-06"]


@pytest.fixture(autouse=True)
def espn_list(monkeypatch):
    days = {
        1: date(2027, 1, 5),          # back during the week
        2: date(2026, 12, 30),        # back before it
        3: date(2027, 1, 7),          # back after it
        4: None,                      # nobody says when
        5: date(2026, 12, 27),        # due back yesterday, and still out
    }
    monkeypatch.setattr(AvailabilityReport, "espn_list",
                        lambda today, ids: {pid: OnEspnList("out", "Knee", back) for pid, back in days.items()})


def said(pid):
    return [(v.game_date, v.verdict) for v in svc.returns([pid], MON, WED, TODAY)]


def test_a_player_is_day_to_day_from_the_day_he_is_due_back():
    assert said(1) == [(d, "day_to_day") for d in DAYS[1:]]
    assert said(2) == [(d, "day_to_day") for d in DAYS]
    first = svc.returns([1], MON, WED, TODAY)[0]
    assert (first.decided_by, first.reason, first.expected_return) == ("espn_injuries", "Knee", "2027-01-05")


def test_a_player_due_back_after_the_week_is_left_out():
    assert said(3) == []


def test_a_player_nobody_has_a_day_for_is_questionable_all_week():
    assert said(4) == said(5) == said(6) == [(d, "questionable") for d in DAYS]    # 6 isn't on the list
    dated, unlisted = (svc.returns([pid], MON, WED, TODAY)[0] for pid in (5, 6))
    assert (dated.decided_by, dated.reason, dated.expected_return) == (None, "Knee, no return date yet", None)
    assert unlisted.reason == "no return date yet"


def test_nobody_asked_about_has_nothing_said():
    assert svc.returns([], MON, WED, TODAY) == []
