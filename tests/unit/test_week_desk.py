"""
services/desks/week_desk.py: what goes to the features service with each press on the Week desk, and how
much of the week each ask reads. The week's own read is stood in for (tests/unit/test_team_week.py
checks it), and so is the service, which only records what it was asked.
"""

import asyncio
import dataclasses
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
from freezegun import freeze_time
from typestry import features

from api.deps import OwnedTeamContext
from cv_core.errors import AppError, BadRequestError, NotFoundError, ServiceUnavailableError
from schemas.common import ApiStatus
from schemas.lineup_editor import LineupMoveResult, LineupPlanData, LineupPlanResp
from schemas.matchup import DailyScorePoint, MatchupScoreHistory, MatchupScoreHistoryResp
from schemas.scheduled_pickup import (
    ScheduledPickup,
    ScheduledPickupListData,
    ScheduledPickupListResp,
    ScheduledPickupPlayer,
)
from schemas.stream_lane import LanePlayer, StreamLane, StreamLaneListData, StreamLaneListResp
from schemas.streamer import StreamerData, StreamerMode, StreamerPlayerResp, StreamerResp
from schemas.week_desk import WeekDeskMarketReq, WeekDeskReq
from services.desks import team_week, week_hold
from services.desks import week_desk as svc
from services.scoring.models import CategoryDef
from tests.features_standin import serve, whole

pytestmark = pytest.mark.unit

TEAM = OwnedTeamContext(team_id=7, user_id=42, league_info_json="{}", league_id=None, league=None)
DATES = ["2026-12-21", "2026-12-22", "2026-12-23"]
WEMBY, BENCH, NEW = 5104157, 4066261, 4432
NOW = datetime(2026, 12, 22, 20, 30, tzinfo=timezone.utc)


def board(period, version="v1", **kw):
    return {"nba_date": DATES[min(period - 63, 2)], "scoring_period_id": period, "roster_version": version,
            "fetched_at": f"at {period}", "acquisitions": {"per": "matchup", "limit": 7, "matchup_used": 2},
            "players": [{"player_id": WEMBY}, {"player_id": BENCH}], **kw}


def body(score=100.0, status=1, version="v1"):
    row = {"player_id": WEMBY, "live": {"game_status": status}}
    return {
        "week": {"matchup_period": 10, "days": [
            {"day_index": i, "date": d, "day_type": ("past", "today", "future")[i]} for i, d in enumerate(DATES)]},
        "live": {"your_team": {"current_score": score, "roster": [row]}, "opponent_team": {"roster": [{}]},
                 "live_age_ms": 4000},
        "matchup": None, "boards": [None, board(64, version), board(65)], "today_day": 1, "verdicts": []}


def ahead_body(version="v1"):
    """Week 11, all of it still to come."""
    dates = ["2026-12-24", "2026-12-25"]
    return {"week": {"matchup_period": 11, "days": [
                {"day_index": i, "date": d, "day_type": "future"} for i, d in enumerate(dates)]},
            "live": None, "matchup": {"your_team": {"roster": []}, "opponent_team": {"roster": []}},
            "boards": [board(66, version, nba_date=dates[0]), board(67, nba_date=dates[1])], "today_day": None, "verdicts": []}


def free_agent(pid=NEW, team="MEM", **kw):
    return StreamerPlayerResp(player_id=pid, name="New Guy", team=team, valid_positions=["PG"], avg_points_season=30.0,
                              games_remaining=2, has_b2b=False, b2b_game_count=0, game_days=[1, 2], streamer_score=1.0,
                              injured=False, **kw)


def lane():
    who = LanePlayer(player_id=BENCH, name="Bench Guy")
    return StreamLane(id=3, team_id=7, status="active", notify="email", holder=who, original=who, start_period=64,
                      end_period=65, end_date=date(2026, 12, 23), created_at=NOW)


def pickup():
    who = ScheduledPickupPlayer(player_id=NEW, name="New Guy")
    return ScheduledPickup(id=5, team_id=7, scoring_period_id=65, nba_date=date(2026, 12, 23), status="pending",
                           add=who, drop=ScheduledPickupPlayer(player_id=BENCH, name="Bench Guy"),
                           not_before_at=NOW, created_at=NOW)


