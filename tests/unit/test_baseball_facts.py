"""A baseball league read whole: ESPN's answer (an invented league, tests/baseball_league.py) through the matchup,
the live matchup, the days of its week, the board and the weeks behind it, in points and in categories."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from types import SimpleNamespace

import pytest
from freezegun import freeze_time

from api.deps import OwnedTeamContext
from cv_core.errors import BadRequestError
from cv_core.sports import MLB
from schemas.common import FantasyProvider, LeagueInfo
from services.numbers import fantasy_client, matchup_whatif, stream_rank, streamer_service
from services.leagues import lineup_read_service, lineup_snapshot_service
from services.desks import matchup_history_service, matchup_service, past_week_service
from services.moves.day_plan import request as day_request
from services.leagues.espn_service import EspnService
from services.leagues.lineup_read_service import LineupReadService
from services.desks.matchup_service import MatchupService
from services.scoring import limits
from services.scoring.models import Counts
from services.scoring.providers.espn_settings import parse_espn_settings
from services.scoring.resolver import resolve_scoring
from services.sports import BASEBALL, ON_OFFER
from services.sports.baseball import Baseball
from services.sports.espn import FINAL, ON, TO_COME, StatRow
from tests import baseball_league as bl

pytestmark = pytest.mark.unit

INFO = LeagueInfo(provider=FantasyProvider.ESPN, league_id=78, team_name="Mine", year=2026, sport="mlb", espn_team_id=1)


@pytest.fixture(autouse=True)
def saturday():
    with freeze_time(bl.NOW):
        yield


def league(kind):
    parsed = parse_espn_settings(bl.payload(kind), MLB)
    return SimpleNamespace(
        sport="mlb", scoring_type=parsed.scoring_type, category_win_mode=parsed.category_win_mode,
        categories=[{"key": c.key, "label": c.label, "higher_is_better": c.higher_is_better, "is_rate": c.is_rate,
                     "numerator": c.numerator, "denominator": c.denominator} for c in parsed.categories],
        point_weights=parsed.point_weights, position_weights={}, raw_settings=parsed.raw_settings,
        matchup_periods=parsed.matchup_periods, settings_synced_at=dt.datetime(2026, 5, 1))


@pytest.fixture
def espn(monkeypatch, league_at):
    """The league as ESPN answers it, and `mlb.*` with the day's games and the box scores `lines`."""
    at = SimpleNamespace(kind="points", asked=[], lines={}, history={})

    def scoring(*_args, **_kwargs):
        return resolve_scoring(league(at.kind))

    async def run_db(_name, fn, *args, **kwargs):
        return scoring() if fn.__name__ == "resolve_scoring_for_team" else fn(*args, **kwargs)

    async def provider_get(_provider, _url, *, params, **more):
        at.asked.append((params, more.get("headers")))
        period = params.get("scoringPeriodId")
        body = bl.payload(at.kind)
        if period in at.history:
            for team, entries in zip(body["teams"], at.history[period]):
                team["roster"]["entries"] = entries
        return body

    async def prices(_info, ids, *, days=(), **_):
        each = {i: SimpleNamespace(per_game=6.0, nights=[3.0]) for i in ids}
        return stream_rank.RosterPrices("fpts", {i: i for i in ids}, each)

    async def matchup(_user, _team, avg_window="season", ahead=None, league_now=None):
        return await EspnService.get_matchup_data(INFO, avg_window, scoring(), ahead)

    async def credentials(_team_id):
        return INFO

    for module in (matchup_service, lineup_read_service, lineup_snapshot_service, matchup_history_service,
                   matchup_whatif, past_week_service, streamer_service):
        monkeypatch.setattr(module, "run_db", run_db)
    monkeypatch.setattr("services.leagues.espn_service.run_db", run_db)
    monkeypatch.setattr("services.leagues.espn_service.provider_get", provider_get)
    monkeypatch.setattr(matchup_history_service, "resolve_scoring_for_team", scoring)
    monkeypatch.setattr(past_week_service, "resolve_scoring_for_team", scoring)
    monkeypatch.setattr(matchup_history_service.TeamService, "credentials_for", staticmethod(credentials))
    monkeypatch.setattr(stream_rank, "roster_prices", prices)
    monkeypatch.setattr(MatchupService, "get_matchup_by_team_id", staticmethod(matchup))
    monkeypatch.setattr(Baseball, "games", lambda self, days: bl.games(days))
    monkeypatch.setattr(Baseball, "_named_to_start", lambda self, days: bl.named_to_start(days))
    monkeypatch.setattr(Baseball, "averages", lambda self, ids, days=None: {
        102: Counts(ab=4.0, h=1.0, r=0.5, k=9.0), 107: Counts(gs=0.2, outs=4.0, k=1.0, er=0.5)})
    monkeypatch.setattr(Baseball, "box_scores", lambda self, ids, days: {
        key: row for key, row in at.lines.items() if key[0] in ids and key[1] in days})
    return at


