"""
LineupReadService.read for a requested ESPN day: what it asks ESPN for, which
period it treats as today, and the bounds it enforces. Also a read without our
values (`with_values=False`) and `add_values`, which completes such a board.

The payloads follow a 2026-10-05 probe of a public league (426893737): with
`scoringPeriodId=N` ESPN echoes N as the top-level `scoringPeriodId`, keeps
`status.latestScoringPeriod` on today, and answers 200 for any N (an empty
roster for 0 or less, the last roster for days past `finalScoringPeriod`).
"""

import asyncio
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace

import pytest
import pytz

from cv_core.errors import BadRequestError
from schemas.common import FantasyProvider, LeagueInfo
from cv_core import schedule_service
from services.leagues.providers import identity
from services.sports import BASKETBALL
from services.leagues import lineup_read_service as svc
from services.numbers import stream_rank
from services.numbers.stream_rank import PlayerPrices, RosterPrices
from cv_core.espn_vocab import PRO_TEAM_MAP, TEAM_ABBREV_CORRECTIONS
from tests.conftest import espn_roster_filter

SWID = "{ABCDEF01-2345-6789-ABCD-EF0123456789}"
LEAGUE = LeagueInfo(provider=FantasyProvider.ESPN, league_id=1, team_name="Lvl. 3 Goblins", year=2027,
                    espn_s2="x", swid=SWID, espn_team_id=4)
OPENING = date(2026, 10, 20)
TODAY = 12                                                  # 2026-10-31
FINAL = 167
NOW = pytz.timezone("US/Eastern").localize(datetime(2026, 10, 31, 20, 0))
DEN = TEAM_ABBREV_CORRECTIONS.get(PRO_TEAM_MAP[7], PRO_TEAM_MAP[7])


def _day(period):
    return OPENING + timedelta(days=period - 1)


def _payload(requested, *, latest=TODAY, final=FINAL):
    entries = [{
        "playerId": 1, "lineupSlotId": 12, "injuryStatus": "ACTIVE",
        "playerPoolEntry": {"id": 1, "lineupLocked": False, "onTeamId": 4,
                            "player": {"id": 1, "fullName": "Player 1", "proTeamId": 7,
                                       "eligibleSlots": [0, 5, 11, 12], "injured": False,
                                       "injuryStatus": "ACTIVE", "defaultPositionId": 1}},
    }]
    status = {"firstScoringPeriod": 1}
    if final is not None:
        status["finalScoringPeriod"] = final
    if latest is not None:
        status["latestScoringPeriod"] = latest
    return {
        "scoringPeriodId": requested or latest,
        "status": status,
        "teams": [{"id": 4, "name": "Lvl. 3 Goblins", "owners": [SWID], "roster": {"entries": entries}}],
        "settings": {"rosterSettings": {"lineupSlotCounts": {"0": 1, "11": 1, "12": 1},
                                        "lineupLocktimeType": "INDIVIDUAL_GAME"}},
    }


async def no_prices(league_info, espn_ids, **kwargs):
    return RosterPrices("fpts", {}, {})