@pytest.fixture
def desk(monkeypatch, league_at):
    """Every read stood in for, and the service: `.asked` is what each was asked."""
    week_hold.clear()
    asked = {"whole": 0, "live": 0, "today": 0, "history": [], "games": [], "plan": 0, "streamers": [], "ahead": [],
             "from": []}
    state = SimpleNamespace(body=body(), live=lambda b: b, today=lambda b: b, history=None, plan=None, past=None,
                            unread=False, ahead=ahead_body())

    async def read_facts(team):
        asked["whole"] += 1
        if state.body is None:
            return team_week.Facts(None, ApiStatus.SUCCESS, "No current matchup found", "t")
        return team_week.Facts(state.body, ApiStatus.SUCCESS, "Week fetched", "t", unread=state.unread)

    async def read_ahead(team, period):
        asked["ahead"].append(period)
        if isinstance(state.ahead, Exception):
            raise state.ahead
        if state.ahead is None:
            return team_week.Facts(None, ApiStatus.SUCCESS, f"Week {period} has no opponent yet", "t")
        return team_week.Facts(state.ahead, ApiStatus.SUCCESS, "Week fetched", "t")

    async def with_live(team, held):
        asked["live"] += 1
        return state.live(held)

    async def with_today(team, held, *, strict=False):
        asked["today"] += 1
        asked["strict"] = strict
        return state.today(held)

    async def get_score_history(team_id, period=None):
        asked["history"].append((team_id, period))
        if state.history is None:
            raise NotFoundError("SCORE_HISTORY_NOT_FOUND", "none")
        return state.history

    async def lanes(team):
        return StreamLaneListResp(status=ApiStatus.SUCCESS, message="", data=StreamLaneListData(open=[lane()]))

    async def pickups(team):
        return ScheduledPickupListResp(status=ApiStatus.SUCCESS, message="",
                                       data=ScheduledPickupListData(pending=[pickup()]))

    async def protected(team_id):
        return frozenset({WEMBY})

    async def run_db(name, fn, *args):
        asked["games"].append(args[1:])
        return {t: [{"date": DATES[2], "home": True, "opponent": "SAS", "status": "scheduled"}] for t in args[1]}

    async def plan_today(team, info, *, league_now=None):
        asked["plan"] += 1
        asked["from"].append(league_now)
        if isinstance(state.plan, Exception):
            raise state.plan
        return state.plan

    async def league_info(team):
        return SimpleNamespace(team_name="t")

    async def past_week(team, period):
        if isinstance(state.past, Exception):
            raise state.past
        return state.past

    async def find_streamers(**kw):
        asked["streamers"].append((kw["mode"], kw["target_day"], kw["fa_count"]))
        asked["from"].append(kw["league_now"])
        return StreamerResp(status=ApiStatus.SUCCESS, message="", data=StreamerData(
            matchup_number=10, current_day_index=1, game_span=3, start_date=date(2026, 12, 21),
            end_date=date(2026, 12, 23), avg_days=7, mode=kw["mode"], teams_with_b2b=[],
            streamers=[free_agent(), free_agent(pid=99)]))

    monkeypatch.setattr(svc.team_week, "read_facts", read_facts)
    monkeypatch.setattr(svc.team_week, "read_ahead", read_ahead)
    monkeypatch.setattr(svc.UpcomingWeekService, "is_ahead", staticmethod(lambda team, period: period > 10))
    monkeypatch.setattr(svc.team_week, "with_live", with_live)
    monkeypatch.setattr(svc.team_week, "with_today", with_today)
    monkeypatch.setattr(svc.MatchupService, "get_score_history", staticmethod(get_score_history))
    monkeypatch.setattr(svc.StreamLaneService, "list_for_team", staticmethod(lanes))
    monkeypatch.setattr(svc.ScheduledPickupService, "list_for_team", staticmethod(pickups))
    monkeypatch.setattr(svc.roster_protection, "ids", protected)
    monkeypatch.setattr(svc.LineupEditorService, "plan_today", staticmethod(plan_today))
    monkeypatch.setattr(svc.PastWeekService, "week", staticmethod(past_week))
    monkeypatch.setattr(svc.StreamerService, "find_streamers", staticmethod(find_streamers))
    monkeypatch.setattr(svc, "load_owned_league_info", league_info)
    monkeypatch.setattr(svc, "run_db", run_db)
    sent = serve(monkeypatch, {
        features.WEEK_DESK: lambda p: whole(features.DeskView, {"choices": p["choices"], "ms": 4.6}),
        features.WEEK_DESK_MARKET: lambda p: whole(features.PoolAnswer, {
            "rows": [{"player": f["player_id"]} for f in p["pool"]], "ms": 16.0}),
        features.TERMINAL_MACRO: lambda p: whole(features.MacroAnswer, {
            "picks": [{"player": {"espnId": f["player_id"]}} for f in p["pool"]], "about": p["ask"]["name"], "ms": 0.4})})

    def ask(team=TEAM, **kw):
        return asyncio.run(svc.desk(team, WeekDeskReq.model_validate(kw)))

    def search(team=TEAM, **kw):
        return asyncio.run(svc.market(team, WeekDeskMarketReq.model_validate(kw)))

    def macro(name, **kw):
        return asyncio.run(svc.terminal_macro(TEAM, name, **kw))

    yield SimpleNamespace(asked=asked, state=state, sent=sent, ask=ask, search=search, macro=macro)
    week_hold.clear()