def by_id(team):
    return {p.player_id: p for p in team.roster}


def live():
    return asyncio.run(MatchupService.get_live_matchup_by_team_id(1, 1)).data


# ---- what a league's settings say --------------------------------------------------------------


def test_a_league_can_be_read_and_not_added_yet():
    assert MLB not in ON_OFFER


def test_a_limit_is_so_much_for_each_day_and_a_minimum_for_the_whole_matchup():
    settings = bl.settings()
    most, least = limits.most_of(settings, MLB), limits.least_of(settings, MLB)
    assert (most.stat, most.over(7), most.over(14)) == ("gs", 12.0, 24.0)
    assert (least.stat, least.amount) == ("outs", 90.0)


@pytest.mark.parametrize("change", [
    lambda s: s["scoringSettings"].update(scoringType="ROTO"),
    lambda s: s["scoringSettings"].update(statQualificationMinimum=None) or s["rosterSettings"].pop("lineupSlotStatLimits"),
])
def test_a_league_without_them_has_none(change):
    settings = bl.settings()
    change(settings)
    assert (limits.most_of(settings, MLB), limits.least_of(settings, MLB)) == (None, None)


def test_a_category_nothing_here_reads_is_named():
    body = bl.payload("categories")
    body["settings"]["scoringSettings"]["scoringItems"].append({"statId": 72, "points": 1.0})
    assert parse_espn_settings(body, MLB).unsupported == ["espn:72:errors"]


# ---- the matchup -------------------------------------------------------------------------------


def test_a_matchup_says_what_each_side_has_left_of_its_starts(espn):
    md = asyncio.run(EspnService.get_matchup_data(INFO, scoring=resolve_scoring(league("points")))).data
    assert (md.sport, md.matchup_period, md.matchup_period_start, md.matchup_period_end) == ("mlb", 6, "2026-05-04", "2026-05-10")
    # his start on the bench is none, and neither is the one of the man who hits today
    assert (md.limit.most, md.limit.you.before, md.limit.you.today) == (12.0, 10.0, 1.0)
    assert (md.limit.opponent.before, md.limit.opponent.today) == (12.0, 1.0)
    assert md.minimum is None                               # a points league asks for no innings
    # what is settled, without today's
    assert (md.your_team.current_score, md.opponent_team.current_score) == (145.0, 160.0)
    mine = by_id(md.your_team)
    assert [mine[i].lineup_slot for i in (101, 104, 105, 108, 109)] == ["C", "SP", "BE", "UTIL", "IR"]
    assert mine[102].games_remaining == BASEBALL.games_left("CLE", (bl.MONDAY, bl.SUNDAY), under_way=True)


def test_a_category_projection_adds_only_what_counts_in_a_slot(espn):
    espn.kind = "categories"
    md = asyncio.run(EspnService.get_matchup_data(INFO, scoring=resolve_scoring(league("categories")))).data
    games = by_id(md.your_team)
    projected = {i.key: i.you for i in md.projected_category_comparison.items}
    assert projected["r"] == 20 + 0.5 * games[102].games_remaining
    assert projected["k"] == 40 + 1.0 * games[107].games_remaining          # a hitter's nine strikeouts aren't pitching


# ---- the matchup, live -------------------------------------------------------------------------


