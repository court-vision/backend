"""League projections (services/league_projection.py and its service): the calendar's gaps, the
chance a matchup is won, and the service's reads around the features service's projection (the
seated days, benchmarks, bracket and simulated odds are the service's own since Rust plan step 7c)."""

import asyncio
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from core.errors import BadRequestError
from schemas.common import FantasyProvider, LeagueInfo
from services import league_projection as lp
from services import league_projection_service as lps
from services.live_projection import Run

pytestmark = pytest.mark.unit

MON = date(2026, 11, 23)
ALL = frozenset({"ATL", "BOS", "CHI", "DEN"})


def week(number, start, days):
    return lp.DatedWeek(number=number, start=start, days=tuple(frozenset(d) for d in days))


def full_week(number, start, teams=ALL):
    return week(number, start, [teams] * 7)


# ------------------------------- the calendar ------------------------------- #


def test_a_week_missing_games_is_incomplete_but_a_quiet_night_or_the_all_star_break_is_not():
    thanksgiving = week(5, MON, [ALL, ALL, ALL, set(), ALL, ALL, ALL])
    cup = week(7, MON + timedelta(7), [ALL, ALL, ALL, ALL, set(), set(), set()])
    all_star = week(18, MON + timedelta(14), [ALL] * 4 + [set()] * 6 + [ALL] * 4)    # 14 days
    assert lp.incomplete_weeks([thanksgiving, cup, all_star]) == {7}


def test_a_matchup_without_a_period_map_is_its_own_week():
    assert lp.matchup_weeks({20: (20, 21)}, 20) == (20, 21)
    assert lp.matchup_weeks({}, 9) == (9,)


# ------------------------------- a roster's day ------------------------------- #


# ------------------------------- benchmarks ------------------------------- #


def test_an_even_matchup_is_a_coin_flip_and_a_lead_already_scored_counts():
    assert lp.win_chance(0, 1000, 0, 1000, 1000) == pytest.approx(0.5)
    banked = lp.win_chance(300, 800, 0, 1000, 1000)      # 100 ahead, 300 of it already scored
    to_play = lp.win_chance(0, 1100, 0, 1000, 1000)      # 100 ahead, all of it still to play
    assert 0.5 < to_play < banked
    assert lp.win_chance(0, 0, 0, 0, 1000) == 0.5


# ------------------------------- the bracket and the odds ------------------------------- #


# ------------------------------- the whole projection ------------------------------- #


WEEK1 = MON - timedelta(7)
WEEKS = [full_week(1, WEEK1), full_week(2, MON),
         week(3, MON + timedelta(7), [ALL, ALL, set(), set(), set(), ALL, ALL]),
         full_week(4, MON + timedelta(14))]


# ------------------------------- the service ------------------------------- #


def test_the_league_s_slots_and_periods_are_read_off_its_settings():
    payload = {"settings": {"rosterSettings": {"lineupSlotCounts": {"0": 1, "4": 1, "5": 1, "11": 3, "12": 3, "13": 1,
                                                                    "14": 0}},
                            "scheduleSettings": {"matchupPeriods": {"1": [1], "20": [20, 21], "x": [3], "5": []}}}}
    assert lps.roster_slots(payload) == {"PG": 1, "C": 1, "G": 1, "UT": 3, "BE": 3, "IR": 1}
    assert lps.matchup_periods(payload) == {1: (1,), 20: (20, 21)}


def _league_info(provider=FantasyProvider.ESPN):
    return SimpleNamespace(provider=provider, league_id=7, year=2027)


def test_a_yahoo_team_is_told_projections_are_espn_only():
    with pytest.raises(BadRequestError) as err:
        asyncio.run(lps.league_projection(_league_info(FantasyProvider.YAHOO)))
    assert err.value.error_code == "LEAGUE_PROJECTION_ESPN_ONLY" and err.value.status_code == 400


def test_a_category_league_is_told_projections_are_points_only(monkeypatch):
    from services.espn_service import EspnService

    async def fetch(league_info, views):
        return {"settings": {"scoringSettings": {"scoringType": "H2H_CATEGORY"}}, "teams": []}

    monkeypatch.setattr(EspnService, "fetch_league", staticmethod(fetch))
    with pytest.raises(BadRequestError) as err:
        asyncio.run(lps.league_projection(_league_info(), today=MON))
    assert err.value.error_code == "LEAGUE_PROJECTION_POINTS_ONLY"


