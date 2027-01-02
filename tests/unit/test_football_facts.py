"""What football's weeks and tables say (services/sports/football.py), and the league they are of: its settings, a
lineup, a matchup, the days of a round. The league is invented (tests/football_league.py); no database, no provider."""

from __future__ import annotations

import asyncio
import datetime as dt
from types import SimpleNamespace

import pytest
from freezegun import freeze_time

from cv_core.sports import NBA, NFL
from schemas.common import FantasyProvider, LeagueInfo
from schemas.matchup import MatchupData, MatchupTeamResp
from services.desks import matchup_service, past_week_service, upcoming_week_service, week_desk
from services.numbers import stream_rank
from services.leagues.espn_service import EspnService
from services.leagues.lineup_read_service import parse_espn_lineup, slot_rows
from services.leagues.matchup_days import build_day
from services.desks.matchup_service import MatchupService
from services.numbers.matchup_whatif import counts
from services.leagues.providers.vocab import espn_injury_status
from services.scoring.providers.espn_settings import parse_espn_settings
from services.scoring.resolver import resolve_scoring
from services.sports import BASKETBALL, FOOTBALL, facts_for, facts_of
from services.sports.espn import StatRow
from services.sports.football import Football, _share_left, _status
from tests import football_league as fl

pytestmark = pytest.mark.unit

INFO = LeagueInfo(provider=FantasyProvider.ESPN, league_id=77, team_name="Mine", year=2026, sport="nfl")


@pytest.fixture(autouse=True)
def sunday():
    with freeze_time(fl.NOW):
        yield


@pytest.fixture
def tables(monkeypatch):
    """`nfl.*` with the week's games and nobody's line: what players did comes with the league."""
    monkeypatch.setattr(Football, "games", lambda self, days: fl.games(days))
    monkeypatch.setattr(Football, "box_scores", lambda self, ids, days: {})


def league():
    parsed = parse_espn_settings(fl.payload(), NFL)
    return SimpleNamespace(
        sport="nfl", scoring_type=parsed.scoring_type, category_win_mode=None, categories=[],
        point_weights=parsed.point_weights, position_weights=parsed.position_weights,
        settings_synced_at=dt.datetime(2026, 12, 1))


# ---- a week is a lineup day, filed under its Tuesday -------------------------------------------


def test_a_league_without_a_sport_is_basketballs():
    assert facts_of(None) is BASKETBALL
    assert facts_of(SimpleNamespace(sport="nfl")) is FOOTBALL
    assert facts_for("nfl").sport is NFL and facts_for(NBA) is BASKETBALL


def test_a_week_is_one_lineup_day():
    assert FOOTBALL.today() == fl.WEEK_17
    assert (FOOTBALL.period_of(fl.WEEK_17), FOOTBALL.day_of(17), FOOTBALL.day_name(fl.WEEK_17)) == (17, fl.WEEK_17, "Wk 17")
    assert FOOTBALL.days(fl.WEEK_16, fl.WEEK_17) == [fl.WEEK_16, fl.WEEK_17]


@pytest.mark.parametrize("first, last, steps", [
    (fl.WEEK_16, fl.WEEK_16, 0), (fl.WEEK_16, fl.WEEK_17, 1), (fl.WEEK_17, fl.WEEK_16, -1),
    (fl.WEEK_16, dt.date(2027, 1, 5), 2),
])
def test_steps_count_lineup_days_not_calendar_ones(first, last, steps):
    assert FOOTBALL.steps(first, last) == steps


def test_basketballs_steps_are_days():
    assert BASKETBALL.steps(dt.date(2026, 12, 22), dt.date(2026, 12, 29)) == 7


def test_a_players_slots_are_the_ones_that_score():
    assert FOOTBALL.seats(["RB", "FLEX", "BE", "IR"]) == ["RB", "FLEX"]


# ---- a game, as it stands ----------------------------------------------------------------------


@pytest.mark.parametrize("status, minutes_ago, stands", [
    (1, -30, 1),                # not kicked off
    (1, 0, 2),                  # kicked off, and the table hasn't heard
    (1, 239, 2), (1, 241, 3),
    (2, 300, 2), (3, 10, 3),    # the table's own word stands
])
def test_a_game_nobody_has_reported_goes_by_its_kickoff(status, minutes_ago, stands):
    now = dt.datetime(2027, 1, 3, 18, tzinfo=dt.timezone.utc)
    assert _status(SimpleNamespace(status=status, kickoff_at=now - dt.timedelta(minutes=minutes_ago)), now) == stands


