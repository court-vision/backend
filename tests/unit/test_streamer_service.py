"""find_streamers: the pool sent to the pricing engine, ET day, pre-season week 1, Yahoo name keys, and
the engine's order (an error when it can't answer)."""

import asyncio
from datetime import date

import pytest
from cv_core.transformers import normalize_name

from schemas.common import ApiStatus, FantasyProvider, LeagueInfo
from schemas.espn import PlayerResp, TeamDataResp
from schemas.streamer import StreamerMode
from services import streamer_service as ss
from services.player_value_service import ValueResult
from services.scoring.resolver import ResolvedScoring
from services.streamer_service import StreamerService
from services.espn_service import EspnService
from services.providers import identity
from services.yahoo_service import YahooService

MATCHUP = {
    "matchup_number": 3,
    "game_span": 7,
    "start_date": date(2026, 11, 2),
    "end_date": date(2026, 11, 8),
    "current_day_index": 2,
    "games": {"DEN": {"2": True, "3": True, "5": True}, "LAL": {"4": True}},
    "upcoming": False,
}
# Week 1 seen from September: the picks are for a week that has not started
UPCOMING = {
    "matchup_number": 1,
    "game_span": 6,
    "start_date": date(2026, 10, 20),
    "end_date": date(2026, 10, 25),
    "current_day_index": 0,
    "games": {"DEN": {"0": True, "1": True, "4": True}, "LAL": {"2": True}},
    "upcoming": True,
}


def _fa(pid, name, team, avg=10.0, injured=False, **extra):
    return PlayerResp(player_id=pid, name=name, avg_points=avg, team=team,
                      valid_positions=["PG"], injured=injured, injury_status=None, **extra)


class _NoRows:
    def where(self, *_):
        return []