def test_without_a_calendar_the_league_is_not_projected(monkeypatch):
    from core.errors import ServiceUnavailableError
    from services import schedule_service
    from services.espn_service import EspnService

    def no_calendar():
        raise FileNotFoundError("matchupsPerDay")

    monkeypatch.setattr(schedule_service, "iter_weeks", no_calendar)
    assert lps.dated_calendar() is None                # not the same as a season with no weeks left

    async def fetch(league_info, views):
        return {"settings": {"scoringSettings": {"scoringType": "H2H_POINTS"}}, "teams": [], "status": {}}

    async def direct(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(EspnService, "fetch_league", staticmethod(fetch))
    monkeypatch.setattr(EspnService, "resolve_team", staticmethod(lambda info, teams: None))
    monkeypatch.setattr(lps, "run_db", direct)
    monkeypatch.setattr(lps, "parse_inputs", lambda payload, mine: ([], [], []))
    monkeypatch.setattr(lps, "value_players", lambda rosters, info, today: ((), None))
    with pytest.raises(ServiceUnavailableError) as err:
        asyncio.run(lps.league_projection(_league_info(), today=MON))
    assert err.value.error_code == "LEAGUE_PROJECTION_NO_CALENDAR" and err.value.status_code == 503


def test_the_current_matchup_starts_from_espn_s_settled_score_not_the_live_one():
    payload = {"status": {"currentMatchupPeriod": 6}, "schedule": [
        {"matchupPeriodId": 5, "home": {"teamId": 1, "totalPoints": 900.0}, "away": {"teamId": 2, "totalPoints": 800.0}},
        {"matchupPeriodId": 6, "home": {"teamId": 1, "totalPoints": 412.34, "totalPointsLive": 470.0},
         "away": {"teamId": 2, "totalPoints": 380.0, "totalPointsLive": 391.0}},
    ]}
    # ESPN's live total already counts today's games: tonight comes from our box scores instead
    assert lps.settled_scores(payload) == {1: 412.3, 2: 380.0}
    # no settled score is no score, never the live one
    del payload["schedule"][1]["away"]["totalPoints"]
    assert lps.settled_scores(payload) == {1: 412.3}


def test_without_a_settled_score_the_current_matchup_never_takes_the_live_one(monkeypatch):
    from services import league_overview, lineup_read_service
    monkeypatch.setattr(league_overview, "standings", lambda payload, mine, categories: [
        {"league_team_id": t, "team_name": f"T{t}", "rank": t, "wins": 0, "losses": 0, "ties": 0} for t in (1, 2)])
    monkeypatch.setattr(lineup_read_service, "parse_espn_lineup",
                        lambda payload, team_name, espn_team_id: SimpleNamespace(entries=()))
    payload = {"status": {"currentMatchupPeriod": 6}, "schedule": [
        {"matchupPeriodId": 6, "home": {"teamId": 1, "totalPoints": 400.0, "totalPointsLive": 450.0},
         "away": {"teamId": 2, "totalPointsLive": 391.0}}]}
    _, pairings, _ = lps.parse_inputs(payload, 1)
    assert (pairings[0].home_score, pairings[0].away_score) == (400.0, None)

    # and a side without its score so far stops the projection rather than skew the matchup and the odds
    from core.errors import ProviderError
    from services.espn_service import EspnService

    async def fetch(league_info, views):
        return {**payload, "settings": {"scoringSettings": {"scoringType": "H2H_POINTS"}}, "teams": []}

    monkeypatch.setattr(EspnService, "fetch_league", staticmethod(fetch))
    monkeypatch.setattr(EspnService, "resolve_team", staticmethod(lambda info, teams: None))
    with pytest.raises(ProviderError) as err:
        asyncio.run(lps.league_projection(_league_info(), today=MON))
    assert err.value.error_code == "LEAGUE_PROJECTION_NO_SETTLED_SCORE" and err.value.status_code == 502


def test_players_are_valued_off_the_live_projection_and_else_off_stored_stats(monkeypatch):
    from services import live_projection
    from services.espn_service import EspnService
    from services.lineup_read_service import ParsedEntry
    from services.player_value_service import PlayerValueService, ValueResult
    from services.providers import identity
    from services.scoring.models import StatLine

    weights = SimpleNamespace(points=SimpleNamespace(score=lambda line: line.pts * 1.0))
    previews = []

    def scoring_for(info):
        previews.append(info.scoring_preview)
        return weights

    monkeypatch.setattr(PlayerValueService, "scoring_for", staticmethod(scoring_for))
    monkeypatch.setattr(identity, "nba_ids_by_espn_id", lambda ids: {101: 1, 102: 2, 104: 4})
    timeline = (Run(MON, MON + timedelta(60), 30, 0.9),)
    snapshot = live_projection.LiveSnapshot(as_of=MON, version="v", players={
        1: live_projection.LivePlayer(player_id=1, name="Live", espn_id=101, name_normalized="live", team="DEN",
                                      line=StatLine(pts=30.0), games=27.0, timeline=timeline)})
    monkeypatch.setattr(live_projection, "load", lambda season, day: snapshot)
    asked = []

    def stored(scoring, ids):
        asked.extend(ids)
        return {102: ValueResult(value=22.0, source="rolling"), 103: ValueResult(value=18.0, source="rolling"),
                104: ValueResult(value=41.0, source="baseline")}

    monkeypatch.setattr(EspnService, "_values_for", staticmethod(stored))
    entries = (
        ParsedEntry(101, "Live", "DEN", 0, (0, 5, 11, 12), False, None, False),
        ParsedEntry(102, "Stored", "BOS", 0, (4, 11, 12), False, None, False),
        ParsedEntry(103, "Hurt", "FA", 13, (2, 6, 11), True, "OUT", False),
        ParsedEntry(104, "Idle", "ORL", 12, (0, 11, 12), False, None, False),
    )
    shown_as_categories = LeagueInfo(provider="espn", league_id=7, team_name="Atlas", year=2027,
                                     scoring_preview="categories")
    rosters, snap = lps.value_players([(1, "Atlas", entries)], shown_as_categories, MON)
    live, kept, hurt, idle = rosters[0].players
    assert previews == [None]                    # the league's own points, not the team's preview
    assert snap is snapshot and sorted(asked) == [102, 103, 104]
    assert (live.value, live.team, live.timeline, live.projected) == (30.0, "DEN", timeline, True)
    assert live.slots == {"PG", "G", "UT", "BE"}
    assert (kept.value, kept.chance, kept.projected, kept.team) == (22.0, 1.0, False, "BOS")
    assert (hurt.chance, hurt.team, hurt.unplayed) == (0.0, None, False)
    # left out of the projection, which carries everyone who has played, and valued off last
    # season: he hasn't played this season, so he counts for no games
    assert (idle.value, idle.chance, idle.projected, idle.unplayed) == (41.0, 0.0, False, True)
    assert not kept.unplayed


def test_the_notes_name_the_calendar_s_gaps_and_the_unprojected():
    result = {"incomplete_weeks": [7, 8], "in_playoffs": False,
              "matchups": [{"weeks": [7], "status": "upcoming"}, {"weeks": [8], "status": "upcoming"}],
              "teams": [{"players_unprojected": ["X"]}, {"players_unprojected": []}]}
    notes = lps.notes_for(result, MON, mine=1)
    assert notes[0].startswith("The calendar is missing games in weeks 7 and 8")
    assert notes[1] == "1 rostered player had no live projection and is valued off stored stats."
    assert lps.notes_for(result, None, mine=None)[1].startswith("No live projection this morning")
    assert lps.notes_for(result, None, mine=None)[-1].startswith("Court Vision could not tell")
    assert lps.notes_for(result, MON, mine=1, divisions=2)[-1].startswith("This league has 2 divisions")
    assert not any("division" in n for n in lps.notes_for(result, MON, mine=1))
    assert lps.notes_for(result, MON, mine=1, tiebreaker="head_to_head")[-1].endswith("break them by points for.")


# ------------------------------- tonight, read live ------------------------------- #


def test_a_game_s_share_still_to_play_reads_its_status_and_clock():
    at = lambda h, m=0: lps.EASTERN.localize(datetime(2026, 11, 22, h, m))
    tip, now = at(19, 30), at(21)
    assert lps.game_left("final", 4, "PT00M00.00S", tip, now) == 0.0
    assert lps.game_left("scheduled", None, None, at(22), now) == 1.0
    assert lps.game_left("in_progress", 3, "PT06M00.00S", tip, now) == pytest.approx((720 + 360) / 2880)
    assert lps.game_left("in_progress", 2, "PT00M00.00S", tip, now) == 0.5          # halftime
    assert lps.game_left("in_progress", 5, "PT02M30.00S", tip, now) == pytest.approx(150 / 2880)
    # a live read that hasn't caught up is guessed from the tip, and a game long over never counts again
    assert lps.game_left("scheduled", None, None, tip, now) == pytest.approx(1 - 90 / 135)
    assert lps.game_left("in_progress", None, None, at(16), now) == 0.0
    # nothing to tell from: not final, not under way, no tip time
    assert lps.game_left("scheduled", None, None, None, now) is None


def test_today_s_games_give_each_team_its_share_still_to_play():
    now = lps.EASTERN.localize(datetime(2026, 11, 22, 21, 0))
    game = lambda home, away, status, start, period=None, clock=None: SimpleNamespace(
        game_date="2026-11-22", home_team=home, away_team=away, status=status, period=period,
        game_clock=clock, start_time_et=start)
    games = [game("ATL", "BOS", "final", "19:00", 4, "PT00M00.00S"), game("CHI", "DEN", "scheduled", "22:00"),
             game("MIA", "NYK", "in_progress", "20:55", 1, "PT12M00.00S")]
    # a team still to tip is left out, so its players stay movable; one at the opening tip is in
    assert lps.today_left(games, now) == {"ATL": 0.0, "BOS": 0.0, "MIA": 1.0, "NYK": 1.0}
    # the schedule file's games carry no tip time and no state: no read, so no live score
    assert lps.today_left([*games, game("MIA", "NYK", "scheduled", None)], now) is None


def test_the_current_matchup_takes_the_live_score_only_when_every_side_has_one():
    pairings = [lp.Pairing(5, 1, 2, 900.0, 800.0, "home"), lp.Pairing(6, 1, 2, 412.3, 380.0),
                lp.Pairing(6, 3, None, 100.0)]
    out = lps.with_live_scores(pairings, {1: 470.0, 2: 391.0, 3: 120.0}, 6)
    assert [(p.home_score, p.away_score) for p in out] == [(900.0, 800.0), (470.0, 391.0), (120.0, None)]
    assert lps.with_live_scores(pairings, {1: 470.0, 3: 120.0}, 6) is None


@pytest.mark.parametrize("tonight, scored, scores, left", [
    ({"ATL": 0.0}, {1: 50.0, 2: 11.0}, (450.0, 391.0), {"ATL": 0.0}),   # settled plus tonight, what's left
    (None, {1: 50.0, 2: 11.0}, (400.0, 380.0), None),                   # no word on tonight's games
    ({}, {1: 0.0, 2: 0.0}, (400.0, 380.0), {}),                         # nothing has tipped yet
])
def test_the_projection_starts_from_the_live_score_beside_tonight_s_games(monkeypatch, tonight, scored, scores,
                                                                          left):
    from services import league_overview, lineup_read_service
    from services.espn_service import EspnService

    payload = {"status": {"currentMatchupPeriod": 6}, "teams": [],
               "settings": {"scoringSettings": {"scoringType": "H2H_POINTS"}},
               "schedule": [{"matchupPeriodId": 6, "home": {"teamId": 1, "totalPoints": 400.0, "totalPointsLive": 450.0},
                             "away": {"teamId": 2, "totalPoints": 380.0, "totalPointsLive": 391.0}}]}

    async def fetch(league_info, views):
        return payload

    async def direct(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    async def games(today):
        return tonight

    seen = {}

    async def capture(kind, league, weeks, today, league_info, **kwargs):
        seen["league"] = league
        return {"simulations": 0, "incomplete_weeks": [], "matchups": [], "teams": [], "in_playoffs": False,
                "engine": {"as_of": "2026-12-15"}}

    monkeypatch.setattr(league_overview, "standings", lambda payload, mine, categories: [
        {"league_team_id": t, "team_name": f"T{t}", "rank": t, "wins": 0, "losses": 0, "ties": 0} for t in (1, 2)])
    monkeypatch.setattr(lineup_read_service, "parse_espn_lineup",
                        lambda payload, team_name, espn_team_id: SimpleNamespace(entries=()))
    monkeypatch.setattr(EspnService, "fetch_league", staticmethod(fetch))
    monkeypatch.setattr(EspnService, "resolve_team", staticmethod(lambda info, teams: None))
    monkeypatch.setattr(lps, "run_db", direct)
    monkeypatch.setattr(lps, "rust_answer", capture)
    monkeypatch.setattr(lps, "value_players", lambda rosters, info, today: ((), None))
    monkeypatch.setattr(lps, "dated_calendar", lambda: tuple(WEEKS))
    monkeypatch.setattr(lps, "games_left_today", games)
    monkeypatch.setattr(lps, "tonight_scored", lambda rosters, info, today, started: scored)
    asyncio.run(lps.league_projection(_league_info(), today=MON))
    current = next(p for p in seen["league"].schedule if p.matchup == 6)
    assert (current.home_score, current.away_score) == scores
    assert seen["league"].today_left == left


def test_tonight_counts_the_starters_whose_game_has_started_off_our_box_scores(monkeypatch):
    from db.models.nba.live_player_stats import LivePlayerStats
    from services import matchup_days
    from services.player_value_service import PlayerValueService

    def entry(espn_id, team, slot_id):
        return SimpleNamespace(player_id=espn_id, pro_team=team, lineup_slot_id=slot_id)

    def row(espn_id, status, fpts):
        return SimpleNamespace(player=SimpleNamespace(espn_id=espn_id), game_status=status, fpts=fpts)

    rows = [row(1, 3, 40), row(2, 2, 15), row(3, 3, 30), row(4, 1, 0), row(5, 3, 22)]
    monkeypatch.setattr(LivePlayerStats, "get_live_stats_by_espn_ids", staticmethod(lambda ids, day: rows))
    monkeypatch.setattr(PlayerValueService, "scoring_for", staticmethod(lambda info: None))
    monkeypatch.setattr(matchup_days, "score_stat_row", lambda r, scoring: float(r.fpts))
    info = LeagueInfo(provider=FantasyProvider.ESPN, league_id=7, team_name="T", year=2027)
    rosters = [
        # C (5) final, PG (0) under way, a benched player (12) and one on IR (13) final
        (1, "Atlas", (entry(1, "ATL", 5), entry(2, "BOS", 0), entry(3, "ATL", 12), entry(5, "BOS", 13))),
        (2, "Bricks", (entry(4, "CHI", 5), entry(9, "DEN", 11))),          # still to tip; no row
    ]
    assert lps.tonight_scored(rosters, info, MON, frozenset({"ATL", "BOS"})) == {1: 55.0, 2: 0.0}
    # a game not read live (its box scores behind) counts none of its points: it's projected whole
    assert lps.tonight_scored(rosters, info, MON, frozenset({"ATL"})) == {1: 40.0, 2: 0.0}


def test_a_started_game_is_read_live_only_while_its_box_scores_keep_up():
    from datetime import datetime as dt
    now = dt(2026, 11, 23, 3, 0)                                      # UTC
    rows = [SimpleNamespace(game_id="g1", status=3, updated=now - timedelta(hours=2)),     # final
            SimpleNamespace(game_id="g2", status=2, updated=now - timedelta(minutes=2)),   # under way
            SimpleNamespace(game_id="g3", status=2, updated=now - timedelta(minutes=40))]  # pipeline stopped
    assert lps.fresh_game_ids(rows, now) == {"g1", "g2"}
    games = [SimpleNamespace(game_id="g1", home_team="ATL", away_team="BOS"),
             SimpleNamespace(game_id="g2", home_team="CHI", away_team="DEN"),
             SimpleNamespace(game_id="g3", home_team="MIA", away_team="NYK"),
             SimpleNamespace(game_id="g4", home_team="LAL", away_team="PHX")]               # no box scores yet
    left = {"ATL": 0.0, "BOS": 0.0, "CHI": 0.4, "DEN": 0.4, "MIA": 0.1, "NYK": 0.1, "LAL": 0.95, "PHX": 0.95}
    # the stopped and the unwritten games read whole, as if not started
    assert lps.read_live(left, games, {"g1", "g2"}) == {"ATL": 0.0, "BOS": 0.0, "CHI": 0.4, "DEN": 0.4}


def test_tonight_s_games_are_kept_to_those_with_fresh_box_scores(monkeypatch):
    from schemas.common import ApiStatus
    from services.games_service import GamesService

    game = lambda gid, home, away, status, start, period=None, clock=None: SimpleNamespace(
        game_id=gid, game_date="2026-11-22", home_team=home, away_team=away, status=status, period=period,
        game_clock=clock, start_time_et=start)
    games = [game("g1", "ATL", "BOS", "final", "19:00", 4, "PT00M00.00S"),
             game("g2", "MIA", "NYK", "in_progress", "20:00", 3, "PT06M00.00S"),
             game("g3", "CHI", "DEN", "scheduled", "22:00")]

    async def on_date(day):
        return SimpleNamespace(status=ApiStatus.SUCCESS, data=SimpleNamespace(games=games))

    async def direct(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    seen = {}

    def fresh(day, now_utc):
        seen["now_utc"] = now_utc
        return {"g1"}

    monkeypatch.setattr(GamesService, "get_games_on_date", staticmethod(on_date))
    monkeypatch.setattr(lps, "run_db", direct)
    monkeypatch.setattr(lps, "fresh_games", fresh)
    now = lps.EASTERN.localize(datetime(2026, 11, 22, 21, 0))
    # g2's box scores are behind, so it reads whole; g3 hasn't tipped
    assert asyncio.run(lps.games_left_today(MON, now)) == {"ATL": 0.0, "BOS": 0.0}
    assert seen["now_utc"] == datetime(2026, 11, 23, 2, 0)          # the box scores' clock: naive UTC
