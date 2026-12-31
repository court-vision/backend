"""Where a game's margin line ends (`ends_at_the_buzzer`): at the final, not when the live pipeline stops reading.

After a game goes final the live pipeline reads its box score until it settles (15 minutes by
default), and every read is a snapshot. Drawn by capture time, those reads were a quarter hour
of flat line at the end of every margin chart (LAC at SAS, 2026-12-13). Nothing here touches the
database: the snapshots are handed in. The query around it is tests/integration/test_game_detail.py.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from schemas.teams import GameScoreSnapshot
from services.nba.game_detail_service import ends_at_the_buzzer

pytestmark = pytest.mark.unit

TIP = datetime(2026, 12, 14, 0, 11)


def snap(minute: float, home: int, away: int, status: int = 2, clock: str = "PT05M00.00S") -> GameScoreSnapshot:
    return GameScoreSnapshot(
        captured_at=(TIP + timedelta(minutes=minute)).isoformat(),
        period=5, game_clock=clock, home_score=home, away_score=away, game_status=status,
    )


def shape(rows: list[GameScoreSnapshot]) -> list[tuple[float, int, int, int]]:
    return [((datetime.fromisoformat(r.captured_at) - TIP).total_seconds() / 60, r.home_score, r.away_score, r.game_status)
            for r in rows]


def test_the_reads_while_a_final_game_settles_are_left_off():
    rows = [
        snap(149.5, 111, 106, clock="PT00M45.40S"),
        snap(155.8, 111, 106, clock="PT00M00.00S"),
        snap(155.9, 111, 106, status=3, clock="PT00M00.00S"),   # went final
        *(snap(156 + m, 111, 106, status=3, clock="PT00M00.00S") for m in range(15)),
    ]

    assert shape(ends_at_the_buzzer(rows)) == [(149.5, 111, 106, 2), (155.8, 111, 106, 2), (155.9, 111, 106, 3)]


def test_a_game_still_on_is_left_whole():
    rows = [snap(0, 0, 3), snap(1, 2, 3), snap(2, 2, 3)]

    assert ends_at_the_buzzer(rows) == rows
    assert ends_at_the_buzzer([]) == []


def test_a_final_taken_back_after_a_review_ends_at_the_second_final():
    rows = [
        snap(10, 100, 99),
        snap(11, 100, 99, status=3),     # final, then a buzzer review puts time back
        snap(12, 100, 99),
        snap(13, 100, 101),
        snap(14, 100, 101, status=3),    # the real final
        snap(15, 100, 101, status=3),
        snap(29, 100, 101, status=3),
    ]

    assert shape(ends_at_the_buzzer(rows)) == [
        (10, 100, 99, 2), (11, 100, 99, 3), (12, 100, 99, 2), (13, 100, 101, 2), (14, 100, 101, 3),
    ]


def test_a_score_corrected_while_the_game_settles_is_the_score_at_the_buzzer():
    rows = [snap(0, 98, 97), snap(1, 98, 97, status=3), snap(5, 98, 97, status=3), snap(9, 98, 96, status=3)]

    assert shape(ends_at_the_buzzer(rows)) == [(0, 98, 97, 2), (1, 98, 96, 3)]