@pytest.mark.parametrize("status, period, clock, left", [
    (2, 1, "15:00", 1.0), (2, 2, "0:00", 0.5), (2, 3, "7:30", 0.375), (2, 4, "0:00", 0.0),
    (2, 5, "8:00", 0.0),                                        # overtime counts as none
    (2, None, None, 0.5), (2, 2, None, 0.5), (3, 4, "0:00", 0.0),
])
def test_the_share_of_a_game_still_to_play(status, period, clock, left):
    assert _share_left(fl.game("SF", "CIN", fl.SUNDAY, dt.time(13), status, period, clock)) == left


def test_only_a_started_games_share_is_told(tables):
    assert FOOTBALL.shares_left(fl.WEEK_17) == {"NYJ": 0.0, "BUF": 0.0, "SF": 0.375, "CIN": 0.375, "DAL": 0.25, "PHI": 0.25}


# ---- what ESPN's own read of the league says ---------------------------------------------------


def test_a_players_weeks_come_with_the_league():
    sent = FOOTBALL.sent_by(fl.MINE[0]["playerPoolEntry"]["player"])
    assert set(sent) == {fl.WEEK_16, fl.WEEK_17}               # and not ESPN's projection of week 17
    assert sent[fl.WEEK_17].line == {"pass_yds": 150, "pass_td": 2} and sent[fl.WEEK_17].official == 14.0


def test_last_seasons_week_17_is_not_this_ones():
    old = {"id": 1, "stats": [{**fl.week(17, {"3": 300}, 12.0), "seasonId": 2025}]}
    assert FOOTBALL.sent_by(old) == {}


def test_a_side_is_settled_up_to_the_week_under_way():
    side = fl.side(1, 88.0, w16=62.0, w17=26.0)
    assert (FOOTBALL.settled(side, 17), FOOTBALL.scored(side, 17)) == (62.0, 26.0)
    assert FOOTBALL.settled(side, 16) == 0.0 and FOOTBALL.settled(side, None) is None
    assert BASKETBALL.settled(side, 17) is None                 # ours is the morning's snapshot


def test_a_matchup_can_turn_on_a_hundredth():
    from services.numbers import league_projection_service as projections

    payload = {"status": {"currentMatchupPeriod": 15, "latestScoringPeriod": 17}, "schedule": [{
        "matchupPeriodId": 15, "home": fl.side(1, 0, w16=62.04, w17=26.7), "away": fl.side(2, 0, w16=62.02, w17=26.7)}]}
    assert projections.settled_scores(payload, FOOTBALL) == {1: 62.04, 2: 62.02}
    assert FOOTBALL.score_decimals == 2 and projections.BASKETBALL.score_decimals == 1


def test_a_week_is_worth_what_espn_counted_and_else_what_we_count():
    scoring = resolve_scoring(league())
    line = {"rec": 6, "rec_yds": 60}
    assert FOOTBALL.points(StatRow(103, line), scoring, "WR") == 9.0
    assert FOOTBALL.points(StatRow(103, line), scoring, "TE") == 12.0             # paid a full point for a catch
    assert FOOTBALL.points(StatRow(103, line, official=12.5), scoring, "TE") == 12.5


# ---- the league's settings, and a lineup -------------------------------------------------------


def test_the_leagues_settings_are_read_by_its_sport():
    parsed = parse_espn_settings(fl.payload(), NFL)
    assert (parsed.sport, parsed.scoring_type, parsed.unsupported, parsed.warnings) == ("nfl", "points", [], [])
    assert parsed.roster_slots == {"QB": 1, "RB": 2, "WR": 2, "TE": 1, "FLEX": 1, "D/ST": 1, "K": 1, "BE": 6, "IR": 1}
    assert parsed.position_limits == {"QB": 4, "D/ST": 0}
    assert parsed.point_weights["pass_yds"] == 0.04 and parsed.point_weights["rec"] == 0.5
    assert parsed.position_weights["TE"]["rec"] == 1.0 and set(parsed.position_weights) == {"TE"}


def test_a_category_scoring_type_is_said_to_be_read_as_points():
    body = fl.payload()
    body["settings"]["scoringSettings"]["scoringType"] = "H2H_CATEGORY"
    parsed = parse_espn_settings(body, NFL)
    assert parsed.scoring_type == "points" and "read as points leagues" in parsed.warnings[0]