def reads(desk):
    return desk.asked["whole"], desk.asked["live"], desk.asked["today"]


# ---- how much is read ----


def test_a_press_is_worked_out_on_the_week_the_desk_opened_with(desk):
    first = desk.ask(read="all")
    press = desk.ask(act={"do": "move", "day": 1, "moves": [[WEMBY, 11]]})
    assert reads(desk) == (1, 0, 0)
    assert press.data.read_at == first.data.read_at
    assert [p["week"] for _, p in desk.sent] == [desk.state.body] * 2


def test_a_press_with_no_week_kept_reads_it(desk):
    assert desk.ask().data.period == 10
    assert reads(desk) == (1, 0, 0)


def test_the_live_timer_reads_the_box_scores_and_a_press_after_it_has_them(desk):
    desk.ask(read="all")
    desk.state.live = lambda b: body(score=140.0, status=2)
    live = desk.ask(read="live")
    assert live.data.playing and live.data.live_age_ms == 4000
    desk.ask()
    assert reads(desk) == (1, 1, 0)
    assert [p["week"]["live"]["your_team"]["current_score"] for _, p in desk.sent] == [100.0, 140.0, 140.0]


def test_the_lineup_timer_reads_today_s_board_then_the_box_scores(desk):
    desk.ask(read="all")
    desk.ask(read="lineup")
    assert reads(desk) == (1, 1, 1)


def test_a_lineup_that_changed_under_the_desk_reads_the_whole_week(desk):
    desk.ask(read="all")
    desk.state.today = lambda b: None
    desk.ask(read="lineup")
    assert reads(desk) == (2, 0, 1)


def test_another_matchup_under_the_desk_reads_the_whole_week(desk):
    desk.ask(read="all")
    desk.state.live = lambda b: None
    desk.ask(read="live")
    assert reads(desk) == (2, 1, 0)


def test_a_desk_left_open_reads_the_whole_week_again_every_so_often(desk, monkeypatch):
    clock = [1_800_000_000_000]
    monkeypatch.setattr(svc, "_now_ms", lambda: clock[0])
    desk.ask(read="all")
    for _ in range(5):                                   # a timer's reads don't make the rest of it new
        clock[0] += 150_000
        desk.ask(read="live")
    assert reads(desk) == (1, 5, 0)
    clock[0] += 150_000
    desk.ask()                                           # nor does a press wait for it
    assert reads(desk) == (1, 5, 0)
    desk.ask(read="live")
    assert reads(desk) == (2, 5, 0)
    clock[0] += 150_000
    desk.ask(read="live")
    assert reads(desk) == (2, 6, 0)


def test_a_timer_s_read_that_fails_leaves_the_week_and_its_age(desk):
    first = desk.ask(read="all")

    def down(held):
        raise AppError("PROVIDER_UNAVAILABLE", "ESPN is down", status_code=502)

    desk.state.live = down
    again = desk.ask(read="live")
    assert again.data.read_at == first.data.read_at and reads(desk) == (1, 1, 0)


def test_a_timer_that_can_t_read_the_whole_week_leaves_the_one_kept(desk, monkeypatch):
    first = desk.ask(read="all")

    async def down(team):
        raise AppError("PROVIDER_UNAVAILABLE", "ESPN is down", status_code=502)

    monkeypatch.setattr(svc.team_week, "read_facts", down)
    desk.state.today = lambda b: None                    # today's lineup changed under the desk
    again = desk.ask(read="lineup")
    assert again.data.read_at == first.data.read_at and again.data.period == 10
    with pytest.raises(AppError):                        # asked for the whole week, it says it can't
        desk.ask(read="all")