def test_the_live_matchup_lays_the_day_over_what_is_settled(espn):
    data = live()
    mine, theirs = by_id(data.your_team), by_id(data.opponent_team)
    # catcher 1 + 4 + 1 + 2, shortstop 1 + 1, starter 6 + 3 - 2, and one single of the man at UTIL
    assert data.your_team.current_score == 145.0 + 8 + 2 + 7 + 1
    assert mine[108].live.live_fpts == 1.0                          # ESPN's 22 are of his pitching too
    assert mine[105].live.live_fpts == 26.0                         # on the bench: shown, not counted
    assert (mine[102].opponent, mine[102].live.game_status) == ("vs MIN x2", ON)
    assert (mine[101].live.game_status, mine[106].live, mine[106].opponent) == (FINAL, None, "vs SEA")
    assert (theirs[202].live.game_status, theirs[202].live.live_fpts) == (ON, 0.0)
    # two games of a day are one line
    assert theirs[203].live.stats["ab"] == 5 and theirs[203].live.stats["r"] == 2
    assert [i for i, p in {**mine, **theirs}.items() if p.starts] == [104, 105, 107, 201]


def test_a_start_past_the_limit_counts_nothing(espn):
    """The opponent began the day with all twelve used: his starter's 18 points stay out."""
    data = live()
    assert data.opponent_team.current_score == 160.0 + (1 + 1 + 4 + 1 + 1)
    assert (data.limit.you.today, data.limit.opponent.today) == (1.0, 0.0)
    assert by_id(data.opponent_team)[201].live.live_fpts == 18.0


def test_todays_starts_are_none_of_next_weeks(espn):
    md = asyncio.run(EspnService.get_matchup_data(INFO, scoring=resolve_scoring(league("points")), ahead=7)).data
    assert (md.matchup_period_start, md.limit.you.before, md.limit.you.today) == ("2026-05-11", 0.0, 0.0)


def test_rates_and_innings_move_with_the_games(espn):
    espn.kind = "categories"
    data = live()
    you, opponent = data.your_team.categories, data.opponent_team.categories
    assert (you.totals["r"], you.totals["hr"], you.totals["k"]) == (22.0, 6.0, 43.0)
    assert you.totals["avg"] == pytest.approx((50 + 4) / (200 + 4 + 4 + 2 + 3), abs=1e-4)
    assert you.totals["era"] == pytest.approx(27 * 6 / 66, abs=1e-4)
    assert opponent.totals["k"] == 60.0 and opponent.totals["era"] == 4.5       # his start came after the limit
    assert (data.minimum.least, data.minimum.you, data.minimum.opponent) == (90.0, 66.0, 120.0)
    assert data.minimum.loses == ["k", "sv", "era"]


def test_what_is_left_of_a_day_goes_by_what_a_player_does(espn):
    data = live()
    left = {p.player_id: p._left for team in (data.your_team, data.opponent_team) for p in team.roster}
    game = 1 - 50 / 165                                             # 50 minutes since the first pitch
    assert (left[101], left[106], left[107]) == (0.0, None, None)   # over, and not begun
    assert left[102] == 0.5                                         # one of his two games is over
    assert left[103] == pytest.approx(game)
    assert left[104] == pytest.approx(1 - (1 - game) / 0.6)         # a starter is done sooner
    assert left[201] == 0.0                                         # he started the first of his team's two
    second = SimpleNamespace(player_id=210, position="SP", team="CLE")
    assert BASEBALL.work_left([second], bl.TODAY, {}) == {210: 1.0}  # and he starts the second
    assert left[202] == 1.0                                         # a reliever comes in at the end
    in_already = {202: StatRow(202, {"p_g": 1})}                    # and only once
    assert BASEBALL.work_left([SimpleNamespace(player_id=202, position="RP", team="SF")], bl.TODAY, in_already) == {202: 0.0}


# ---- the chance to win -------------------------------------------------------------------------


@pytest.fixture
def asked(monkeypatch, espn):
    """What the features service is asked, and an answer that says nothing."""
    bodies = []

    async def ask(body, _ctx):
        bodies.append(body)
        return None

    async def scoring(*_):
        found = resolve_scoring(league(espn.kind))
        return fantasy_client.scoring_body(found)

    monkeypatch.setattr(matchup_whatif, "_ask", ask)
    monkeypatch.setattr(matchup_whatif, "_scoring", scoring)
    return bodies