def test_a_lineup_is_drawn_in_footballs_order():
    parsed = parse_espn_lineup(fl.payload(), team_name="Mine", sport=NFL)
    assert [(e.player_id, e.lineup_slot_id, e.pro_team, e.lineup_locked) for e in parsed.entries[:3]] == [
        (101, 0, "SF", True), (102, 2, "KC", False), (103, 6, "BUF", True)]
    assert [(s.slot, s.count) for s in slot_rows(parsed.slot_counts, NFL)] == [
        ("QB", 1), ("RB", 2), ("WR", 2), ("TE", 1), ("FLEX", 1), ("D/ST", 1), ("K", 1), ("BE", 6), ("IR", 1)]
    assert parsed.acquisitions.limit is None and parsed.acquisitions.matchup_used == 1


# ---- the matchup, live -------------------------------------------------------------------------


@pytest.fixture
def espn(monkeypatch, tables):
    """The league as ESPN answers, everybody expected to score ten points a week."""
    async def run_db(_name, fn, *args, **kwargs):
        return resolve_scoring(league()) if fn.__name__ == "resolve_scoring_for_team" else fn(*args, **kwargs)

    async def prices(_info, ids, *, days=(), **_):
        started = {101, 103, 104, 202, -16004}                  # nothing is left of a finished game, half of one that is on
        each = {i: SimpleNamespace(per_game=10.0, nights=[5.0 if i in started else 10.0]) for i in ids}
        return stream_rank.RosterPrices("fpts", {i: i for i in ids}, each)

    async def provider_get(_provider, _url, **_):
        return fl.payload()

    async def matchup(_user, _team, avg_window="season", ahead=None, league_now=None):
        return await EspnService.get_matchup_data(INFO, avg_window, resolve_scoring(league()), ahead)

    monkeypatch.setattr("services.leagues.espn_service.run_db", run_db)
    monkeypatch.setattr("services.leagues.espn_service.provider_get", provider_get)
    monkeypatch.setattr(stream_rank, "roster_prices", prices)
    monkeypatch.setattr(matchup_service, "run_db", run_db)
    monkeypatch.setattr(MatchupService, "get_matchup_by_team_id", staticmethod(matchup))


def by_id(team):
    return {p.player_id: p for p in team.roster}


def test_a_matchup_of_two_weeks(espn):
    md = asyncio.run(EspnService.get_matchup_data(INFO, scoring=resolve_scoring(league()))).data
    assert (md.sport, md.matchup_period, md.matchup_period_start, md.matchup_period_end) == ("nfl", 15, "2026-12-22", "2026-12-29")
    # last week is settled; the week under way is laid on top of it, live
    assert (md.your_team.current_score, md.opponent_team.current_score) == (62.0, 50.5)
    # and only the starters are expected to add to it: QB 5, RB 10, TE 5
    assert md.your_team.projected_score == 82.0
    mine = by_id(md.your_team)
    assert [mine[i].lineup_slot for i in (101, 102, 103, 104)] == ["QB", "RB", "TE", "BE"]
    assert mine[103].position == "TE" and mine[103].nba_player_id == 103


def test_the_live_matchup_lays_the_week_over_the_last_one(espn, league_at):
    data = asyncio.run(MatchupService.get_live_matchup_by_team_id(1, 1)).data
    mine, theirs = by_id(data.your_team), by_id(data.opponent_team)
    # 62 settled, his 14 and the tight end's 12; the bench's 12 don't count
    assert (data.your_team.current_score, data.opponent_team.current_score) == (88.0, 53.5)
    assert (mine[101].live.live_fpts, mine[101].live.game_status, mine[101].live.period, mine[101].live.game_clock) == (14.0, 2, 3, "7:30")
    assert mine[101].live.stats == {"pass_yds": 150, "pass_td": 2}
    assert mine[102].live is None                               # tonight's
    assert mine[103].live.game_status == 3 and mine[104].live.live_fpts == 12.0
    # his game is on and he has done nothing yet: a line of nothing, not no line
    assert (theirs[202].live.live_fpts, theirs[202].live.game_status) == (0.0, 2)
    # each game on a day of its own
    assert (mine[101].opponent, mine[101].game_time_et, mine[101].game_date) == ("vs CIN", "13:00:00", "2027-01-03")
    assert (mine[103].opponent, mine[103].game_date) == ("@ NYJ", "2026-12-31")