def test_a_press_after_a_move_reads_the_week_again(desk, league_at):
    desk.ask(read="all")
    league_at.mark = "version 12, moved just now"
    desk.ask()
    assert reads(desk) == (2, 0, 0)


def test_a_team_with_no_matchup_now_has_no_desk(desk):
    desk.state.body = None
    r = desk.ask(read="all")
    assert r.data is None and r.message == "No current matchup found" and desk.sent == []


# ---- what goes with it ----


@freeze_time(NOW)
def test_the_facts_beside_the_week(desk):
    desk.state.history = MatchupScoreHistoryResp(status=ApiStatus.SUCCESS, message="", data=MatchupScoreHistory(
        team_id=7, team_name="t", opponent_team_name="o", matchup_period=10, history=[
            DailyScorePoint(date=DATES[0], day_of_matchup=0, your_score=1.0, opponent_score=2.0,
                            your_categories={"pts": 100.0}, opponent_categories={"pts": 90.0})]))
    desk.ask(read="all", free_agents=[free_agent().model_dump(mode="json")],
             rows=[{"id": "add:4432", "kind": "add", "transaction": {"pickup": {"player_id": NEW}}}],
             choices={"staged": {"1": {str(WEMBY): 11}}, "add": {"player": NEW, "drop": BENCH, "from": 2}},
             look={"lane": 3, "matchup": True})
    sent = desk.sent[0][1]
    facts = sent["desk"]
    assert facts["now"] == "2026-12-22T15:30:00"                                        # Eastern
    assert [f["player_id"] for f in facts["free_agents"]] == [NEW]
    assert facts["schedules"]["MEM"][0]["opponent"] == "SAS"
    assert desk.asked["games"] == [(["MEM"], [date(2026, 12, 21 + i) for i in range(3)])]
    assert facts["lanes"][0]["holder"]["player_id"] == BENCH and facts["lanes"][0]["status"] == "active"
    assert facts["pickups"] == [{"id": 5, "lane": False, "add": {"id": NEW, "name": "New Guy"}, "drop": BENCH,
                                 "date": "2026-12-23"}]
    assert facts["protected"] == [WEMBY]
    assert facts["adds"] == {"per": "matchup", "limit": 7, "matchup_used": 2}
    assert facts["history"][0]["day_of_matchup"] == 0 and desk.asked["history"] == [(7, 10)]
    assert facts["moves"][0]["transaction"] == {"pickup": {"player_id": NEW}, "drop_player_id": None}
    assert sent["choices"] == {"staged": {"1": {str(WEMBY): 11}}, "held": [], "before_ir": {}, "drops": [],
                               "mode": "espn", "view_day": None,
                               "add": {"player": NEW, "drop": BENCH, "from": 2, "bench": False, "took": None}}
    assert sent["look"] == {"add": None, "lane": 3, "matchup": True, "stats": None} and sent["act"] is None


def test_the_answer_leaves_out_the_service_s_own_timings(desk):
    r = desk.ask(read="all")
    # `finish` comes in a category league alone
    assert set(r.data.desk) == features.DeskView.__annotations__.keys() - {"ms", "finish"}
    assert r.data.today_day == 1 and r.data.periods == [63, 64, 65]


def test_the_boards_are_sent_only_when_the_browser_doesn_t_hold_them(desk):
    first = desk.ask(read="all")
    assert [b and b["scoring_period_id"] for b in first.data.boards] == [None, 64, 65]
    assert desk.ask(boards=first.data.boards_id).data.boards is None
    # read again at another time they are the same boards
    desk.state.today = lambda b: {**b, "boards": [None, board(64, fetched_at="later"), board(65)]}
    assert desk.ask(read="lineup", boards=first.data.boards_id).data.boards is None
    desk.state.today = lambda b: {**b, "boards": [None, board(64, players=[]), board(65)]}
    assert desk.ask(read="lineup", boards=first.data.boards_id).data.boards is not None


# ---- autoslot's today ----


def plan(version="v1"):
    move = LineupMoveResult(player_id=BENCH, name="Bench Guy", from_slot_id=12, from_slot="BE", to_slot_id=11,
                            to_slot="UTIL")
    return LineupPlanResp(status=ApiStatus.SUCCESS, message="", data=LineupPlanData(
        moves=[move], summary="", scoring_period_id=64, nba_date=DATES[1], roster_version=version))