def test_the_chance_is_asked_with_the_limit_the_innings_and_the_games_left(asked, espn):
    espn.kind = "categories"
    asyncio.run(matchup_whatif.projection(live(), INFO, 1, caller="test", live=True))
    (body,) = asked
    assert (body["sport"], body["start"], body["today"], body["last_day"]) == ("mlb", "2026-05-04", "2026-05-09", 6)
    assert body["limit"] == [{"stat": "gs", "most": 12.0, "before": 10.0, "today": 1.0},
                             {"stat": "gs", "most": 12.0, "before": 12.0, "today": 0.0}]
    assert body["minimum"] == {"stat": "outs", "least": 90.0, "so_far": [66.0, 120.0], "loses": ["k", "sv", "era"]}
    mine = {p["player_id"]: p for p in body["you"]}
    assert mine[101]["game_days"] == [6]                            # today's is over
    assert (mine[102]["game_days"], mine[102]["tonight_left"]) == ([5, 6], 0.5)
    assert mine[106]["game_days"] == [5, 6] and not mine[109]["counts"]


# ---- the days of the week ----------------------------------------------------------------------


def test_past_days_are_read_from_espns_history_once(espn):
    starter = bl.entry(104, bl.SP, 14, "LAD")
    espn.history = {41: [[starter], [bl.entry(201, bl.SP, 14, "MIN")]]}
    espn.lines = {(104, bl.MONDAY): StatRow(104, {"gs": 1, "outs": 21, "k": 7})}
    md = asyncio.run(EspnService.get_matchup_data(INFO, scoring=resolve_scoring(league("points")))).data
    espn.asked.clear()
    week = asyncio.run(MatchupService.weekly_of(1, md)).data
    assert sorted(params["scoringPeriodId"] for params, _ in espn.asked) == [41, 42, 43, 44, 45]
    monday, today, sunday = week.days[0], week.days[5], week.days[6]
    assert [(p.player_id, p.lineup_slot, p.fpts) for p in monday.your_team.roster] == [(104, "SP", 28.0)]
    assert monday.your_team.total_fpts == 28.0
    assert today.day_type == "today" and by_id(today.your_team)[101].fpts == 8.0
    assert {p.player_id for p in sunday.your_team.roster if p.starts} == {105}
    asyncio.run(MatchupService.weekly_of(1, md))
    assert len(espn.asked) == 5                                     # kept


def test_todays_total_leaves_out_the_bench(espn):
    md = asyncio.run(EspnService.get_matchup_data(INFO, scoring=resolve_scoring(league("points")))).data
    today = asyncio.run(MatchupService.weekly_of(1, md)).data.days[5].your_team
    assert (by_id(today)[105].lineup_slot, by_id(today)[105].fpts) == ("BE", 26.0)
    assert 160.0 - 15.0 + today.total_fpts == live().your_team.current_score


def test_a_day_is_read_again_while_espn_may_still_correct_it(espn, monkeypatch):
    def monday(hits):
        espn.history = {41: [[bl.entry(101, bl.C, 0, "BOS", bl.game_line(41, h=hits, _total=float(hits)))], []]}
        found = asyncio.run(lineup_snapshot_service._finished_day(INFO, {1: "Mine"}, bl.MONDAY))
        return found[1].players[0]._sent[bl.MONDAY].official

    assert monday(1) == 1.0 and monday(2) == 1.0
    with freeze_time(bl.NOW + dt.timedelta(hours=2)):
        assert monday(2) == 2.0
        with monkeypatch.context() as down:
            down.setattr("services.leagues.espn_service.provider_get", None)
            down.setattr(lineup_snapshot_service, "FRESH", dt.timedelta(0))
            assert monday(3) == 2.0                              # the one kept, when ESPN can't be read
    with freeze_time(bl.NOW + dt.timedelta(days=20)):
        assert monday(3) == 3.0
    with freeze_time(bl.NOW + dt.timedelta(days=30)):
        assert monday(4) == 3.0                                  # settled


def test_a_day_that_begins_with_no_starts_left_counts_no_more_of_them(espn):
    md = asyncio.run(EspnService.get_matchup_data(INFO, scoring=resolve_scoring(league("points")))).data
    today = asyncio.run(MatchupService.weekly_of(1, md)).data.days[5]
    his = by_id(today.opponent_team)
    assert (his[201].fpts, his[201].over_limit, his[203].over_limit) == (18.0, True, False)
    assert today.opponent_team.total_fpts == 8.0
    assert not any(p.over_limit for p in today.your_team.roster)


# ---- the weeks behind --------------------------------------------------------------------------


