"""
services.numbers.stream_planner: one day's best lineup (`best_lineup`), the exact seating the stream
lanes' shapes and the bench points read. The stream planner itself runs on the features service.
"""

import pytest

from services.numbers.stream_planner import DayPlayer, best_lineup

PG, SG, G, UT = 0, 1, 5, 11


@pytest.mark.unit
def test_best_lineup_moves_a_flexible_player_to_seat_one_who_isnt():
    players = [DayPlayer(1, 50.0, frozenset({PG, UT})), DayPlayer(2, 40.0, frozenset({UT}))]
    assert best_lineup(players, {PG: 1, UT: 1}) == (90.0, frozenset({1, 2}))


@pytest.mark.unit
def test_best_lineup_leaves_the_lowest_out_and_ignores_the_bench_and_ir():
    players = [DayPlayer(i, v, frozenset({UT})) for i, v in ((1, 30), (2, 20), (3, 25))]
    assert best_lineup(players, {UT: 2, 12: 3, 13: 1}) == (55.0, frozenset({1, 3}))


@pytest.mark.unit
def test_between_equal_values_the_preferred_player_is_seated():
    players = [DayPlayer(1, 20.0, frozenset({UT})), DayPlayer(2, 20.0, frozenset({UT}))]
    assert best_lineup(players, {UT: 1}, prefer={2}) == (20.0, frozenset({2}))