@pytest.fixture
def stubbed(monkeypatch):
    """No DB, no calendar files: the matchup, the schedule helpers and the value lookup are stubbed."""
    state = {"value_calls": [], "values": {1: ValueResult(50.0, "rolling"), 2: ValueResult(10.0, "rolling")}}

    async def direct_run_db(operation_name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def fake_avg_points_for(scoring, *, espn_ids=None, names=None, days=14):
        state["value_calls"].append((scoring, espn_ids, names, days))
        if names is not None:
            return {normalize_name(name): ValueResult(48.5, "rolling") for name, _ in names}
        return {eid: state["values"].get(eid, ValueResult(None, None)) for eid in espn_ids}

    monkeypatch.setattr(ss, "run_db", direct_run_db)
    monkeypatch.setattr(ss, "get_streaming_matchup", lambda *a, **k: dict(MATCHUP))
    monkeypatch.setattr(ss, "get_nba_today", lambda: date(2026, 11, 4))
    monkeypatch.setattr(ss, "get_remaining_game_days", lambda team, d: [2, 3, 5] if team == "DEN" else [4])
    monkeypatch.setattr(ss, "get_remaining_games", lambda team, d: 3 if team == "DEN" else 1)
    monkeypatch.setattr(ss, "has_remaining_b2b", lambda team, d: team == "DEN")
    monkeypatch.setattr(ss, "get_b2b_game_count", lambda team, d: 2 if team == "DEN" else 0)
    monkeypatch.setattr(ss, "get_teams_with_b2b", lambda d: ["DEN"])
    monkeypatch.setattr(identity.PlayerModel, "select", classmethod(lambda cls, *a, **k: _NoRows()))
    # A points league with its own weights (no DB): the dispatcher must pass them to the value service
    monkeypatch.setattr(ss.PlayerValueService, "scoring_for",
                        staticmethod(lambda li, team_id=None: ResolvedScoring("points", None, True, {"pts": 1.0})))
    monkeypatch.setattr(ss.PlayerValueService, "avg_points_for", staticmethod(fake_avg_points_for))
    _ranked(monkeypatch, "as_sent", None, state)
    return state


def _espn_fas(monkeypatch, fas):
    async def fake_fas(li, count, league_now=None):
        return TeamDataResp(status=ApiStatus.SUCCESS, message="ok", data=fas)
    monkeypatch.setattr(EspnService, "get_free_agents", staticmethod(fake_fas))


ESPN = LeagueInfo(provider=FantasyProvider.ESPN, league_id=1, team_name="T", year=2027)


@pytest.mark.unit
def test_week_mode_sends_the_pool_with_league_values_to_the_engine(stubbed, monkeypatch):
    _espn_fas(monkeypatch, [_fa(1, "Nikola Jokić", "DEN", 55.0), _fa(2, "Role Player", "LAL", 12.0)])

    resp = asyncio.run(StreamerService.find_streamers(ESPN, fa_count=10, mode=StreamerMode.WEEK, avg_days=7))

    assert resp.status == ApiStatus.SUCCESS, resp.message
    scoring, espn_ids, _, days = stubbed["value_calls"][0]
    assert scoring.point_weights == {"pts": 1.0} and espn_ids == [1, 2] and days == 7   # league weights reach the value service
    (sent,) = stubbed["ranked"]
    by_id = {s.player_id: s for s in sent}
    assert (by_id[1].avg_points_last_n, by_id[1].games_remaining, by_id[1].has_b2b, by_id[1].b2b_game_count) == (50.0, 3, True, 2)
    assert (by_id[2].avg_points_last_n, by_id[2].games_remaining, by_id[2].has_b2b, by_id[2].b2b_game_count) == (10.0, 1, False, 0)
    assert (resp.data.start_date, resp.data.end_date, resp.data.upcoming) == (date(2026, 11, 2), date(2026, 11, 8), False)


@pytest.mark.unit
def test_daily_mode_sends_only_players_with_a_game_on_the_target_day(stubbed, monkeypatch):
    _espn_fas(monkeypatch, [_fa(1, "Nikola Jokić", "DEN", 55.0), _fa(2, "Role Player", "LAL", 12.0)])

    resp = asyncio.run(StreamerService.find_streamers(ESPN, mode=StreamerMode.DAILY, target_day=2))

    assert resp.status == ApiStatus.SUCCESS, resp.message
    assert [s.player_id for s in resp.data.streamers] == [1]   # only DEN plays on day 2
    assert [s.player_id for s in stubbed["ranked"][0]] == [1]


@pytest.mark.unit
def test_week_mode_values_from_today_never_before_the_week_starts(stubbed, monkeypatch):
    """Mid-week the schedule helpers see the ET fantasy day, not the week's start."""
    seen = []
    monkeypatch.setattr(ss, "get_remaining_game_days", lambda team, d: seen.append(d) or [2, 3, 5])
    monkeypatch.setattr(ss, "get_teams_with_b2b", lambda d: seen.append(d) or ["DEN"])
    _espn_fas(monkeypatch, [_fa(1, "Nikola Jokić", "DEN", 55.0)])

    asyncio.run(StreamerService.find_streamers(ESPN, mode=StreamerMode.WEEK))
    assert set(seen) == {date(2026, 11, 4)}


@pytest.mark.unit
def test_pre_season_picks_are_for_week_one_valued_from_opening_night(stubbed, monkeypatch):
    """Before opening night the matchup is week 1 (upcoming) and every schedule helper is asked
    about its first day, so the whole week counts — not today's date, which has no games."""
    monkeypatch.setattr(ss, "get_streaming_matchup", lambda *a, **k: dict(UPCOMING))
    monkeypatch.setattr(ss, "get_nba_today", lambda: date(2026, 9, 9))
    seen = []
    monkeypatch.setattr(ss, "get_remaining_game_days", lambda team, d: seen.append(d) or ([0, 1, 4] if team == "DEN" else [2]))
    monkeypatch.setattr(ss, "get_remaining_games", lambda team, d: seen.append(d) or (3 if team == "DEN" else 1))
    monkeypatch.setattr(ss, "has_remaining_b2b", lambda team, d: seen.append(d) or team == "DEN")
    monkeypatch.setattr(ss, "get_b2b_game_count", lambda team, d: seen.append(d) or (2 if team == "DEN" else 0))
    monkeypatch.setattr(ss, "get_teams_with_b2b", lambda d: seen.append(d) or ["DEN"])
    _espn_fas(monkeypatch, [_fa(1, "Nikola Jokić", "DEN", 55.0), _fa(2, "Role Player", "LAL", 12.0)])

    resp = asyncio.run(StreamerService.find_streamers(ESPN, mode=StreamerMode.WEEK))

    assert resp.status == ApiStatus.SUCCESS, resp.message
    assert seen and set(seen) == {date(2026, 10, 20)}          # effective_date == start_date
    d = resp.data
    assert (d.matchup_number, d.current_day_index, d.game_span) == (1, 0, 6)
    assert (d.start_date, d.end_date, d.upcoming) == (date(2026, 10, 20), date(2026, 10, 25), True)
    assert [s.player_id for s in d.streamers] == [1, 2] and d.streamers[0].games_remaining == 3


@pytest.mark.unit
def test_pre_season_daily_mode_targets_days_of_week_one(stubbed, monkeypatch):
    monkeypatch.setattr(ss, "get_streaming_matchup", lambda *a, **k: dict(UPCOMING))
    monkeypatch.setattr(ss, "get_nba_today", lambda: date(2026, 9, 9))
    seen = []
    monkeypatch.setattr(ss, "get_remaining_game_days", lambda team, d: seen.append(d) or ([0, 1, 4] if team == "DEN" else [2]))
    monkeypatch.setattr(ss, "get_remaining_games", lambda team, d: 3 if team == "DEN" else 1)
    _espn_fas(monkeypatch, [_fa(1, "Nikola Jokić", "DEN", 55.0), _fa(2, "Role Player", "LAL", 12.0)])

    resp = asyncio.run(StreamerService.find_streamers(ESPN, mode=StreamerMode.DAILY))   # defaults to day 0
    assert resp.data.target_day == 0 and [s.player_id for s in resp.data.streamers] == [1]
    assert set(seen) == {date(2026, 10, 20)}

    resp = asyncio.run(StreamerService.find_streamers(ESPN, mode=StreamerMode.DAILY, target_day=2))
    assert [s.player_id for s in resp.data.streamers] == [2] and resp.data.streamers[0].has_b2b is False
    assert date(2026, 10, 22) in seen


@pytest.mark.unit
def test_no_matchup_on_the_calendar_is_an_empty_success(stubbed, monkeypatch):
    monkeypatch.setattr(ss, "get_streaming_matchup", lambda *a, **k: None)
    called = []
    _espn_fas(monkeypatch, [])
    monkeypatch.setattr(EspnService, "get_free_agents", staticmethod(lambda *a, **k: called.append(1)))

    resp = asyncio.run(StreamerService.find_streamers(ESPN))
    assert resp.status == ApiStatus.SUCCESS and resp.data is None and called == []
    assert resp.message == "No matchup on the calendar — streaming picks return with the new season"


@pytest.mark.unit
def test_yahoo_accented_names_resolve_their_average(stubbed, monkeypatch):
    fas = [_fa(1, "Nikola Jokić", "DEN", 55.0)]

    async def fake_fas(li, count, team_id, league_now=None):
        return TeamDataResp(status=ApiStatus.SUCCESS, message="ok", data=fas)

    monkeypatch.setattr(YahooService, "get_free_agents", staticmethod(fake_fas))

    li = LeagueInfo(provider=FantasyProvider.YAHOO, league_id=1, team_name="T", year=2027, yahoo_team_key="466.l.1.t.1")
    resp = asyncio.run(StreamerService.find_streamers(li, mode=StreamerMode.WEEK, team_id=5))

    assert resp.status == ApiStatus.SUCCESS, resp.message
    assert resp.data.streamers[0].avg_points_last_n == 48.5
    _, espn_ids, names, _ = stubbed["value_calls"][0]
    assert espn_ids is None and names == [("Nikola Jokić", "DEN")]   # Yahoo values are looked up by name


# ---- the list priced and ordered by the features service (Rust plan step 4b) -------------------


def _ranked(monkeypatch, order, as_of, state=None):
    """stream_rank answers the list in `order` (ESPN ids; "as_sent" keeps the pool's order), each
    scored by his place; `state["ranked"]` hears each pool sent."""
    from services import stream_rank

    calls = []
    if state is not None:
        state["ranked"] = []

    async def fake_rank(streamers, league_info, **kwargs):
        calls.append(kwargs)
        if state is not None:
            state["ranked"].append(list(streamers))
        by_id = {s.player_id: s for s in streamers}
        ids = [s.player_id for s in streamers] if order == "as_sent" else order
        for n, pid in enumerate(ids):
            by_id[pid].streamer_score = float(100 - n)
        return stream_rank.Ranked([by_id[pid] for pid in ids], as_of)

    monkeypatch.setattr(stream_rank, "rank", fake_rank)
    return calls


@pytest.mark.unit
def test_the_service_s_order_is_the_list(stubbed, monkeypatch):
    """The role player the engine expects more of comes first, B2B or not."""
    _espn_fas(monkeypatch, [_fa(1, "Nikola Jokić", "DEN", 55.0), _fa(2, "Role Player", "LAL", 12.0)])
    calls = _ranked(monkeypatch, [2, 1], date(2026, 11, 4))

    resp = asyncio.run(StreamerService.find_streamers(ESPN, fa_count=10, mode=StreamerMode.WEEK, avg_days=7,
                                                      team_id=5))

    assert [s.player_id for s in resp.data.streamers] == [2, 1]
    assert [s.streamer_score for s in resp.data.streamers] == [100.0, 99.0]
    assert resp.data.live_as_of == date(2026, 11, 4)
    assert calls == [{"team_id": 5, "mode": StreamerMode.WEEK, "start": date(2026, 11, 2), "today": date(2026, 11, 4),
                      "on_day": date(2026, 11, 4), "target_day": None, "value_kind": "fpts",
                      "context": {"caller": "streamers"}}]


@pytest.mark.unit
def test_a_day_s_list_asks_for_its_own_day(stubbed, monkeypatch):
    _espn_fas(monkeypatch, [_fa(1, "Nikola Jokić", "DEN", 55.0)])
    calls = _ranked(monkeypatch, [1], None)
    resp = asyncio.run(StreamerService.find_streamers(ESPN, mode=StreamerMode.DAILY, target_day=5))
    assert resp.data.live_as_of is None and resp.data.target_day == 5
    assert (calls[0]["mode"], calls[0]["on_day"], calls[0]["target_day"]) == (StreamerMode.DAILY, date(2026, 11, 7), 5)


@pytest.mark.unit
def test_without_the_service_the_list_is_an_error(stubbed, monkeypatch):
    """Rust plan step 7c: no Python order behind the engine; the caller gets PRICING_UNAVAILABLE."""
    from cv_core.errors import ServiceUnavailableError
    from services import fantasy_client, stream_rank

    async def failing(streamers, league_info, **kwargs):
        raise fantasy_client.unavailable()

    monkeypatch.setattr(stream_rank, "rank", failing)
    _espn_fas(monkeypatch, [_fa(2, "Role Player", "LAL", 12.0), _fa(1, "Nikola Jokić", "DEN", 55.0)])
    with pytest.raises(ServiceUnavailableError) as raised:
        asyncio.run(StreamerService.find_streamers(ESPN, fa_count=10, mode=StreamerMode.WEEK, avg_days=7))
    assert raised.value.error_code == "PRICING_UNAVAILABLE"