def test_autoslot_brings_the_editor_s_own_fill_for_today(desk):
    desk.state.plan = plan()
    desk.ask(read="all", act={"do": "autoslot", "days": [1, 2]})
    assert desk.sent[0][1]["act"] == {"do": "autoslot", "days": [1, 2], "today": [(BENCH, 11)]}
    desk.ask(act={"do": "autoslot", "days": [2]})
    assert desk.sent[1][1]["act"]["today"] is None and desk.asked["plan"] == 1


def test_today_s_fill_and_the_market_are_read_from_our_copy_of_the_league(desk, monkeypatch):
    async def read_league(team):
        return f"the league of team {team.team_id}"

    monkeypatch.setattr(svc.league_reader, "read", read_league)
    desk.state.plan = plan()
    desk.ask(read="all", act={"do": "autoslot", "days": [1]})
    desk.search()
    assert desk.asked["from"] == [f"the league of team {TEAM.team_id}"] * 2


def test_today_s_fill_made_on_a_newer_lineup_reads_the_week_first(desk):
    desk.ask(read="all")
    desk.state.plan, desk.state.body = plan("v2"), body(version="v2")
    desk.ask(act={"do": "autoslot", "days": [1]})
    assert desk.asked["whole"] == 2
    assert desk.sent[1][1]["week"]["boards"][1]["roster_version"] == "v2"


def test_a_fill_made_on_a_lineup_that_changed_again_is_not_used(desk):
    desk.ask(read="all")
    desk.state.plan, desk.state.body = plan(version="v2"), body(version="v3")
    r = desk.ask(act={"do": "autoslot", "days": [1]})
    assert desk.sent[-1][1]["act"]["today"] is None and "changed" in r.data.plan_error


def test_a_today_that_can_t_be_planned_is_left_alone_and_says_why(desk):
    desk.state.plan = AppError("PROVIDER_UNAVAILABLE", "ESPN is down", status_code=502)
    r = desk.ask(read="all", act={"do": "autoslot", "days": [1, 2]})
    assert r.data.plan_error == "ESPN is down"
    assert desk.sent[0][1]["act"] == {"do": "autoslot", "days": [1, 2], "today": None}


# ---- a finished week ----


def test_a_finished_week_is_its_stored_lineups_alone(desk):
    from schemas.matchup import DailyMatchupData, DailyMatchupTeam, WeeklyMatchupData, WeeklyMatchupResp

    side = DailyMatchupTeam(team_name="t", team_id=1, roster=[])
    desk.state.past = WeeklyMatchupResp(status=ApiStatus.SUCCESS, message="", data=WeeklyMatchupData(
        matchup_period=4, days=[DailyMatchupData(
            date="2026-11-09", day_type="past", day_of_week="Mon", day_index=0, matchup_period=4,
            matchup_period_start="2026-11-09", matchup_period_end="2026-11-15", your_team=side, opponent_team=side)]))
    r = desk.ask(period=4, choices={"mode": "best"})
    path, sent = desk.sent[0]
    assert sent["desk"] == {"finished": True, "moves": []}
    assert sent["week"]["boards"] is None and sent["week"]["week"]["matchup_period"] == 4
    assert r.data.period == 4 and r.data.boards == [] and r.data.periods == [None]
    assert reads(desk) == (0, 0, 0)

    # with no board to say it, whose slots they are goes by the week's own word
    desk.state.past.data.sport = "mlb"
    desk.ask(period=3)
    assert [body["week"]["sport"] for _, body in desk.sent] == ["nba", "mlb"]


# ---- a later week ----


def test_a_later_week_has_its_boards_and_nothing_made_from_today(desk):
    r = desk.ask(period=11, act={"do": "autoslot", "days": [0, 1]})
    path, sent = desk.sent[0]
    assert set(sent["desk"]) == {"now", "protected", "moves", "weights", "position_weights"} and sent["desk"]["protected"] == [WEMBY]
    assert sent["week"]["today_day"] is None and sent["act"] == {"do": "autoslot", "days": [0, 1], "today": None}
    assert r.data.period == 11 and r.data.today_day is None and r.data.periods == [66, 67]
    assert len(r.data.boards) == 2 and not r.data.playing and r.data.live_age_ms is None
    assert desk.asked["plan"] == 0 and desk.asked["games"] == [] and reads(desk) == (0, 0, 0)