@pytest.fixture
def team(monkeypatch):
    async def info(_team):
        return INFO

    monkeypatch.setattr(past_week_service, "load_owned_league_info", info)
    league_info = json.dumps({"provider": "espn", "league_id": 78, "team_name": "Mine", "year": 2026, "sport": "mlb"})
    return lambda kind: OwnedTeamContext(7, 42, league_info, 1, league(kind))


def test_finished_weeks_have_espns_own_finals(espn, team):
    (week,) = asyncio.run(past_week_service.PastWeekService.weeks(team("points"))).data.weeks
    assert (week.matchup_period, week.start_date, week.end_date, week.days, week.opponent_team_name) == (
        5, "2026-04-27", "2026-05-03", 7, "Third")
    assert (week.final.your_score, week.final.opponent_score, week.final.result, week.final.score_source) == (
        198.5, 210.0, "loss", "provider")
    params, headers = espn.asked[-1]
    assert params["rosterForTeamId"] == [1] and "filterTeamIds" in headers["x-fantasy-filter"]


def test_a_close_final_keeps_its_decimals_and_espns_winner(espn, team, monkeypatch):
    week_5 = {"home": bl.side(3, 100.04), "away": bl.side(1, 100.02)}
    monkeypatch.setitem(bl.WEEK_5, "home", week_5["home"])
    monkeypatch.setitem(bl.WEEK_5, "away", week_5["away"])
    (week,) = asyncio.run(past_week_service.PastWeekService.weeks(team("points"))).data.weeks
    assert (week.final.your_score, week.final.opponent_score, week.final.result) == (100.0, 100.0, "loss")


def test_a_side_short_of_its_innings_has_lost_its_pitching(espn, team):
    espn.kind = "categories"
    (week,) = asyncio.run(past_week_service.PastWeekService.weeks(team("categories"))).data.weeks
    final = week.final
    era = next(i for i in final.category_comparison.items if i.key == "era")
    assert (era.you, era.opp, era.winner) == (1.5, 4.0, "opp")
    assert (final.your_score, final.opponent_score, final.category_comparison.ties, final.result) == (1.0, 4.0, 1, "loss")


def test_a_finished_week_opens_on_the_lineups_that_counted(espn, team):
    # ESPN's own points of a line, which can pay for what ours doesn't hold, and one of the day before
    theirs = bl.entry(203, bl.CF, 5, "MIN", bl.game_line(33, r=9, _total=9.0), bl.game_line(34, r=2, _total=2.5))
    espn.history = {34: [[bl.entry(101, bl.C, 0, "BOS"), bl.entry(105, bl.SP, 16, "BOS")], [], [theirs]]}
    first = dt.date(2026, 4, 27)
    espn.lines = {(101, first): StatRow(101, {"hr": 1, "r": 1}), (105, first): StatRow(105, {"gs": 1, "outs": 9}),
                  (203, first): StatRow(203, {"r": 1})}
    week = asyncio.run(past_week_service.PastWeekService.week(team("points"), 5)).data
    assert (week.sport, week.matchup_period, len(week.days), {d.day_type for d in week.days}) == ("mlb", 5, 7, {"past"})
    day = week.days[0]
    assert (day.your_team.total_fpts, day.opponent_team.total_fpts) == (5.0, 2.5)
    assert (day.your_team.team_name, day.opponent_team.team_name) == ("Mine", "Third")
    assert (week.final.your_score, week.final.opponent_score) == (198.5, 210.0)


def test_a_week_under_way_isnt_a_finished_one(espn, team):
    with pytest.raises(BadRequestError) as refused:
        asyncio.run(past_week_service.PastWeekService.week(team("points"), 6))
    assert refused.value.error_code == "WEEK_NOT_FINISHED"


# ---- the board, the day's plan and pickups -----------------------------------------------------


def board(period=None):
    return asyncio.run(LineupReadService.read(1, INFO, with_values=False, scoring_period_id=period))


def test_a_board_says_who_starts_and_what_is_left_of_the_limit(espn):
    state = board()
    players = {p.player_id: p for p in state.players}
    assert [p.player_id for p in state.players if p.starts] == [104, 105, 107]
    assert (players[102].opponent, players[102].game_time_et, players[102].game_started) == ("vs MIN x2", "13:10", True)
    assert state.limit.model_dump(exclude={"last_day"}) == {"stat": "gs", "label": "GS", "most": 12.0, "before": 10.0, "today": 1.0}
    assert state.limit.last_day == bl.SUNDAY
    params, headers = espn.asked[0]
    assert "mMatchupScore" in params["view"] and "filterCurrentMatchupPeriod" in headers["x-fantasy-filter"]


