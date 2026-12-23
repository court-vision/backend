"""The table the daily boards are stored in (nba.daily_rankings, migration 0051): the data
platform writes it each morning (the boards are valued by the features service), the backend
reads it.

Today is pinned to Nov 16, 2026, inside the 2026-27 calendar.
"""

from datetime import date
from uuid import uuid4

import pytest
from peewee import IntegrityError

from db.base import db
from cv_core.db.models.nba.daily_rankings import (
    BOARD_CATEGORIES,
    BOARD_POINTS,
    SOURCE_CV,
    SOURCE_ESPN,
    DailyRanking,
)
from cv_core.db.models.nba.players import Player

pytestmark = pytest.mark.integration

TODAY = date(2026, 11, 16)
STAR, HURT, NEW = 920_001, 920_002, 920_003
MODEL = "blend-1"


@pytest.fixture
def season(integration_db):
    for pid, name in ((STAR, "Steady Star"), (HURT, "Hurt Today"), (NEW, "New Face")):
        Player.create(id=pid, espn_id=pid - 900_000, name=name, name_normalized=name.lower(), position="G")


def test_a_days_boards_are_stored_replaced_and_read_back(season):
    run_id = uuid4()
    # A morning's two boards as the data platform stores them
    boards = {
        BOARD_POINTS: [(STAR, 1, 51.0, 10, "baseline"), (NEW, 2, 20.0, 12, "season"), (HURT, 3, 18.0, 0, "baseline")],
        BOARD_CATEGORIES: [(STAR, 1, 4.2, 10, "baseline"), (HURT, 2, 1.1, 0, "baseline"), (NEW, 3, 0.4, 12, "season")],
    }

    def rows(board):
        return [{"player_id": pid, "rank": rank, "value": value, "score": value, "games": 60.0,
                 "season_gp": gp, "injury_status": "OUT" if pid == HURT else None, "line_source": source,
                 "model": MODEL}
                for pid, rank, value, gp, source in boards[board]]

    with db.atomic():
        for board in (BOARD_POINTS, BOARD_CATEGORIES):
            assert DailyRanking.replace_day(TODAY, "2026-27", SOURCE_CV, board, rows(board), run_id) == 3
        # ESPN ranks two of them, and has no value to give
        DailyRanking.replace_day(TODAY, "2026-27", SOURCE_ESPN, BOARD_POINTS,
                                 [{"player_id": HURT, "rank": 1, "value": 55}, {"player_id": STAR, "rank": 2}])

    assert DailyRanking.stored(TODAY, SOURCE_CV) == 6 and DailyRanking.stored(TODAY, SOURCE_ESPN) == 2
    assert DailyRanking.stored(date(2026, 11, 15), SOURCE_CV) == 0
    points = DailyRanking.ranks_on(TODAY, SOURCE_CV, BOARD_POINTS)
    assert points == {STAR: 1, NEW: 2, HURT: 3}
    assert DailyRanking.ranks_on(TODAY, SOURCE_ESPN, BOARD_POINTS) == {HURT: 1, STAR: 2}
    assert DailyRanking.ranks_on(TODAY, SOURCE_ESPN, BOARD_CATEGORIES) == {}

    star = DailyRanking.get((DailyRanking.as_of_date == TODAY) & (DailyRanking.source == SOURCE_CV)
                            & (DailyRanking.board == BOARD_POINTS) & (DailyRanking.player == STAR))
    assert (star.rank, float(star.value), star.season_gp, star.line_source) == (1, 51.0, 10, "baseline")
    assert star.model == MODEL and star.pipeline_run_id == run_id and star.season == "2026-27"
    hurt = DailyRanking.get((DailyRanking.as_of_date == TODAY) & (DailyRanking.source == SOURCE_ESPN)
                            & (DailyRanking.player == HURT))
    assert float(hurt.value) == 55.0 and hurt.score is None and hurt.games is None and hurt.model is None

    # A rerun replaces the day's board whole: a player who left it is gone, not left behind
    with db.atomic():
        DailyRanking.replace_day(TODAY, "2026-27", SOURCE_CV, BOARD_POINTS,
                                 [{"player_id": NEW, "rank": 1, "value": 20.0}])
    assert DailyRanking.ranks_on(TODAY, SOURCE_CV, BOARD_POINTS) == {NEW: 1}
    assert DailyRanking.stored(TODAY, SOURCE_CV) == 4

    # Yesterday's board is its own; the newest day is found per source, and before a day
    with db.atomic():
        DailyRanking.replace_day(date(2026, 11, 15), "2026-27", SOURCE_CV, BOARD_POINTS,
                                 [{"player_id": STAR, "rank": 1}])
    assert DailyRanking.latest_date(SOURCE_CV) == TODAY
    assert DailyRanking.latest_date(SOURCE_CV, season="2026-27", before=TODAY) == date(2026, 11, 15)
    assert DailyRanking.latest_date(SOURCE_ESPN, before=TODAY) is None
    assert DailyRanking.latest_date("analyst") is None


def test_one_row_per_player_per_board_per_source_per_day(season):
    DailyRanking.create(as_of_date=TODAY, season="2026-27", source=SOURCE_CV, board=BOARD_POINTS,
                        player=STAR, rank=1)
    with pytest.raises(IntegrityError), db.atomic():
        DailyRanking.create(as_of_date=TODAY, season="2026-27", source=SOURCE_CV, board=BOARD_POINTS,
                            player=STAR, rank=2)
    with pytest.raises(IntegrityError), db.atomic():
        DailyRanking.create(as_of_date=TODAY, season="2026-27", source=SOURCE_CV, board="roto",
                            player=STAR, rank=1)
    with pytest.raises(IntegrityError), db.atomic():
        DailyRanking.create(as_of_date=TODAY, season="2026-27", source=SOURCE_CV, board=BOARD_CATEGORIES,
                            player=STAR, rank=0)
    # The same player on the other board, and under ESPN, are different rows
    DailyRanking.create(as_of_date=TODAY, season="2026-27", source=SOURCE_CV, board=BOARD_CATEGORIES,
                        player=STAR, rank=4)
    DailyRanking.create(as_of_date=TODAY, season="2026-27", source=SOURCE_ESPN, board=BOARD_POINTS,
                        player=STAR, rank=9)
    assert DailyRanking.stored(TODAY, SOURCE_CV) == 2