def test_a_category_league_s_desk_goes_with_its_categories(desk):
    categories = [CategoryDef.for_key(k).to_json() for k in ("pts", "fg_pct", "tov")]
    league = SimpleNamespace(sport="nba", scoring_type="categories", category_win_mode="each_category",
                             categories=categories, point_weights={}, position_weights={},
                             settings_synced_at=datetime(2026, 10, 1))
    team = dataclasses.replace(TEAM, league=league)
    for period in (None, 11):
        desk.ask(team=team, period=period)
        assert desk.sent[-1][1]["desk"]["categories"] == [
            {"key": "pts", "higher_is_better": True, "numerator": None, "denominator": None},
            {"key": "fg_pct", "higher_is_better": True, "numerator": "fgm", "denominator": "fga"},
            {"key": "tov", "higher_is_better": False, "numerator": None, "denominator": None}]


def pays(sport, weights):
    """The team in a points league that pays this."""
    return dataclasses.replace(TEAM, league=SimpleNamespace(
        provider="yahoo", sport=sport, scoring_type="points", category_win_mode=None, categories=[], point_weights=weights,
        position_weights={"SP": {"qs": 2.0}} if sport == "mlb" else {}, settings_synced_at=datetime(2027, 3, 1)))


def test_a_points_league_goes_with_what_it_pays(desk):
    """Each game to come is priced by it: what he scores if he plays, and the chance that he does."""
    for period in (None, 11):
        desk.ask(team=pays("nba", {"pts": 1.0, "tov": -2.0}), period=period)
        sent = desk.sent[-1][1]["desk"]
        assert (sent["weights"], sent["position_weights"]) == ({"pts": 1.0, "tov": -2.0}, {})
        desk.ask(team=pays("mlb", {"k": 1.0, "er": -2.0, "sv": 0}), period=period)
        sent = desk.sent[-1][1]["desk"]
        assert (sent["weights"], sent["position_weights"]) == ({"k": 1.0, "er": -2.0}, {"SP": {"qs": 2.0}})
    # and the market weighs a free agent by the same days
    desk.search(team=pays("mlb", {"k": 1.0}))
    assert desk.sent[-1][1]["desk"]["weights"] == {"k": 1.0}


def test_a_press_on_a_later_week_is_worked_out_on_the_one_kept(desk):
    first = desk.ask(period=11, read="all")
    again = desk.ask(period=11, boards=first.data.boards_id)
    assert desk.asked["ahead"] == [11] and again.data.boards is None
    desk.ask(period=12)                                          # another week is read for itself
    desk.state.ahead = ahead_body("v2")
    read = desk.ask(period=11, read="all", boards=first.data.boards_id)
    assert desk.asked["ahead"] == [11, 12, 11] and read.data.boards[0]["roster_version"] == "v2"


def test_a_later_week_is_read_again_after_a_move(desk, league_at):
    desk.ask(period=11, read="all")
    league_at.mark = "version 12, moved just now"
    desk.ask(period=11)
    assert desk.asked["ahead"] == [11, 11]


def test_the_week_under_way_and_a_later_one_are_kept_apart(desk):
    desk.ask(read="all")
    desk.ask(period=11, read="all")
    assert desk.ask().data.period == 10 and desk.ask(period=11).data.period == 11
    assert desk.asked["whole"] == 1 and desk.asked["ahead"] == [11]


def test_a_playoff_round_not_seeded_yet_has_no_desk(desk):
    desk.state.ahead = None
    r = desk.ask(period=20, read="all")
    assert r.data is None and r.status == ApiStatus.SUCCESS and r.message == "Week 20 has no opponent yet"


@pytest.mark.parametrize("refused", [NotFoundError("WEEK_NOT_STORED", "Week 9's lineups aren't stored"),
                                     BadRequestError("WEEK_NOT_FINISHED", "Week 9 isn't over yet")])
def test_a_week_that_has_come_is_a_later_one_until_espn_turns_to_it(desk, refused):
    # period 9 has begun by the league's stored dates (`is_ahead` is false), and its lineups aren't kept yet
    desk.state.past = refused
    r = desk.ask(period=9)
    assert desk.asked["ahead"] == [9] and r.data.today_day is None and len(r.data.boards) == 2
    assert set(desk.sent[0][1]["desk"]) == {"now", "protected", "moves", "weights", "position_weights"}
    # once ESPN is in it, what the stored weeks said stands
    desk.state.ahead = BadRequestError("WEEK_NOT_AHEAD", "Week 9 isn't a later week of this league's season")
    with pytest.raises(type(refused)) as said:
        desk.ask(period=9, read="all")
    assert said.value.error_code == refused.error_code