@pytest.fixture
def espn(monkeypatch):
    h = SimpleNamespace(calls=[], roster_for=[], latest=TODAY, final=FINAL)

    async def fake_fetch(league_info, views, *, expect_key="teams", scoring_period_id=None, roster_for=None):
        h.calls.append(scoring_period_id)
        h.roster_for.append(roster_for)
        return espn_roster_filter(_payload(scoring_period_id, latest=h.latest, final=h.final), roster_for)

    async def direct_run_db(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    # A 7 PM DEN game on every day: tonight's has tipped (it is 8 PM), later ones have not.
    game = SimpleNamespace(home_team_id=DEN, away_team_id="LAL", start_time_et=time(19, 0))
    monkeypatch.setattr(svc.EspnService, "fetch_league", staticmethod(fake_fetch))
    monkeypatch.setattr(svc, "run_db", direct_run_db)
    monkeypatch.setattr(BASKETBALL, "games_on", lambda nba_date: [game])
    monkeypatch.setattr(stream_rank, "roster_prices", no_prices)
    monkeypatch.setattr(schedule_service, "get_nba_today", lambda: _day(TODAY))
    monkeypatch.setattr(schedule_service, "season_day", lambda d=None, season=None: (d - OPENING).days + 1)
    monkeypatch.setattr(schedule_service, "date_for_espn_scoring_period", lambda p, season=None: _day(p))
    monkeypatch.setattr(svc.settings, "roster_writes_enabled", True)
    return h


def read(period=None):
    return asyncio.run(svc.LineupReadService.read(1, LEAGUE, now=NOW, scoring_period_id=period))


@pytest.mark.unit
def test_todays_read_asks_espn_for_no_period_and_is_writable(espn):
    state = read()
    assert espn.calls == [None]
    assert (state.scoring_period_id, state.current_scoring_period_id, state.final_scoring_period_id) == (TODAY, TODAY, FINAL)
    assert state.nba_date == "2026-10-31" and state.scoring_period_source == "provider"
    assert state.can_write is True and state.write_blocked_reason is None and state.future is False
    assert state.players[0].game_started is True and state.players[0].locked is True


@pytest.mark.unit
def test_a_board_comes_from_our_copy_when_the_caller_has_read_it(espn):
    """And are the ones ESPN gives. A day our copy doesn't vouch for is asked of ESPN."""
    class Ours:
        payload, checked_at = _payload(None), NOW - timedelta(seconds=9)

        async def day(self, period, espn_team_id):
            assert espn_team_id == 4
            return _payload(period) if period == TODAY + 1 else None

    def board(period, league_now=None):
        return asyncio.run(svc.LineupReadService.read(1, LEAGUE, now=NOW, scoring_period_id=period, league_now=league_now))

    from_espn = [board(p) for p in (None, TODAY + 1, TODAY + 2)]
    espn.calls.clear()
    ours = [board(p, Ours()) for p in (None, TODAY + 1, TODAY + 2)]

    assert espn.calls == [TODAY + 2]
    assert [b.fetched_at for b in ours] == ["2026-10-31T19:59:51-04:00"] * 2 + ["2026-10-31T20:00:00-04:00"]
    assert [b.model_copy(update={"fetched_at": ""}) for b in ours] == [b.model_copy(update={"fetched_at": ""}) for b in from_espn]


@pytest.mark.unit
def test_a_team_whose_espn_id_is_known_reads_only_its_own_roster(espn):
    state = read()
    assert espn.roster_for == [[4]]                                 # rosterForTeamId=4 (services.leagues.espn_trim)
    assert [p.player_id for p in state.players] == [1] and state.espn_team_id == 4


@pytest.mark.unit
def test_a_team_without_a_known_id_reads_every_roster(espn):
    league = LEAGUE.model_copy(update={"espn_team_id": None})
    state = asyncio.run(svc.LineupReadService.read(1, league, now=NOW))
    assert espn.roster_for == [None] and [p.player_id for p in state.players] == [1]


@pytest.mark.unit
def test_an_id_no_longer_in_the_league_reads_the_league_again_and_finds_the_team_by_name(espn, monkeypatch):
    """ESPN leaves every roster out for an id it doesn't know (a 200), so the read asks
    again in full, and the name match finds the team as it did before the filter."""
    persisted = []
    monkeypatch.setattr(svc, "_persist_espn_team_id", lambda *args: persisted.append(args) or True)
    league = LEAGUE.model_copy(update={"espn_team_id": 9})
    state = asyncio.run(svc.LineupReadService.read(1, league, now=NOW))
    assert espn.roster_for == [[9], None] and espn.calls == [None, None]
    assert state.espn_team_id == 4 and [p.player_id for p in state.players] == [1]
    assert persisted == [(1, 4, "Lvl. 3 Goblins")]                 # the right id is learned for next time


@pytest.mark.unit
def test_a_later_day_is_read_for_that_day(espn):
    state = read(TODAY + 3)
    assert espn.calls == [TODAY + 3]
    assert (state.scoring_period_id, state.current_scoring_period_id) == (TODAY + 3, TODAY)
    assert state.nba_date == "2026-11-03"
    assert state.future is True and state.can_write is True and state.write_blocked_reason is None
    p = state.players[0]
    assert p.has_game_today and p.opponent == "vs LAL" and p.game_time_et == "19:00"
    assert p.game_started is False and p.locked is False            # 7 PM on Nov 3 has not happened
    assert state.roster_version != read().roster_version             # a different day is a different board


@pytest.mark.unit
def test_asking_for_today_by_number_is_todays_board(espn):
    asked = read(TODAY)
    plain = read()
    assert asked.future is False and asked.can_write is True
    assert asked.roster_version == plain.roster_version and asked.nba_date == plain.nba_date


@pytest.mark.unit
@pytest.mark.parametrize("period, needle", [(TODAY - 1, "has passed"), (FINAL + 1, "last day")])
def test_days_outside_today_to_the_final_day_are_400(espn, period, needle):
    with pytest.raises(BadRequestError) as exc:
        read(period)
    assert exc.value.error_code == "SCORING_PERIOD_OUT_OF_RANGE" and needle in exc.value.message


@pytest.mark.unit
def test_without_espns_last_day_only_today_can_be_asked_for(espn):
    # No upper bound to check a later day against, and ESPN would answer day 300 too.
    espn.final = None
    assert read().scoring_period_id == TODAY and read(TODAY).scoring_period_id == TODAY
    with pytest.raises(BadRequestError) as exc:
        read(TODAY + 1)
    assert exc.value.error_code == "SCORING_PERIOD_OUT_OF_RANGE" and "last day" in exc.value.message


@pytest.mark.unit
def test_without_espns_today_the_calendar_decides_never_the_echo(espn):
    # The echo says 15; trusting it would make day 15 "today" and its edits go out as ROSTER.
    espn.latest = None
    state = read(TODAY + 3)
    assert state.current_scoring_period_id == TODAY and state.scoring_period_source == "calendar"
    assert state.future is True


@pytest.mark.unit
def test_a_calendar_failure_dates_the_board_by_its_offset_from_today(espn, monkeypatch):
    real = schedule_service.date_for_espn_scoring_period

    def flaky(period, season=None):
        if period != TODAY:
            raise RuntimeError("no season bounds")
        return real(period)

    monkeypatch.setattr(schedule_service, "date_for_espn_scoring_period", flaky)
    assert read(TODAY + 2).nba_date == "2026-11-02"


def bare_read(period=None):
    return asyncio.run(svc.LineupReadService.read(1, LEAGUE, now=NOW, scoring_period_id=period, with_values=False))


@pytest.mark.unit
def test_a_read_without_values_is_the_same_board_and_add_values_completes_it(espn, monkeypatch):
    """Rust plan step 7e: every figure on a row is the pricing engine's (services/numbers/stream_rank.py),
    asked by ESPN id for the board's own day; a bare read asks for none."""
    asked = []

    async def engine(league_info, espn_ids, **kwargs):
        asked.append((list(espn_ids), kwargs["days"], kwargs["context"]))
        return RosterPrices("cat_value", {1: 203999}, {1: PlayerPrices(1.75, (1.5,))})

    monkeypatch.setattr(stream_rank, "roster_prices", engine)
    full, bare = read(TODAY + 3), bare_read(TODAY + 3)

    assert asked == [([1], [_day(TODAY + 3)], {"team_id": 1, "caller": "lineup_read"})]   # the bare read asked for none
    p = bare.players[0]
    assert (p.avg_points, p.value_kind, p.value_source, p.nba_player_id) == (0.0, "fpts", None, None)
    assert (p.live_season, p.live_night) == (None, None)
    assert bare.model_dump(exclude={"players"}) == full.model_dump(exclude={"players"})
    valued = asyncio.run(svc.LineupReadService.add_values(1, LEAGUE, bare))
    assert len(asked) == 2 and asked[1] == asked[0] and valued.model_dump() == full.model_dump()
    p = valued.players[0]
    assert (p.avg_points, p.value_kind, p.value_source, p.nba_player_id) == (1.75, "cat_value", "engine", 203999)
    assert (p.live_season, p.live_night) == (1.75, 1.5)


@pytest.mark.unit
def test_a_player_the_engine_doesn_t_price_has_no_figure(espn, monkeypatch):
    """No stored average stands in (step 7e): 0, with no source, and his NBA id still."""
    async def engine(league_info, espn_ids, **kwargs):
        return RosterPrices("fpts", {1: 1641705}, {})

    monkeypatch.setattr(stream_rank, "roster_prices", engine)
    p = read().players[0]
    assert (p.avg_points, p.value_source, p.live_season, p.live_night, p.nba_player_id) == (0.0, None, None, None, 1641705)


@pytest.mark.unit
def test_a_board_the_engine_can_t_price_is_the_board_it_was(espn, monkeypatch):
    """The prices are never a reason to fail the read: one the service can't answer leaves them off,
    the NBA ids read on their own, and the read stands. Nothing prices them in Python."""
    from services.numbers import optimizer_client

    async def cannot(league_info, espn_ids, **kwargs):
        raise optimizer_client.unavailable()

    monkeypatch.setattr(stream_rank, "roster_prices", cannot)
    monkeypatch.setattr(identity, "nba_ids_by_espn_id", lambda ids: {1: 1641705})
    full, bare = read(), bare_read()
    p = full.players[0]
    assert (p.avg_points, p.value_source, p.live_season, p.nba_player_id) == (0.0, None, None, 1641705)
    valued = asyncio.run(svc.LineupReadService.add_values(1, LEAGUE, bare))
    assert valued.model_dump() == full.model_dump()
    # a category league's board stays in category value without its prices (the planner's units)
    monkeypatch.setattr(stream_rank, "_scoring", lambda league_info, team_id: {"categories": [{"key": "pts"}]})
    assert {p.value_kind for p in read().players} == {"cat_value"}

    def down(ids):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(identity, "nba_ids_by_espn_id", down)
    assert read().players[0].nba_player_id is None
