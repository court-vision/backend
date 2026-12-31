"""
ESPN free agents / matchups carry `avg_points` priced by the pricing engine under the
league's scoring (`services.numbers.stream_rank.roster_prices`, Rust plan step 7e): a player it
doesn't price has none, and no stored average or ESPN figure stands in. A matchup's
projected score is each counting player's expected points on the matchup's days left.
The ESPN HTTP layer (`provider_get`) and the engine's prices are stubbed.
"""

import asyncio
import json
from datetime import date, datetime, timedelta, timezone

import pytest

from cv_core import schedule_service
from cv_core.errors import BadRequestError
from schemas.common import ApiStatus, FantasyProvider, LeagueInfo
from services.leagues import espn_service
from services.nba import player_lines_service
from services.leagues.espn_service import EspnService
from services.leagues.league_reader import LeagueNow
from services.leagues.providers import identity
from services.sports import BASKETBALL
from services.scoring.models import StatLine
from services.numbers import optimizer_client, stream_rank
from services.scoring.player_value_service import PlayerValueService
from services.scoring.resolver import resolve_scoring
from services.numbers.stream_rank import PlayerPrices, RosterPrices
from tests.conftest import espn_roster_filter

YEAR = 2027
LEAGUE = LeagueInfo(provider=FantasyProvider.ESPN, league_id=555, team_name="My Team", year=YEAR,
                    espn_s2="s2", swid="{swid}")
CATEGORY = resolve_scoring(None, preview="categories")
POINTS = resolve_scoring(None)


def _espn_player(pid: int, name: str, applied_avg: float, avg_raw: dict | None = None, pro_team_id: int = 7) -> dict:
    split = {"seasonId": YEAR, "id": f"00{YEAR}", "scoringPeriodId": 0,
             "appliedTotal": applied_avg * 10, "appliedAverage": applied_avg}
    if avg_raw is not None:
        split["stats"] = {k: v * 10 for k, v in avg_raw.items()}
        split["averageStats"] = avg_raw
    # `id` precedes `stats`: the ESPN helper takes the first `id` it finds while recursing
    return {"id": pid, "fullName": name, "defaultPositionId": 1, "eligibleSlots": [0, 5],
            "proTeamId": pro_team_id, "injuryStatus": "ACTIVE", "injured": False, "stats": [split]}


def _roster_entry(player: dict, slot: int = 0) -> dict:
    return {"lineupSlotId": slot, "playerPoolEntry": {"player": player}}


RAW_AVG = {"0": 20.0, "6": 8.0, "3": 4.0, "13": 8.0, "14": 16.0}   # pts, reb, ast, fgm, fga
POOL_PAYLOAD = {"players": [
    {"id": 1, "player": _espn_player(1, "Nikola Jokić", 30.0, RAW_AVG)},
    {"id": 2, "player": _espn_player(2, "Role Player", 12.5)},
    {"id": 3, "player": _espn_player(3, "Category League Guy", 0.0, RAW_AVG)},   # appliedAverage 0 in cat leagues
]}
FA_PAYLOAD = {"players": [
    {"id": 1, "player": _espn_player(1, "Nikola Jokić", 30.0, RAW_AVG)},
    {"id": 3, "player": _espn_player(3, "Category League Guy", 0.0, RAW_AVG)},
]}