def test_a_team_whose_weeks_aren_t_kept_is_not_looked_for_ahead(desk):
    desk.state.past = NotFoundError("PAST_WEEKS_NOT_KEPT", "Past weeks are kept for ESPN teams only")
    with pytest.raises(NotFoundError):
        desk.ask(period=9)
    assert desk.asked["ahead"] == []


# ---- the market ----


def test_the_market_searches_once_and_weighs_on_every_ask(desk):
    desk.ask(read="all")
    first = desk.search()
    assert [row["player"] for row in first.data.market["rows"]] == [NEW, 99] and "ms" not in first.data.market
    assert [f.player_id for f in first.data.pool] == [NEW, 99]
    again = desk.search(pool=first.data.pool_id, choices={"drops": [BENCH]})
    assert again.data.pool is None and again.data.pool_id == first.data.pool_id
    assert desk.asked["streamers"] == [(StreamerMode.WEEK, None, 150)] and reads(desk) == (1, 0, 0)
    assert desk.sent[-1][1]["choices"]["drops"] == [BENCH] and desk.sent[-1][1]["ask"] == {"ask": "week"}


def test_the_free_agents_are_searched_again_once_the_league_has_changed(desk, league_at):
    for _ in range(2):
        desk.search()
    assert len(desk.asked["streamers"]) == 1
    league_at.mark = "version 13"           # somebody else took one of them
    desk.search()
    assert len(desk.asked["streamers"]) == 2


def test_the_week_can_be_read_with_its_free_agents_for_a_reader_that_weighs_them_itself(desk):
    """Dime's board and weigh_pickups: one read of the week, the lanes, pickups and protections beside it."""
    found = asyncio.run(svc.with_pool(TEAM, "all"))
    assert [f["player_id"] for f in found.pool["rows"]] == [NEW, 99] and found.week.body["week"] is not None
    assert reads(desk) == (1, 0, 0) and desk.asked["streamers"] == [(StreamerMode.WEEK, None, 150)] and desk.sent == []
    asyncio.run(svc.with_pool(TEAM, "kept", day=2))
    assert reads(desk) == (1, 0, 0) and desk.asked["streamers"][-1] == (StreamerMode.DAILY, 2, 150)
    desk.state.body = None
    week_hold.clear()
    assert isinstance(asyncio.run(svc.with_pool(TEAM, "all")), svc.NoWeek)


def test_free_agents_that_can_t_be_read_cost_the_week_nothing_where_they_aren_t_needed(desk, monkeypatch):
    async def down(**kw):
        raise ServiceUnavailableError("PRICING_UNAVAILABLE", "no prices")
    monkeypatch.setattr(svc.StreamerService, "find_streamers", down)
    found = asyncio.run(svc.with_pool(TEAM, "all", need_pool=False))
    assert found.week.body["week"] is not None and found.pool["rows"] == []
    assert isinstance(found.pool_error, ServiceUnavailableError)
    with pytest.raises(ServiceUnavailableError):
        asyncio.run(svc.with_pool(TEAM, "all"))


def test_the_matchup_before_this_one_is_its_stored_lineups(desk):
    from schemas.matchup import WeeklyMatchupResp

    found = asyncio.run(svc.with_pool(TEAM, "all"))
    desk.state.past = WeeklyMatchupResp(status=ApiStatus.SUCCESS, message="nothing stored", data=None)
    before = asyncio.run(svc.finished_before(TEAM, found.week))
    assert isinstance(before, svc.NoWeek) and before.message == "nothing stored"


def test_a_day_s_market_is_a_search_of_its_own(desk):
    desk.search(ask="day", day=2)
    assert desk.asked["streamers"] == [(StreamerMode.DAILY, 2, 150)]
    assert desk.asked["games"][-1][0] == ["MEM"]                    # the list's own teams
    assert desk.sent[-1][1]["ask"] == {"ask": "day", "day": 2}


def test_one_free_agent_s_drops_name_him_even_off_the_list(desk):
    desk.search(ask="drops", player=555, **{"from": 2}, free_agents=[free_agent(pid=555).model_dump(mode="json")])
    sent = desk.sent[-1][1]
    assert sent["ask"] == {"ask": "drops", "player": 555, "day": None, "from": 2}
    assert [f["player_id"] for f in sent["pool"]] == [NEW, 99, 555]


@pytest.mark.parametrize("ask", [{"ask": "day"}, {"ask": "drops"}, {"ask": "replace"}])
def test_an_ask_that_names_no_subject_is_refused(ask):
    with pytest.raises(ValueError):
        WeekDeskMarketReq.model_validate(ask)