def test_a_weeks_bench_is_not_in_the_chance():
    who = [SimpleNamespace(lineup_slot=slot, injured=False) for slot in ("QB", "FLEX", "BE", "IR")]
    assert [counts(p, FantasyProvider.ESPN, NFL) for p in who] == [True, True, False, False]
    assert counts(who[2], FantasyProvider.ESPN)                 # a day's bench plays the next


# ---- the weeks behind and ahead ----------------------------------------------------------------


def test_finished_weeks_come_from_espns_schedule():
    weeks = past_week_service.scheduled_finals(past_week_service.scheduled(fl.payload(), 1, FOOTBALL),
                                               resolve_scoring(league()), FOOTBALL)
    assert [w.matchup_period for w in weeks] == list(range(1, 15))              # the round under way isn't one
    first, last = weeks[0], weeks[-1]
    assert (first.start_date, first.end_date, first.days, first.opponent_team_name) == ("2026-09-08", "2026-09-08", 1, "Third")
    assert (first.final.your_score, first.final.opponent_score, first.final.result, first.final.score_source) == (
        101.0, 100.5, "win", "provider")
    assert (last.start_date, last.end_date, last.days) == ("2026-12-08", "2026-12-15", 2)
    assert all(w.stored_days == w.days for w in weeks)                          # ESPN has every lineup of theirs


def test_a_final_is_told_to_the_hundredth():
    body = fl.payload()
    body["schedule"][0] = {**body["schedule"][0], "home": fl.side(1, 100.04), "away": fl.side(3, 100.02)}
    final = past_week_service.scheduled_finals(past_week_service.scheduled(body, 1, FOOTBALL), resolve_scoring(league()),
                                               FOOTBALL)[0].final
    assert (final.your_score, final.opponent_score, final.result) == (100.04, 100.02, "win")


def test_the_weeks_ahead_are_the_leagues_own():
    body = fl.payload()
    body["status"] = {"currentMatchupPeriod": 13, "latestScoringPeriod": 13}
    body["schedule"][13] = {**body["schedule"][13], "winner": "UNDECIDED"}
    ahead = upcoming_week_service.upcoming(body, 1, FOOTBALL)
    assert [(w.matchup_period, w.start_date, w.end_date, w.opponent_team_name, w.playoffs) for w in ahead] == [
        (14, "2026-12-08", "2026-12-15", "Fourth", True), (15, "2026-12-22", "2026-12-29", "Theirs", True)]


def test_a_list_of_free_agents_is_counted_from_the_rounds_first_week():
    pool = week_desk.pool_of([{"player_id": 9, "game_days": [0]}])

    def a_week(sport):
        body = {"week": {"sport": sport, "matchup_period_start": "2026-12-22", "days": [
            {"date": "2026-12-22", "day_index": 0}, {"date": "2026-12-29", "day_index": 1}]},
                "boards": [], "live": None, "matchup": None}
        return SimpleNamespace(body=body)

    assert week_desk.in_week(a_week("nfl"), pool)["rows"][0]["game_days"] == [1]
    assert week_desk.in_week(a_week("nba"), pool) is pool


def test_the_second_week_of_a_round_is_its_second_day():
    """What indexes a matchup's days counts lineup days: seven days on is one step in football, seven in basketball."""
    side = MatchupTeamResp(team_name="Ours", team_id=1, current_score=0, projected_score=0, roster=[])
    md = MatchupData(sport="nfl", matchup_period=15, matchup_period_start="2026-12-22", matchup_period_end="2026-12-29",
                     your_team=side, opponent_team=side, projected_winner="Ours", projected_margin=0)
    first, second = dt.date(2026, 12, 22), dt.date(2026, 12, 29)

    def index(sport):
        scoring = SimpleNamespace(sport=sport, is_categories=False, format="points", strategy=None)
        return build_day(md, second, first, first, {}, [], lambda p: None, scoring).day_index
    assert (index(NFL), index(NBA)) == (1, 7)


def test_a_defense_has_no_injury():
    """ESPN keeps no status for a defense: his roster entry says NORMAL, which is no injury."""
    assert espn_injury_status({}, {"injuryStatus": "NORMAL"}) is None
    assert espn_injury_status({"injuryStatus": "OUT"}, {"injuryStatus": "NORMAL"}) == "OUT"
    assert espn_injury_status({}, {"injuryStatus": "OUT"}) == "OUT"
