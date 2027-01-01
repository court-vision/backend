"""One player's roster % (GET /v1/players/{id}/ownership) over a real database: today's reading, its change over
`days`, and every reading of the season beside them, from one query."""

from datetime import date, datetime

import pytest
from freezegun import freeze_time

from core.settings import settings
from cv_core.db.models.nba.player_ownership import PlayerOwnership
from cv_core.db.models.nba.players import Player
from db.base import db
from services.nba.ownership_service import OwnershipService

pytestmark = pytest.mark.integration

OPENING = date(2026, 10, 20)        # cv-core's calendar for 2026-27
HIM, ANOTHER = 1, 2

ownership = OwnershipService.get_player_ownership.__wrapped__       # the sync body, without the run_db boundary


@pytest.fixture(autouse=True)
def players(integration_db, monkeypatch):
    monkeypatch.setattr(settings, "nba_season", "2026-27", raising=False)
    for pid in (HIM, ANOTHER):
        Player.create(id=pid, name=f"P{pid}", name_normalized=f"p{pid}", espn_id=9000 + pid,
                      created_at=datetime(2026, 9, 1), updated_at=datetime(2026, 9, 1))


def store(readings: dict[date, float], player_id: int = HIM) -> None:
    for day, pct in readings.items():
        PlayerOwnership.create(player=player_id, snapshot_date=day, rost_pct=pct)


def old_fields(data) -> tuple:
    return data.current_ownership, data.prev_ownership, data.change, data.snapshot_date


@freeze_time("2026-12-20T17:00:00Z")
def test_the_history_is_this_seasons_oldest_first_and_rounded():
    store({     # stored out of order, as a filled gap is
        date(2026, 12, 19): 61.2499,
        date(2026, 4, 1): 88.0,         # last season
        date(2026, 10, 19): 15.0,       # the day before opening night
        date(2026, 11, 3): 33.3333,
        OPENING: 20.05,
    })
    store({date(2026, 12, 18): 99.0}, ANOTHER)

    data = ownership(HIM).data

    assert [(r.day, r.pct) for r in data.history] == [
        (OPENING, 20.1), (date(2026, 11, 3), 33.3), (date(2026, 12, 19), 61.2)]


@freeze_time("2026-12-20T17:00:00Z")
@pytest.mark.parametrize("days,expected", [
    (1, (61.2, None, None, "2026-12-19")),          # one reading in the window: nothing to compare with
    (14, (61.2, 40.0, 21.2, "2026-12-19")),         # the window's first day is in it
    (30, (61.2, 30.0, 31.2, "2026-12-19")),
])
def test_days_moves_the_change_and_not_the_history(days, expected):
    store({date(2026, 11, 25): 30.0, date(2026, 12, 5): 35.0, date(2026, 12, 6): 40.0, date(2026, 12, 19): 61.2})

    data = ownership(HIM, days=days).data

    assert old_fields(data) == expected
    assert [r.pct for r in data.history] == [30.0, 35.0, 40.0, 61.2]


@freeze_time("2026-10-25T17:00:00Z")
def test_early_in_the_season_the_change_still_reaches_before_opening_night():
    store({date(2026, 10, 12): 10.0, OPENING: 20.0, date(2026, 10, 24): 25.0})

    data = ownership(HIM, days=14).data

    assert old_fields(data) == (25.0, 10.0, 15.0, "2026-10-24")
    assert [r.day for r in data.history] == [OPENING, date(2026, 10, 24)]


@freeze_time("2026-10-10T17:00:00Z")
def test_before_opening_night_there_is_a_change_and_no_history():
    store({date(2026, 10, 1): 10.0, date(2026, 10, 9): 12.0})

    data = ownership(HIM).data

    assert old_fields(data) == (12.0, 10.0, 2.0, "2026-10-09")
    assert data.history == []


@freeze_time("2026-12-20T17:00:00Z")
def test_no_reading_in_the_window_is_no_data_as_before():
    store({date(2026, 11, 3): 33.0})

    assert ownership(HIM, days=14).data is None
    assert ownership(ANOTHER).data is None


@freeze_time("2026-12-20T17:00:00Z")
def test_it_is_one_query(monkeypatch):
    store({OPENING: 20.0, date(2026, 12, 19): 61.2})
    statements, real = [], db.execute_sql

    def counting(sql, *args, **kwargs):
        statements.append(sql)
        return real(sql, *args, **kwargs)

    monkeypatch.setattr(db, "execute_sql", counting)
    assert len(ownership(HIM).data.history) == 2

    assert len([s for s in statements if "player_ownership" in s]) == len(statements) == 1
