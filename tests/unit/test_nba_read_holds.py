"""The per-process holds on pipeline-owned reads: the latest rolling snapshot date
(a minute) and the ESPN id -> NBA id map (five minutes, found ids only)."""

from datetime import date
from types import SimpleNamespace

import pytest

from cv_core.db.models.nba import player_rolling_stats as rolling_module
from cv_core.db.models.nba.player_rolling_stats import PlayerRollingStats
from cv_core import schedule_service
from services.leagues.providers import identity


class Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now


class LatestDateQuery:
    """`select(...).where(...).order_by(...).limit(1).scalar()`, counting the reads."""

    def __init__(self, answer):
        self.answer = answer
        self.reads = 0

    def where(self, *_):
        return self

    def order_by(self, *_):
        return self

    def limit(self, _):
        return self

    def scalar(self):
        self.reads += 1
        return self.answer


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(rolling_module, "time", clock)
    monkeypatch.setattr(identity, "time", clock)
    return clock


@pytest.fixture
def latest(monkeypatch):
    query = LatestDateQuery(date(2026, 11, 28))
    monkeypatch.setattr(PlayerRollingStats, "select", classmethod(lambda cls, *_: query))
    return query


@pytest.mark.unit
def test_the_latest_date_is_read_once_a_minute_per_window(clock, latest):
    assert PlayerRollingStats._latest_as_of(7) == date(2026, 11, 28)
    assert PlayerRollingStats._latest_as_of(7) == date(2026, 11, 28)
    assert latest.reads == 1

    assert PlayerRollingStats._latest_as_of(14) == date(2026, 11, 28)   # its own window
    assert latest.reads == 2

    latest.answer = date(2026, 11, 29)        # tonight's snapshot lands
    clock.now += 59
    assert PlayerRollingStats._latest_as_of(7) == date(2026, 11, 28)
    clock.now += 1
    assert PlayerRollingStats._latest_as_of(7) == date(2026, 11, 29)
    assert latest.reads == 3


@pytest.mark.unit
def test_no_snapshot_is_held_like_a_date(clock, latest):
    latest.answer = None
    assert PlayerRollingStats._latest_as_of(30) is None
    assert PlayerRollingStats._latest_as_of(30) is None
    assert latest.reads == 1


@pytest.mark.unit
def test_clearing_the_hold_reads_again(clock, latest):
    PlayerRollingStats._latest_as_of(7)
    rolling_module.clear_latest_date_hold()
    PlayerRollingStats._latest_as_of(7)
    assert latest.reads == 2


class PlayerTable:
    """`PlayerModel.select(id, espn_id).where(espn_id.in_(ids))` over a dict, recording each ask."""

    def __init__(self, rows: dict[int, int]):
        self.rows = rows
        self.asked: list[list[int]] = []

    def select(self, *_):
        return self

    def where(self, expr):
        ids = list(expr.rhs)
        self.asked.append(ids)
        return [SimpleNamespace(espn_id=e, id=self.rows[e]) for e in ids if e in self.rows]


@pytest.fixture
def players(monkeypatch):
    table = PlayerTable({101: 1, 102: 2, 103: 3})
    monkeypatch.setattr(identity.PlayerModel, "select", table.select)
    return table


@pytest.mark.unit
def test_found_ids_are_kept_and_only_the_rest_are_asked(clock, players):
    assert identity.nba_ids_by_espn_id([101, 102]) == {101: 1, 102: 2}
    assert identity.nba_ids_by_espn_id([101, 102, 103]) == {101: 1, 102: 2, 103: 3}
    assert identity.nba_ids_by_espn_id([103, 101]) == {101: 1, 103: 3}
    assert players.asked == [[101, 102], [103]]


@pytest.mark.unit
def test_an_unlinked_id_is_asked_every_time(clock, players):
    assert identity.nba_ids_by_espn_id([101, 999]) == {101: 1}
    assert identity.nba_ids_by_espn_id([101, 999]) == {101: 1}
    players.rows[999] = 9                        # data-platform links the player
    assert identity.nba_ids_by_espn_id([101, 999]) == {101: 1, 999: 9}
    assert players.asked == [[101, 999], [999], [999]]


@pytest.mark.unit
def test_the_map_is_read_again_after_five_minutes(clock, players):
    identity.nba_ids_by_espn_id([101])
    players.rows[101] = 11                       # relinked to another nba.players row
    clock.now += identity.ESPN_ID_MEMO_SECONDS - 1
    assert identity.nba_ids_by_espn_id([101]) == {101: 1}
    clock.now += 1
    assert identity.nba_ids_by_espn_id([101]) == {101: 11}
    assert players.asked == [[101], [101]]


@pytest.mark.unit
def test_a_full_memo_starts_over(clock, players, monkeypatch):
    monkeypatch.setattr(identity, "ESPN_ID_MEMO_MAX", 2)
    identity.nba_ids_by_espn_id([101, 102])
    identity.nba_ids_by_espn_id([101])         # full: cleared, read again
    assert players.asked == [[101, 102], [101]]


@pytest.mark.unit
def test_no_ids_asks_nothing(clock, players):
    assert identity.nba_ids_by_espn_id([]) == {}
    assert players.asked == []


@pytest.mark.unit
def test_calendar_dates_parse_once():
    schedule_service._parse_date.cache_clear()
    first = schedule_service._parse_date("11/29/2026")
    assert first == date(2026, 11, 29)
    assert schedule_service._parse_date("11/29/2026") is first
    assert schedule_service._parse_date.cache_info().hits == 1