@pytest.mark.parametrize("period, before", [(47, 11.0), (48, 0.0)])
def test_tomorrows_board_has_todays_starts_and_next_weeks_has_none(espn, period, before):
    # tomorrow the one who started today sits, and today's bench starter is in
    espn.history = {47: [[bl.entry(104, bl.SP, 16, "LAD", bl.game_line(bl.PERIOD, gs=1, outs=6)),
                          bl.entry(105, bl.SP, 14, "BOS", bl.game_line(bl.PERIOD, gs=1, outs=18)),
                          bl.entry(107, bl.SP, 14, "HOU", bl.game_line(bl.PERIOD, gs=1, outs=3))]]}
    limit = board(period).limit
    assert (limit.before, limit.today, limit.most) == (before, 0.0, 12.0)
    assert [params["scoringPeriodId"] for params, _ in espn.asked] == [period, bl.PERIOD][:2 if before else 1]


def test_the_days_plan_is_asked_with_the_limit(espn):
    state = board()
    body = day_request(state, [], [], day=bl.TODAY, weights={}, pinned=[], sitting=[], fill="espn", ir_first_=False, ir=None,
                       reaction=None, reaction_on="espn")
    assert body["limit"] == {"limit": {"stat": "gs", "most": 12.0, "before": 10.0, "today": 1.0}, "last_day": "2026-05-10"}


def test_a_pickup_is_ranked_beside_the_teams_own_starters(espn, monkeypatch):
    monkeypatch.setattr("services.leagues.league_service.LeagueService.get_league_for_league_info", staticmethod(lambda _: league("points")))
    state = asyncio.run(streamer_service.StreamerService._limited_board(INFO, 1, None))
    sent = stream_rank._limited(state)
    assert sent["limit"]["last_day"] == "2026-05-10"
    assert {"nba_id": 104, "begun": True} in sent["staff"] and {"nba_id": 107, "begun": False} in sent["staff"]


def test_no_board_is_read_for_a_league_without_a_limit(espn, monkeypatch):
    free = league("points")
    free.raw_settings["rosterSettings"].pop("lineupSlotStatLimits")
    monkeypatch.setattr("services.leagues.league_service.LeagueService.get_league_for_league_info", staticmethod(lambda _: free))
    assert asyncio.run(streamer_service.StreamerService._limited_board(INFO, 1, None)) is None
    assert espn.asked == []


# ---- a day with two games ----------------------------------------------------------------------


def test_the_games_left_count_both_of_a_day():
    """Off the season's calendar: a team with two games on a day has two left that day."""
    calendar = BASEBALL.calendar
    twice = next((day, team) for day in BASEBALL.days(dt.date(2026, 4, 1), dt.date(2026, 9, 1))
                 for team in {g["homeTeam"] for g in calendar.games_on_date(day)}
                 if sum(team in (g["homeTeam"], g["awayTeam"]) for g in calendar.games_on_date(day)) == 2)
    assert BASEBALL.games_left(twice[1], (twice[0], twice[0]), under_way=False) == 2


def test_a_day_is_over_when_both_games_are(monkeypatch):
    games = [bl.game(1, "MIN", "CLE", FINAL, 13), bl.game(2, "MIN", "CLE", TO_COME, 18)]
    monkeypatch.setattr(Baseball, "games", lambda self, days: {bl.TODAY: games})
    monkeypatch.setattr(Baseball, "box_scores", lambda self, ids, days: {(1, bl.TODAY): StatRow(1, {"ab": 4})})
    players = [SimpleNamespace(player_id=1, team="CLE", position="SS"), SimpleNamespace(player_id=2, team="CLE", position="C")]
    assert {i: r.game_status for i, r in BASEBALL.live_rows(players, bl.TODAY).items()} == {1: ON, 2: ON}
    games[1] = bl.game(2, "MIN", "CLE", FINAL, 18)
    # the one who sat out both is done too, with nothing on his line
    rows = BASEBALL.live_rows(players, bl.TODAY)
    assert {i: (r.game_status, dict(r.line)) for i, r in rows.items()} == {1: (FINAL, {"ab": 4}), 2: (FINAL, {})}