# ---- the terminal's macros ----


def test_a_macro_reads_today_s_lineup_again_on_the_week_kept(desk):
    desk.ask(read="all")
    r = desk.macro("bench", day=2, tz="America/Chicago")
    assert r.data == {"picks": [], "about": "bench"}                # the service's own timings left out
    assert reads(desk) == (1, 1, 1) and desk.asked["streamers"] == []
    route, sent = desk.sent[-1]
    assert route is features.TERMINAL_MACRO and sent["pool"] == []
    assert sent["ask"] == {"name": "bench", "n": None, "day": 2, "tz": "America/Chicago"}
    # What a drop is checked against: the lanes, the pickups waiting, the protections.
    assert sent["desk"]["protected"] == [WEMBY] and sent["desk"]["pickups"][0]["drop"] == BENCH
    assert sent["week"] == body()


def test_a_macro_with_no_week_kept_reads_it_whole(desk):
    desk.macro("opp")
    assert reads(desk) == (1, 0, 0)


def test_fa_weighs_the_market_s_search(desk):
    r = desk.macro("fa", n=5)
    assert [p["player"]["espnId"] for p in r.data["picks"]] == [NEW, 99]
    assert desk.asked["streamers"] == [(StreamerMode.WEEK, None, 150)]
    assert desk.asked["games"][-1][0] == ["MEM"]                    # who the pool's teams play
    assert desk.sent[-1][1]["ask"]["n"] == 5
    desk.macro("fa")
    assert len(desk.asked["streamers"]) == 1                        # the search is kept, as the market's


def test_a_team_with_no_matchup_now_names_nobody(desk):
    desk.state.body = None
    r = desk.macro("worst")
    assert r.data is None and r.message == "No current matchup found"
    assert desk.sent == []


def test_a_macro_never_names_anyone_on_a_lineup_held_from_before(desk):
    desk.ask(read="all")

    def unread(held):
        raise svc.team_week.LineupUnread()
    desk.state.today = unread
    r = desk.macro("bench", day=2)
    assert desk.asked["strict"] is True
    assert r.data == {"error": svc.LINEUP_UNREAD}
    assert desk.sent[-1][0] is features.WEEK_DESK                      # the service wasn't asked


def test_a_macro_on_a_week_read_whole_without_today_s_board_says_so(desk):
    desk.state.unread = True
    assert desk.macro("bench").data == {"error": svc.LINEUP_UNREAD}
    assert desk.sent == []
    assert desk.ask().data is not None                              # the desk draws the days it has


def test_a_macro_whose_whole_week_can_t_be_read_again_says_so(desk):
    desk.ask(read="all")
    week_hold_kept = desk.asked["whole"]

    async def broken(team):
        raise RuntimeError("ESPN is down")
    desk.state.today = lambda held: None                            # today's board moved: read it whole
    svc.team_week.read_facts, kept = broken, svc.team_week.read_facts
    try:
        r = desk.macro("idle", day=2)
    finally:
        svc.team_week.read_facts = kept
    assert r.data == {"error": svc.LINEUP_UNREAD} and desk.asked["whole"] == week_hold_kept


def test_a_bye_names_nobody_even_when_the_search_fails(desk, monkeypatch):
    desk.state.body = None

    async def failing(**kw):
        raise RuntimeError("search down")
    monkeypatch.setattr(svc.StreamerService, "find_streamers", staticmethod(failing))
    r = desk.macro("fa")
    assert r.data is None and r.message == "No current matchup found"


def test_a_failing_search_still_fails_fa_when_there_is_a_week(desk, monkeypatch):
    async def failing(**kw):
        raise RuntimeError("search down")
    monkeypatch.setattr(svc.StreamerService, "find_streamers", staticmethod(failing))
    with pytest.raises(RuntimeError):
        desk.macro("fa")


def test_a_macro_that_neither_names_anyone_nor_says_why_is_no_answer(desk, monkeypatch):
    """The contract lets such an answer through; the shell would print nothing at all."""
    serve(monkeypatch, {features.TERMINAL_MACRO: {"about": "bench", "ms": 0.4}})
    with pytest.raises(ServiceUnavailableError) as caught:
        desk.macro("bench")
    assert caught.value.error_code == "WEEK_UNAVAILABLE"


def test_a_macro_s_time_zone_must_be_one(desk):
    with pytest.raises(BadRequestError):
        desk.macro("bench", tz="Mars/Olympus")
    assert desk.sent == []