@pytest.fixture
def espn(monkeypatch):
    """Stub ESPN HTTP + scoring resolution; `values` (ESPN id -> per-game price, or an exception) and
    `nights` (ESPN id -> his price on each day asked) are what the pricing engine answers."""
    state = {"payload": None, "scoring": POINTS, "values": {}, "nights": {}, "calls": [], "nba_ids": {}}

    async def provider_get(*args, **kwargs):
        return state["payload"]

    async def direct_run_db(operation_name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(espn_service, "provider_get", provider_get)
    monkeypatch.setattr(espn_service, "run_db", direct_run_db)
    monkeypatch.setattr(PlayerValueService, "scoring_for", staticmethod(lambda li, team_id=None: state["scoring"]))

    async def fake_roster_prices(league_info, espn_ids, *, team_id=None, days=(), today=None, context=None,
                                 resolved=None):
        ids = list(espn_ids)
        state["calls"].append((resolved, ids, list(days), (context or {}).get("caller")))
        if isinstance(state["values"], Exception):
            raise state["values"]
        return RosterPrices("cat_value" if resolved.is_categories else "fpts",
                            {e: state["nba_ids"][e] for e in ids if e in state["nba_ids"]},
                            {e: PlayerPrices(v, state["nights"].get(e)) for e, v in state["values"].items() if e in ids})

    monkeypatch.setattr(stream_rank, "roster_prices", fake_roster_prices)

    # Without the engine's answer, matchup rosters resolve ESPN IDs -> NBA IDs on their own
    monkeypatch.setattr(
        identity, "nba_ids_by_espn_id",
        lambda espn_ids: {eid: state["nba_ids"][eid] for eid in espn_ids if eid in state["nba_ids"]},
    )
    return state


@pytest.mark.unit
def test_free_agents_are_priced_by_the_engine_and_one_it_doesn_t_price_has_none(espn):
    espn["payload"] = POOL_PAYLOAD
    espn["scoring"] = CATEGORY
    espn["values"] = {1: 61.5, 3: 27.0}

    resp = asyncio.run(EspnService.get_free_agents(LEAGUE, 50))

    assert resp.status == ApiStatus.SUCCESS, resp.message
    assert espn["calls"] == [(CATEGORY, [1, 2, 3], [], "free_agents")]
    by_id = {p.player_id: p for p in resp.data}
    assert by_id[1].avg_points == 61.5 and by_id[1].value_source == "engine"
    assert by_id[3].avg_points == 27.0 and by_id[3].value_source == "engine"
    # not priced: no stored average and no ESPN figure stands in (Rust plan step 7e)
    assert by_id[2].avg_points == 0.0 and by_id[2].value_source is None
    assert all(p.value_kind == "cat_value" for p in resp.data)
    assert by_id[1].team == "DEN" and by_id[1].valid_positions == ["PG", "G", "UT1", "UT2", "UT3"]


@pytest.mark.unit
def test_free_agents_the_engine_can_t_price_are_served_without_figures(espn):
    espn["payload"] = POOL_PAYLOAD
    espn["values"] = {1: 58.0, 2: 11.0}
    resp = asyncio.run(EspnService.get_free_agents(LEAGUE, 50))
    by_id = {p.player_id: p for p in resp.data}
    assert (by_id[1].avg_points, by_id[2].avg_points) == (58.0, 11.0)
    assert all(p.value_kind == "fpts" for p in resp.data)

    espn["values"] = optimizer_client.unavailable()
    resp = asyncio.run(EspnService.get_free_agents(LEAGUE, 50))
    assert resp.status == ApiStatus.SUCCESS                                       # ESPN data is still served
    assert all((p.avg_points, p.value_source, p.value_kind) == (0.0, None, "fpts") for p in resp.data)


@pytest.mark.unit
def test_scoring_preview_survives_a_failed_league_lookup(espn, monkeypatch):
    def boom(li, team_id=None):
        raise RuntimeError("no database")

    monkeypatch.setattr(PlayerValueService, "scoring_for", staticmethod(boom))
    espn["payload"] = POOL_PAYLOAD
    espn["values"] = {1: 61.5}

    preview = LEAGUE.model_copy(update={"scoring_preview": "categories"})
    resp = asyncio.run(EspnService.get_free_agents(preview, 50))

    assert resp.status == ApiStatus.SUCCESS
    scoring = espn["calls"][0][0]
    assert scoring.is_categories and resp.data[0].value_kind == "cat_value"
    assert asyncio.run(EspnService.get_free_agents(LEAGUE, 50)).data[0].value_kind == "fpts"


# ---- pool status (free agent vs waivers) ---------------------------------------------


WAIVER_MS = 1761393600000   # 2025-10-25 12:00 UTC = 08:00 ET, an ESPN Sunday waiver run


@pytest.mark.unit
def test_free_agents_carry_their_pool_status(espn):
    """The pool entry IS the free-agent listing: `status` and `waiverProcessDate` sit next
    to `player` (2026-09-09 probe). WAIVERS -> a claim clearing on waivers_until; FREEAGENT
    -> an immediate pickup; anything else (ONTEAM, absent) -> None."""
    espn["payload"] = {"players": [
        {"id": 1, "status": "FREEAGENT", "onTeamId": 0, "rosterLocked": False, "player": _espn_player(1, "Free Guy", 10.0)},
        {"id": 2, "status": "WAIVERS", "onTeamId": 0, "waiverProcessDate": WAIVER_MS, "player": _espn_player(2, "Waiver Guy", 9.0)},
        {"id": 3, "status": "ONTEAM", "onTeamId": 4, "player": _espn_player(3, "Rostered Guy", 8.0)},
        {"id": 4, "player": _espn_player(4, "Bare Guy", 7.0)},
    ]}
    resp = asyncio.run(EspnService.get_free_agents(LEAGUE, 50))
    by_id = {p.player_id: p for p in resp.data}
    assert [(by_id[i].acquisition_status, by_id[i].waivers_until) for i in (1, 2, 3, 4)] == [
        ("free_agent", None), ("waivers", date(2025, 10, 25)), (None, None), (None, None)]


@pytest.mark.unit
def test_free_agents_by_ids_are_the_pool_read_for_named_players(espn, monkeypatch):
    """A player named outside the market's read is read by id, the same `filterIds` read as the
    pool entries (a sort, no status filter), and kept only as a free agent or a waiver claim."""
    seen = {}

    async def provider_get(provider, url, *, params=None, headers=None, cookies=None, expect_key=None, **_):
        seen.update(params=params, headers=headers)
        return {"players": [
            {"id": 1, "status": "FREEAGENT", "onTeamId": 0, "player": _espn_player(1, "Free Guy", 10.0)},
            {"id": 2, "status": "WAIVERS", "onTeamId": 0, "waiverProcessDate": WAIVER_MS, "player": _espn_player(2, "Waiver Guy", 9.0)},
            {"id": 3, "status": "ONTEAM", "onTeamId": 4, "player": _espn_player(3, "Rostered Guy", 8.0)},
        ]}
    monkeypatch.setattr(espn_service, "provider_get", provider_get)
    resp = asyncio.run(EspnService.get_free_agents_by_ids(LEAGUE, [3, 1, 2, 1]))
    assert seen["params"] == {"view": "kona_player_info", "scoringPeriodId": 0}
    assert json.loads(seen["headers"]["x-fantasy-filter"]) == {"players": {
        "filterIds": {"value": [1, 2, 3]}, "limit": 3, "sortPercOwned": {"sortPriority": 1, "sortAsc": False},
        # only the season's totals (services.leagues.espn_trim)
        "filterStatsForExternalIds": {"value": [LEAGUE.year]}, "filterStatsForSourceIds": {"value": [0]},
        "filterStatsForSplitTypeIds": {"value": [0]}}}
    assert [(p.player_id, p.acquisition_status, p.waivers_until) for p in resp.data] == [
        (1, "free_agent", None), (2, "waivers", date(2025, 10, 25))]
    assert resp.data[0].valid_positions == ["PG", "G", "UT1", "UT2", "UT3"] and resp.data[0].default_position_id == 1
    seen.clear()
    assert asyncio.run(EspnService.get_free_agents_by_ids(LEAGUE, [])).data == [] and seen == {}   # nothing to ask


@pytest.mark.unit
def test_roster_entries_read_the_pool_status_under_player_pool_entry():
    player = espn_service.Player({"lineupSlotId": 0, "status": "NORMAL",
                                  "playerPoolEntry": {"status": "ONTEAM", "onTeamId": 1, "rosterLocked": True,
                                                      "player": _espn_player(1, "Mine", 20.0)}})
    assert player.poolStatus == "ONTEAM"   # not the entry's NORMAL


@pytest.mark.unit
def test_waiver_date_is_the_et_day_the_window_closes():
    assert espn_service.waiver_date(WAIVER_MS) == date(2025, 10, 25)
    assert espn_service.waiver_date(1761350400000) == date(2025, 10, 24)   # 2025-10-25 00:00 UTC is still the 24th in ET
    assert espn_service.waiver_date(None) is None and espn_service.waiver_date(0) is None
    assert espn_service.waiver_date("not-a-number") is None


@pytest.mark.unit
def test_player_pool_entries_are_a_targeted_filter_ids_read(monkeypatch):
    """One `filterIds` read keyed by id. ESPN refuses `limit` without a sort and, given
    `scoringPeriodId=0`, reports every entry as locked — so the header carries a sort
    and the params carry the board's real period (2026-09-09 probe)."""
    seen = {}

    async def provider_get(provider, url, *, params=None, headers=None, cookies=None, expect_key=None, **_):
        seen.update(provider=provider, url=url, params=params, headers=headers, expect_key=expect_key,
                    cookie_keys=sorted((cookies or {}).keys()))
        return {"players": [
            {"id": 6450, "status": "FREEAGENT", "onTeamId": 0, "rosterLocked": False, "lineupLocked": False,
             "player": {"id": 6450, "fullName": "Kawhi Leonard", "proTeamId": 12}},
            {"id": 3112335, "status": "ONTEAM", "onTeamId": 1, "rosterLocked": True,
             "player": {"id": 3112335, "fullName": "Nikola Jokic", "proTeamId": 7}},
            {"id": 77, "status": "WAIVERS", "onTeamId": 0, "waiverProcessDate": WAIVER_MS,
             "player": {"id": 77, "fullName": "Waiver Guy", "proTeamId": 2}},
            {"player": {"fullName": "No id"}},
        ]}

    monkeypatch.setattr(espn_service, "provider_get", provider_get)
    entries = asyncio.run(EspnService.get_player_pool_entries(LEAGUE, [3112335, 6450, 6450, 77], scoring_period_id=12))

    assert seen["provider"] == "espn" and seen["url"].endswith("/seasons/2027/segments/0/leagues/555")
    assert seen["params"] == {"view": "kona_player_info", "scoringPeriodId": 12}   # never 0
    assert seen["expect_key"] == "players" and seen["cookie_keys"] == ["SWID", "espn_s2"]
    assert json.loads(seen["headers"]["x-fantasy-filter"]) == {"players": {
        "filterIds": {"value": [77, 6450, 3112335]}, "limit": 3, "sortPercOwned": {"sortPriority": 1, "sortAsc": False}}}
    assert set(entries) == {6450, 3112335, 77}
    assert entries[6450] == espn_service.PoolEntry(6450, "FREEAGENT", 0, False, "Kawhi Leonard", "LAC")
    assert entries[3112335] == espn_service.PoolEntry(3112335, "ONTEAM", 1, True, "Nikola Jokic", "DEN")
    assert entries[77].status == "WAIVERS" and entries[77].waivers_until == date(2025, 10, 25)

    seen.clear()
    assert asyncio.run(EspnService.get_player_pool_entries(LEAGUE, [])) == {} and seen == {}   # nothing to ask
    asyncio.run(EspnService.get_player_pool_entries(LEAGUE, [1]))
    assert seen["params"] == {"view": "kona_player_info"}                                     # no period: omitted


# ---- matchup ------------------------------------------------------------------------


MATCHUP_PAYLOAD = {
    "status": {"currentMatchupPeriod": 1, "latestScoringPeriod": 1},
    "settings": {"scheduleSettings": {"matchupPeriods": {"1": [1]}}},
    "teams": [
        {"id": 1, "name": "My Team", "roster": {"entries": [
            _roster_entry(_espn_player(1, "Nikola Jokić", 30.0, RAW_AVG)),
            _roster_entry(_espn_player(2, "Role Player", 12.5, {"0": 10.0})),
            _roster_entry(_espn_player(3, "Opening Night Guy", 0.0)),                # no ESPN average yet
        ]}},
        {"id": 2, "name": "Opp", "roster": {"entries": [_roster_entry(_espn_player(4, "Opp Guy", 20.0))]}},
    ],
    "schedule": [{"matchupPeriodId": 1, "home": {"teamId": 1, "totalPoints": 100.0},
                  "away": {"teamId": 2, "totalPoints": 90.0}}],
}


@pytest.fixture
def matchup(espn, monkeypatch):
    espn["payload"] = MATCHUP_PAYLOAD
    monkeypatch.setattr(schedule_service, "get_espn_matchup_dates", lambda *a, **k: (date(2026, 10, 20), date(2026, 10, 26)))
    monkeypatch.setattr(schedule_service, "get_current_matchup", lambda *a, **k: {
        "matchup_number": 1, "start_date": date(2026, 10, 20), "end_date": date(2026, 10, 26)})
    monkeypatch.setattr(schedule_service, "get_nba_today", lambda: date(2026, 10, 24))
    monkeypatch.setattr(schedule_service, "get_remaining_games", lambda *a, **k: 3)
    return espn


@pytest.fixture
def espn_reads(matchup, monkeypatch):
    """ESPN as the 2026-11-27 probe saw it: `rosterForTeamId` keeps only those rosters,
    the schedule filter only that team's matchup in that period. Each read's params and headers are kept."""
    seen = []

    async def provider_get(provider, url, *, params=None, headers=None, cookies=None, expect_key=None, **_):
        seen.append((dict(params or {}), headers))
        payload = espn_roster_filter(matchup["payload"], (params or {}).get("rosterForTeamId"))
        if headers and "x-fantasy-filter" in headers:
            schedule = json.loads(headers["x-fantasy-filter"])["schedule"]
            periods, teams = schedule["filterMatchupPeriodIds"]["value"], set(schedule["filterTeamIds"]["value"])
            payload = {**payload, "schedule": [
                m for m in payload["schedule"]
                if m["matchupPeriodId"] in periods and teams & {m["home"]["teamId"], m["away"]["teamId"]}]}
        return payload

    monkeypatch.setattr(espn_service, "provider_get", provider_get)
    return seen


@pytest.mark.unit
def test_a_teams_next_matchup_read_asks_for_its_two_rosters_and_its_week(espn_reads):
    league = LEAGUE.model_copy(update={"espn_team_id": None})
    first = asyncio.run(EspnService.get_matchup_data(league, scoring=POINTS))
    again = asyncio.run(EspnService.get_matchup_data(league, scoring=POINTS))

    (params1, headers1), (params2, headers2) = espn_reads
    assert "rosterForTeamId" not in params1 and headers1 is None           # nothing known yet: the whole league
    assert params2["rosterForTeamId"] == [1, 2]
    assert json.loads(headers2["x-fantasy-filter"]) == {"schedule": {"filterMatchupPeriodIds": {"value": [1]},
                                                                     "filterTeamIds": {"value": [1]}}}
    assert again.model_dump() == first.model_dump()                        # the same matchup, read smaller


@pytest.mark.unit
def test_a_new_matchup_period_reads_the_league_again_and_remembers_the_new_opponent(espn_reads, matchup):
    league = LEAGUE.model_copy(update={"espn_team_id": None})
    asyncio.run(EspnService.get_matchup_data(league, scoring=POINTS))     # week 1: My Team vs Opp
    matchup["payload"] = {
        **MATCHUP_PAYLOAD,
        "status": {"currentMatchupPeriod": 2, "latestScoringPeriod": 8},
        "settings": {"scheduleSettings": {"matchupPeriods": {"1": [1], "2": [2]}}},
        "teams": [*MATCHUP_PAYLOAD["teams"],
                  {"id": 3, "name": "Next", "roster": {"entries": [_roster_entry(_espn_player(5, "Next Guy", 15.0))]}}],
        "schedule": [*MATCHUP_PAYLOAD["schedule"],
                     {"matchupPeriodId": 2, "home": {"teamId": 3, "totalPoints": 0.0},
                      "away": {"teamId": 1, "totalPoints": 0.0}}],
    }

    resp = asyncio.run(EspnService.get_matchup_data(league, scoring=POINTS))
    asyncio.run(EspnService.get_matchup_data(league, scoring=POINTS))

    rosters = [params.get("rosterForTeamId") for params, _ in espn_reads]
    assert rosters == [None, [1, 2], None, [1, 3]]                        # week 2's first read is asked again in full
    assert resp.data.matchup_period == 2 and resp.data.opponent_team.team_name == "Next"
    assert [p.player_id for p in resp.data.opponent_team.roster] == [5]


@pytest.mark.unit
def test_a_week_without_a_matchup_forgets_the_pair_so_later_reads_go_straight_to_the_league(espn_reads, matchup):
    league = LEAGUE.model_copy(update={"espn_team_id": None})
    asyncio.run(EspnService.get_matchup_data(league, scoring=POINTS))     # week 1: My Team vs Opp
    matchup["payload"] = {**MATCHUP_PAYLOAD, "status": {"currentMatchupPeriod": 2, "latestScoringPeriod": 8}}

    first = asyncio.run(EspnService.get_matchup_data(league, scoring=POINTS))
    asyncio.run(EspnService.get_matchup_data(league, scoring=POINTS))

    assert first.data is None                                             # a bye: no matchup in period 2
    assert [params.get("rosterForTeamId") for params, _ in espn_reads] == [None, [1, 2], None, None]


# Week 1 is under way; My Team plays Next in week 5, and week 20 is a playoff round nobody is seeded in.
AHEAD_PAYLOAD = {
    **MATCHUP_PAYLOAD,
    "settings": {"scheduleSettings": {"matchupPeriods": {"1": [1], "2": [2], "5": [5], "20": [20, 21]}}},
    "teams": [*MATCHUP_PAYLOAD["teams"],
              {"id": 3, "name": "Next", "roster": {"entries": [_roster_entry(_espn_player(5, "Next Guy", 15.0))]}}],
    "schedule": [*MATCHUP_PAYLOAD["schedule"],
                 {"matchupPeriodId": 5, "home": {"teamId": 3, "totalPoints": 0.0}, "away": {"teamId": 1, "totalPoints": 0.0}}],
}


@pytest.mark.unit
def test_a_later_week_is_that_week_s_opponent_and_days(espn_reads, matchup):
    league = LEAGUE.model_copy(update={"espn_team_id": None})
    matchup["payload"] = AHEAD_PAYLOAD
    now = asyncio.run(EspnService.get_matchup_data(league, scoring=POINTS))
    first = asyncio.run(EspnService.get_matchup_data(league, scoring=POINTS, ahead=5))
    again = asyncio.run(EspnService.get_matchup_data(league, scoring=POINTS, ahead=5))
    asyncio.run(EspnService.get_matchup_data(league, scoring=POINTS))

    md = first.data
    assert (md.matchup_period, md.opponent_team.team_name) == (5, "Next") and now.data.opponent_team.team_name == "Opp"
    # its own days, though ESPN's today is outside them
    start, end = schedule_service.get_dates_for_scoring_periods([5])
    assert (md.matchup_period_start, md.matchup_period_end) == (start.isoformat(), end.isoformat())
    assert md.your_team.current_score == 0.0 and [p.player_id for p in md.your_team.roster] == [1, 2, 3]
    assert again.model_dump() == first.model_dump()
    # neither week's opponent stands in for the other's
    assert [params.get("rosterForTeamId") for params, _ in espn_reads] == [None, None, [1, 3], [1, 2]]


@pytest.mark.unit
def test_a_playoff_round_nobody_is_seeded_in_has_no_matchup(espn_reads, matchup):
    matchup["payload"] = AHEAD_PAYLOAD
    resp = asyncio.run(EspnService.get_matchup_data(LEAGUE, scoring=POINTS, ahead=20))
    assert resp.data is None and resp.message == "Week 20 has no opponent yet"


@pytest.mark.unit
@pytest.mark.parametrize("period", [1, 3])          # under way; not one the league plays
def test_a_week_that_isn_t_ahead_is_refused(espn_reads, matchup, period):
    matchup["payload"] = AHEAD_PAYLOAD
    with pytest.raises(BadRequestError) as refused:
        asyncio.run(EspnService.get_matchup_data(LEAGUE, scoring=POINTS, ahead=period))
    assert refused.value.error_code == "WEEK_NOT_AHEAD"


@pytest.mark.unit
def test_games_between_two_days_count_across_calendar_weeks():
    weeks = list(schedule_service.iter_weeks())
    two = (weeks[4]["start_date"], weeks[5]["end_date"])
    whole = [sum(len(schedule_service.get_remaining_game_days("SAS", w["start_date"])) for w in weeks[i:i + 1]) for i in (4, 5)]
    assert BASKETBALL.games_left("SAS", two, under_way=False) == sum(whole) > 0
    assert BASKETBALL.games_left("SAS", (two[0], weeks[4]["end_date"]), under_way=False) == whole[0]
    assert BASKETBALL.games_left("SAS", None, under_way=False) == 0


DAYS_LEFT = [date(2026, 10, 24), date(2026, 10, 25), date(2026, 10, 26)]


@pytest.mark.unit
def test_category_matchup_player_values_are_category_values(matchup):
    matchup["values"] = {1: 80.0, 3: 18.0, 4: 40.0}

    resp = asyncio.run(EspnService.get_matchup_data(LEAGUE, scoring=CATEGORY))

    assert resp.status == ApiStatus.SUCCESS, resp.message
    # both rosters in one ask, on the matchup's days from today
    assert matchup["calls"] == [(CATEGORY, [1, 2, 3, 4], DAYS_LEFT, "matchup")]
    ours = {p.player_id: p.avg_points for p in resp.data.your_team.roster}
    assert ours == {1: 80.0, 2: 0.0, 3: 18.0}                                     # 2 isn't priced: none
    assert resp.data.opponent_team.roster[0].avg_points == 40.0
    assert resp.data.scoring_format == "categories"


@pytest.mark.unit
def test_a_matchup_spanning_two_weeks_is_priced_to_its_last_day(matchup, monkeypatch):
    """A playoff round is one matchup period over two calendar weeks: its days left run to the
    period's end, not to the end of this week."""
    monkeypatch.setattr(schedule_service, "get_espn_matchup_dates", lambda *a, **k: (date(2026, 10, 20), date(2026, 11, 2)))
    matchup["values"] = {1: 80.0, 3: 18.0, 4: 40.0}

    resp = asyncio.run(EspnService.get_matchup_data(LEAGUE, scoring=CATEGORY))

    assert resp.status == ApiStatus.SUCCESS, resp.message
    assert matchup["calls"] == [(CATEGORY, [1, 2, 3, 4], [date(2026, 10, 24) + timedelta(days=i) for i in range(10)],
                                 "matchup")]


@pytest.mark.unit
def test_a_points_matchup_projects_each_counting_player_s_nights_off_the_engine(matchup):
    """The projected score is the score so far plus each counting player's expected points on the
    days left (the engine's: his line that night times the chance he plays it); one it doesn't price
    adds nothing. ESPN's averages no longer stand in."""
    matchup["values"] = {1: 58.0, 3: 18.0, 4: 20.0}
    matchup["nights"] = {1: (20.0, None, 21.0), 3: (6.0, 6.0, 6.0), 4: (10.0, 10.0, None)}

    resp = asyncio.run(EspnService.get_matchup_data(LEAGUE, scoring=POINTS))

    assert resp.status == ApiStatus.SUCCESS, resp.message
    ours = {p.player_id: p.avg_points for p in resp.data.your_team.roster}
    assert ours == {1: 58.0, 2: 0.0, 3: 18.0}
    assert resp.data.your_team.projected_score == 100.0 + 41.0 + 18.0
    assert resp.data.opponent_team.projected_score == 90.0 + 20.0
    assert resp.data.projection_available


@pytest.mark.unit
def test_a_points_matchup_the_engine_can_t_price_says_it_has_no_projection(matchup):
    """With no prices the projected score would only repeat the score so far, so the matchup says
    there is no projection rather than show it as one. A category league projects on its players'
    averages and keeps its projection."""
    matchup["values"] = optimizer_client.unavailable()

    points = asyncio.run(EspnService.get_matchup_data(LEAGUE, scoring=POINTS))
    category = asyncio.run(EspnService.get_matchup_data(LEAGUE, scoring=CATEGORY))

    assert points.status == ApiStatus.SUCCESS, points.message
    assert not points.data.projection_available
    assert category.status == ApiStatus.SUCCESS and category.data.projection_available


@pytest.mark.unit
def test_matchup_rosters_carry_resolved_nba_player_ids(matchup):
    """Terminal panels navigate by NBA ID, so matchup rows must carry one.

    Players the lookup does not know stay None rather than falling back to the
    ESPN ID, which would point at an unrelated player. They come with the engine's prices,
    and are read on their own when it can't answer.
    """
    matchup["nba_ids"] = {1: 2544, 2: 203999, 4: 201142}

    for values in ({}, optimizer_client.unavailable()):
        matchup["values"] = values
        resp = asyncio.run(EspnService.get_matchup_data(LEAGUE, scoring=POINTS))

        assert resp.status == ApiStatus.SUCCESS, resp.message
        ours = {p.player_id: p.nba_player_id for p in resp.data.your_team.roster}
        assert ours == {1: 2544, 2: 203999, 3: None}
        assert resp.data.opponent_team.roster[0].nba_player_id == 201142


@pytest.mark.unit
def test_a_player_the_engine_prices_says_so_off_the_wire(matchup):
    matchup["values"] = {3: 18.0}

    resp = asyncio.run(EspnService.get_matchup_data(LEAGUE, scoring=POINTS))

    assert [p._value_source for p in resp.data.your_team.roster] == [None, None, "engine"]
    assert "_value_source" not in resp.model_dump_json()


@pytest.mark.unit
def test_a_category_projection_adds_each_player_s_own_average_for_each_game_left(matchup, monkeypatch):
    """From our game logs, for whoever counts toward it: ESPN's averages in the payload (20 points a game for
    the first player) are not read, and a player with no games this season adds nothing."""
    asked = []

    def averages(nba_ids, days):
        asked.append((nba_ids, days))
        return {101: StatLine(pts=30, reb=11, gp=1), 104: StatLine(pts=12, reb=4, gp=1)}

    monkeypatch.setattr(player_lines_service, "averages", averages)
    matchup["nba_ids"] = {1: 101, 2: 102, 4: 104}

    data = asyncio.run(EspnService.get_matchup_data(LEAGUE, scoring=CATEGORY)).data
    asyncio.run(EspnService.get_matchup_data(LEAGUE, "last_14", scoring=CATEGORY))
    asyncio.run(EspnService.get_matchup_data(LEAGUE, scoring=POINTS))         # reads none

    assert asked == [([101, 102, 104], None), ([101, 102, 104], 14)]
    projected = {i.key: (i.you, i.opp) for i in data.projected_category_comparison.items}
    assert projected["pts"] == (90.0, 36.0) and projected["reb"] == (33.0, 12.0)       # three games left each


# ---- from our own copy of the league ------------------------------------------------


def a_league_now(payload, free_agents=None) -> LeagueNow:
    return LeagueNow(1, 11, payload, free_agents, version=7, checked_at=datetime(2026, 10, 24, 22, tzinfo=timezone.utc), epoch=0)


def refuse_espn(monkeypatch):
    async def provider_get(*args, **kwargs):
        raise AssertionError("ESPN was read")

    monkeypatch.setattr(espn_service, "provider_get", provider_get)


@pytest.mark.unit
def test_a_matchup_from_our_copy_is_the_one_espn_s_answer_gives(matchup, monkeypatch):
    matchup["values"] = {1: 58.0, 3: 18.0, 4: 20.0}
    from_espn = asyncio.run(EspnService.get_matchup_data(LEAGUE, scoring=POINTS))
    refuse_espn(monkeypatch)

    ours = asyncio.run(EspnService.get_matchup_data(LEAGUE, scoring=POINTS, league_now=a_league_now(MATCHUP_PAYLOAD)))

    assert ours.model_dump() == from_espn.model_dump() and ours.data is not None


@pytest.mark.unit
def test_free_agents_from_our_copy_are_the_ones_espn_s_answer_gives(espn, monkeypatch):
    espn["payload"], espn["values"] = POOL_PAYLOAD, {1: 58.2}
    from_espn = asyncio.run(EspnService.get_free_agents(LEAGUE, 2))
    refuse_espn(monkeypatch)
    league_now = a_league_now({}, POOL_PAYLOAD["players"])

    ours = asyncio.run(EspnService.get_free_agents(LEAGUE, 3, league_now=league_now))
    fewer = asyncio.run(EspnService.get_free_agents(LEAGUE, 2, league_now=league_now))

    assert ours.model_dump() == from_espn.model_dump() and len(ours.data) == 3
    assert [p.player_id for p in fewer.data] == [1, 2]                                 # the most owned


@pytest.mark.unit
@pytest.mark.parametrize("kept", [None, POOL_PAYLOAD["players"][:1]])
def test_free_agents_the_copy_doesn_t_keep_enough_of_are_read_from_espn(espn, kept):
    espn["payload"] = POOL_PAYLOAD

    resp = asyncio.run(EspnService.get_free_agents(LEAGUE, 3, league_now=a_league_now({}, kept)))

    assert [p.player_id for p in resp.data] == [1, 2, 3]
