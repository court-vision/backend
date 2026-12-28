"""
services/team_week.py: the facts of a team's week, read as the Week desk reads them. The provider,
ESPN's boards and the verdicts are stood in for; what is checked is which reads are made and how
their answers sit in the facts the features service is sent.
"""

import asyncio
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from api.deps import OwnedTeamContext
from cv_core.errors import AppError, ServiceUnavailableError
from schemas.availability import TeamAvailabilityData, TeamAvailabilityResp, Verdict
from schemas.common import ApiStatus, FantasyProvider
from schemas.lineup_editor import LineupPlayer, LineupState, LineupStateResp
from schemas.matchup import (
    DailyMatchupData,
    DailyMatchupFuturePlayer,
    DailyMatchupPlayerStats,
    DailyMatchupTeam,
    LiveMatchupData,
    LiveMatchupPlayer,
    LiveMatchupResp,
    LiveMatchupTeam,
    MatchupData,
    MatchupPlayerResp,
    MatchupResp,
    MatchupTeamResp,
    WeeklyMatchupData,
    WeeklyMatchupResp,
)
from services import matchup_hold
from services import team_week as svc

pytestmark = pytest.mark.unit

TEAM = OwnedTeamContext(team_id=7, user_id=42, league_info_json="{}", league_id=None, league=None)
DATES = ["2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24", "2026-12-25", "2026-12-26", "2026-12-27"]
DOWS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
WEMBY, OPP = 5104157, 4066261                 # ESPN ids
WEMBY_NBA, OPP_NBA, FA_NBA = 1641705, 1630162, 1631094


def matchup_player(pid, nba, name, source="engine"):
    p = MatchupPlayerResp(player_id=pid, nba_player_id=nba, name=name, team="SAS", position="C",
                          lineup_slot="C", avg_points=52.0 if source else 0.0, projected_points=50.0,
                          games_remaining=3, injured=False)
    p._value_source = source
    return p


def matchup(period=10, source="engine"):
    side = lambda name, p: MatchupTeamResp(team_name=name, team_id=1, current_score=100.0,  # noqa: E731
                                           projected_score=500.0, roster=[p])
    return MatchupResp(status=ApiStatus.SUCCESS, message="ok", data=MatchupData(
        matchup_period=period, matchup_period_start=DATES[0], matchup_period_end=DATES[-1],
        your_team=side("James's Finest Team", matchup_player(WEMBY, WEMBY_NBA, "Victor Wembanyama", source)),
        opponent_team=side("Rival", matchup_player(OPP, OPP_NBA, "Someone Else", source)),
        projected_winner="James's Finest Team", projected_margin=10.0, scoring_period_id=64))


def live(period=10, source="engine"):
    def side(name, pid, nba):
        p = LiveMatchupPlayer(**matchup_player(pid, nba, name, source).model_dump())
        p._value_source = source
        return LiveMatchupTeam(team_name=name, team_id=1, current_score=120.0, projected_score=510.0, roster=[p])
    return LiveMatchupResp(status=ApiStatus.SUCCESS, message="ok", data=LiveMatchupData(
        matchup_period=period, matchup_period_start=DATES[0], matchup_period_end=DATES[-1],
        your_team=side("Victor Wembanyama", WEMBY, WEMBY_NBA), opponent_team=side("Someone Else", OPP, OPP_NBA),
        projected_winner="James's Finest Team", projected_margin=10.0, game_date=DATES[1]))


def day(i, kind):
    if kind == "past":
        roster = [DailyMatchupPlayerStats(player_id=WEMBY, nba_player_id=WEMBY_NBA, name="Victor Wembanyama",
                                          team="SAS", position="C", had_game=True, lineup_slot_id=4, fpts=61.0)]
    else:
        roster = [DailyMatchupFuturePlayer(player_id=WEMBY, nba_player_id=WEMBY_NBA, name="Victor Wembanyama",
                                           team="SAS", position="C", has_game=True, injured=False)]
    them = [DailyMatchupFuturePlayer(player_id=OPP, nba_player_id=OPP_NBA if kind != "past" else None,
                                     name="Someone Else", team="NYK", position="SF", has_game=False, injured=False)]
    return DailyMatchupData(
        date=DATES[i], day_type=kind, day_of_week=DOWS[i], day_index=i, matchup_period=10,
        matchup_period_start=DATES[0], matchup_period_end=DATES[-1],
        your_team=DailyMatchupTeam(team_name="James's Finest Team", team_id=1, roster=roster),
        opponent_team=DailyMatchupTeam(team_name="Rival", team_id=2, roster=them))


def weekly():
    kinds = ["past", "today"] + ["future"] * 5
    # out of order on purpose: the facts' day indexes follow `day_index`
    days = [day(i, kinds[i]) for i in (3, 0, 1, 2, 4, 5, 6)]
    return WeeklyMatchupResp(status=ApiStatus.SUCCESS, message="Weekly matchup",
                             data=WeeklyMatchupData(matchup_period=10, days=days))


def board(period, extra=None):
    players = [LineupPlayer(player_id=WEMBY, nba_player_id=WEMBY_NBA, name="Victor Wembanyama", team="SAS",
                            lineup_slot_id=4, lineup_slot="C", eligible_slot_ids=[4, 11, 12, 13],
                            eligible_slots=["C", "UTIL", "BE", "IR"], avg_points=52.0)]
    if extra is not None:
        players.append(LineupPlayer(player_id=extra, nba_player_id=FA_NBA, name="New Guy", team="MEM",
                                    lineup_slot_id=12, lineup_slot="BE", eligible_slot_ids=[0, 11, 12],
                                    eligible_slots=["PG", "UTIL", "BE"]))
    return LineupState(provider=FantasyProvider.ESPN, team_name="James's Finest Team",
                       nba_date=DATES[1 + period - 64], scoring_period_id=period, current_scoring_period_id=64,
                       final_scoring_period_id=170, players=players, roster_version="v", fetched_at="now")


@pytest.fixture
def reads(monkeypatch):
    """Every read stood in for; returns what was asked, by read."""
    asked = {"league": 0, "matchup": 0, "weekly": [], "live": [], "boards": [], "verdicts": [], "from": []}
    state = SimpleNamespace(provider=FantasyProvider.ESPN, matchup=matchup(), live=live(), boards={}, broken=set(),
                            returns=[], weekly=weekly(), league=None)
    matchup_hold.clear()

    async def league_info(team):
        return SimpleNamespace(provider=state.provider, team_name="James's Finest Team", espn_team_id=1)

    async def read_league(team, *, unless_just_moved=False):
        assert unless_just_moved is True                    # the desk shows what a move just sent did
        asked["league"] += 1
        return state.league

    async def get_matchup(user_id, team_id, avg_window="season", ahead=None, league_now=None):
        asked["matchup"] += 1
        asked["ahead"] = ahead
        asked["from"].append(league_now)
        return state.matchup

    async def weekly_of(team_id, md):
        asked["weekly"].append(md)
        return state.weekly

    async def get_live(user_id, team_id, reuse_from=None, read_league=None):
        asked["live"].append(reuse_from)
        if read_league is not None:
            asked["from"].append(await read_league())
        if isinstance(state.live, Exception):
            raise state.live
        return state.live

    async def read_state(team, info, period=None, *, league_now=None):
        asked["boards"].append(period)
        asked["from"].append(league_now)
        if period in state.broken:
            raise AppError("PROVIDER_UNAVAILABLE", "ESPN is down", status_code=502)
        return LineupStateResp(status=ApiStatus.SUCCESS, message="ok",
                               data=state.boards.get(period, board(64 if period is None else period)))

    async def for_team(nba_ids, start, end):
        asked["verdicts"].append((list(nba_ids), start, end))
        return TeamAvailabilityResp(status=ApiStatus.SUCCESS, message="1", data=TeamAvailabilityData(
            start=start.isoformat(), end=end.isoformat(),
            verdicts=[Verdict(nba_player_id=WEMBY_NBA, game_date=DATES[2], verdict="questionable")]))

    monkeypatch.setattr(svc, "load_owned_league_info", league_info)
    monkeypatch.setattr(svc.league_reader, "read", read_league)
    # the 2026-27 season's days: the suite runs on the one before
    monkeypatch.setattr(svc.schedule_service, "season_day", lambda d: (d - date(2026, 10, 19)).days)
    monkeypatch.setattr(svc.MatchupService, "get_matchup_by_team_id", staticmethod(get_matchup))
    monkeypatch.setattr(svc.MatchupService, "weekly_of", staticmethod(weekly_of))
    monkeypatch.setattr(svc.MatchupService, "get_live_matchup_by_team_id", staticmethod(get_live))
    monkeypatch.setattr(svc.LineupEditorService, "read_state", staticmethod(read_state))
    async def returns(nba_ids, start, end):
        asked["returns"] = (list(nba_ids), start, end)
        if state.returns is None:
            raise RuntimeError("no injury list")
        return state.returns

    monkeypatch.setattr(svc.AvailabilityService, "for_team", staticmethod(for_team))
    monkeypatch.setattr(svc.AvailabilityService, "returns", staticmethod(returns))
    yield SimpleNamespace(asked=asked, state=state)
    matchup_hold.clear()


def test_the_matchup_is_read_once_for_the_week_and_tonight_s_box_scores(reads):
    facts = asyncio.run(svc.read_facts(TEAM))
    assert reads.asked["matchup"] == 1
    assert reads.asked["weekly"] == [reads.state.matchup.data]
    # the live overlay is handed the read just made
    assert len(reads.asked["live"]) == 1 and reads.asked["live"][0] is not None
    assert facts.body["live"]["your_team"]["current_score"] == 120.0
    assert facts.body["matchup"] is None
    assert [d["date"] for d in sorted(facts.body["week"]["days"], key=lambda d: d["day_index"])] == DATES
    assert facts.team_name == "James's Finest Team"


def test_today_s_board_and_every_later_day_espn_answers_for_are_read(reads):
    reads.state.boards[66] = board(66, extra=99)
    facts = asyncio.run(svc.read_facts(TEAM))
    assert reads.asked["boards"] == [None, 65, 66, 67, 68, 69]
    boards = facts.body["boards"]
    assert boards[0] is None                                   # Monday is past: ESPN reads no past day
    assert [b["scoring_period_id"] for b in boards[1:]] == [64, 65, 66, 67, 68, 69]
    assert facts.body["today_day"] == 1
    assert boards[3]["players"][1]["name"] == "New Guy"


class Ours:
    """The team's league from our own copy, as the reads of one ask are handed it."""
    epoch, checked_at = 0, datetime(2026, 12, 22, 23, 0, tzinfo=timezone.utc)

    def __init__(self):
        self.days = []

    async def with_days(self, periods, espn_team_id):
        self.days.append((periods, espn_team_id))
        return self


def test_the_week_is_drawn_from_one_read_of_our_copy_of_the_league(reads):
    ours = reads.state.league = Ours()
    asyncio.run(svc.read_facts(TEAM))
    # the matchup and the seven boards, with the later days' asked for together
    assert reads.asked["league"] == 1 and reads.asked["from"] == [ours] * 7
    assert ours.days == [([65, 66, 67, 68, 69], 1)]
    # what is kept of it is as old as ESPN's answer was, not as this read
    assert reads.asked["live"] == [int(ours.checked_at.timestamp() * 1000)]


def test_a_later_week_is_drawn_from_one_read_of_our_copy_of_the_league(reads):
    ours = reads.state.league = Ours()
    reads.state.weekly = ahead_week()
    asyncio.run(svc.read_ahead(TEAM, 10))
    assert reads.asked["league"] == 1 and reads.asked["from"] == [ours] * 8
    assert ours.days == [([63, 64, 65, 66, 67, 68, 69], 1)]


def test_a_part_of_the_week_read_again_comes_from_our_copy_too(reads):
    body = read_whole(reads)
    ours = reads.state.league = Ours()
    asyncio.run(svc.with_live(TEAM, body))
    asyncio.run(svc.with_today(TEAM, body))
    assert reads.asked["from"] == [ours] * 2 and ours.days == []


def test_the_verdicts_cover_everyone_on_a_board_or_roster_over_the_days_left(reads):
    reads.state.boards[66] = board(66, extra=99)
    facts = asyncio.run(svc.read_facts(TEAM))
    # the opponent's past-day row carries no id; his days ahead and the live roster do
    assert reads.asked["verdicts"] == [([OPP_NBA, FA_NBA, WEMBY_NBA], date(2026, 12, 22), date(2026, 12, 27))]
    assert facts.body["verdicts"][0]["verdict"] == "questionable"


def test_when_the_live_overlay_fails_the_matchup_stands_in(reads):
    reads.state.live = AppError("PROVIDER_UNAVAILABLE", "box scores down", status_code=502)
    facts = asyncio.run(svc.read_facts(TEAM))
    assert facts.body["live"] is None
    assert facts.body["matchup"]["your_team"]["current_score"] == 100.0


def test_an_overlay_read_into_another_matchup_period_isn_t_this_week_s(reads):
    reads.state.live = live(period=11)
    facts = asyncio.run(svc.read_facts(TEAM))
    assert facts.body["live"] is None and facts.body["matchup"]["matchup_period"] == 10


def test_a_matchup_read_without_prices_is_no_week_and_isn_t_kept(reads):
    reads.state.matchup = matchup(source=None)
    with pytest.raises(ServiceUnavailableError) as failed:
        asyncio.run(svc.read_facts(TEAM))
    assert failed.value.error_code == svc.UNAVAILABLE
    assert matchup_hold.reusable(TEAM.user_id, TEAM.team_id, 0) is None


def test_an_overlay_read_without_prices_leaves_the_priced_matchup(reads):
    reads.state.live = live(source=None)
    facts = asyncio.run(svc.read_facts(TEAM))
    assert facts.body["live"] is None
    assert facts.body["matchup"]["your_team"]["roster"][0]["avg_points"] == 52.0


def test_one_player_the_engine_doesn_t_know_leaves_the_week_priced(reads):
    reads.state.matchup.data.opponent_team.roster[0]._value_source = None
    assert asyncio.run(svc.read_facts(TEAM)).body is not None


def test_a_board_that_can_t_be_read_is_missing_and_the_rest_stand(reads):
    reads.state.broken = {67}
    facts = asyncio.run(svc.read_facts(TEAM))
    assert facts.body["boards"][4] is None
    assert facts.body["boards"][5]["scoring_period_id"] == 68


def test_without_today_s_board_no_day_is_read_and_today_is_not_known(reads):
    reads.state.broken = {None}
    facts = asyncio.run(svc.read_facts(TEAM))
    assert reads.asked["boards"] == [None]
    assert facts.body["boards"] == [None] * 7 and facts.body["today_day"] is None
    assert facts.unread is True


def test_another_provider_has_no_boards(reads):
    reads.state.provider = FantasyProvider.YAHOO
    facts = asyncio.run(svc.read_facts(TEAM))
    assert reads.asked["boards"] == []
    assert facts.body["boards"] == [None] * 7 and facts.body["today_day"] is None
    assert facts.body["live"] is not None
    assert facts.unread is False                                    # none to read, so none went unread


def test_a_team_with_no_matchup_now_has_no_week(reads):
    reads.state.matchup = MatchupResp(status=ApiStatus.SUCCESS, message="No current matchup found", data=None)
    facts = asyncio.run(svc.read_facts(TEAM))
    assert facts.body is None and facts.message == "No current matchup found"
    assert reads.asked["weekly"] == [] and reads.asked["live"] == [] and reads.asked["verdicts"] == []


# ---- a week read before, with parts of it read again ----


def read_whole(reads):
    body = asyncio.run(svc.read_facts(TEAM)).body
    for asked in reads.asked.values():
        if isinstance(asked, list):
            asked.clear()
    reads.asked["matchup"] = 0
    return body


def test_the_live_read_brings_tonight_s_box_scores_and_leaves_the_boards(reads):
    body = read_whole(reads)
    reads.state.live.data.your_team.current_score = 131.5
    again = asyncio.run(svc.with_live(TEAM, body))
    assert again["live"]["your_team"]["current_score"] == 131.5 and again["matchup"] is None
    assert again["boards"] == body["boards"] and again["week"] == body["week"]
    # the provider's matchup under them may be the one read a moment ago, whichever that was
    assert reads.asked["live"] == [0]
    assert reads.asked["boards"] == [] and reads.asked["weekly"] == [] and len(reads.asked["verdicts"]) == 1


def test_a_live_read_into_another_matchup_asks_for_the_whole_week(reads):
    body = read_whole(reads)
    reads.state.live = live(period=11)
    assert asyncio.run(svc.with_live(TEAM, body)) is None


def test_a_live_read_that_fails_is_the_caller_s_to_hear(reads):
    body = read_whole(reads)
    reads.state.live = AppError("PROVIDER_UNAVAILABLE", "ESPN is down", status_code=502)
    with pytest.raises(AppError):
        asyncio.run(svc.with_live(TEAM, body))


def test_a_live_read_without_prices_is_the_caller_s_to_hear(reads):
    body = read_whole(reads)
    reads.state.live = live(source=None)
    with pytest.raises(ServiceUnavailableError):
        asyncio.run(svc.with_live(TEAM, body))


def test_today_s_board_alone_is_read_again_while_its_lineup_stands(reads):
    body = read_whole(reads)
    locked = board(64)
    locked.players[0].locked = True
    reads.state.boards[None] = locked
    again = asyncio.run(svc.with_today(TEAM, body))
    assert reads.asked["boards"] == [None]
    assert again["boards"][1]["players"][0]["locked"] is True
    assert again["boards"][2:] == body["boards"][2:]


@pytest.mark.parametrize("changed", [dict(roster_version="v2"), dict(nba_date=DATES[2], scoring_period_id=65)])
def test_a_lineup_changed_or_a_day_turned_asks_for_the_whole_week(reads, changed):
    body = read_whole(reads)
    reads.state.boards[None] = board(64).model_copy(update=changed)
    assert asyncio.run(svc.with_today(TEAM, body)) is None


def test_a_week_that_still_calls_yesterday_today_is_asked_for_again(reads):
    reads.state.boards[None] = board(65)             # ESPN's day turned between the two reads
    body = read_whole(reads)
    assert body["today_day"] == 2
    assert asyncio.run(svc.with_today(TEAM, body)) is None


def test_a_board_that_can_t_be_read_again_leaves_the_one_held(reads):
    body = read_whole(reads)
    reads.state.broken = {None}
    assert asyncio.run(svc.with_today(TEAM, body)) == body


def test_a_strict_read_of_a_board_that_can_t_be_read_again_raises(reads):
    body = read_whole(reads)
    reads.state.broken = {None}
    with pytest.raises(svc.LineupUnread):
        asyncio.run(svc.with_today(TEAM, body, strict=True))


def test_a_week_with_no_board_for_today_is_asked_for_again(reads):
    reads.state.broken = {None}
    body = read_whole(reads)
    assert asyncio.run(svc.with_today(TEAM, body)) is None


def test_verdicts_that_can_t_be_read_again_leave_the_ones_held(reads, monkeypatch):
    body = read_whole(reads)
    assert body["verdicts"]

    async def down(*ask):
        raise RuntimeError("the database is away")

    monkeypatch.setattr(svc.AvailabilityService, "for_team", staticmethod(down))
    assert asyncio.run(svc.with_live(TEAM, body))["verdicts"] == body["verdicts"]


@pytest.mark.parametrize("anchor,expected", [
    # ESPN's today is Tuesday: Wednesday on
    (dict(nba_date=DATES[1], scoring_period_id=64, current_scoring_period_id=64, final_scoring_period_id=170),
     [(2, 65), (3, 66), (4, 67), (5, 68), (6, 69)]),
    # the season ends on Friday
    (dict(nba_date=DATES[1], scoring_period_id=64, current_scoring_period_id=64, final_scoring_period_id=67),
     [(2, 65), (3, 66), (4, 67)]),
    # before opening night ESPN's today is day 1, the Sunday before the week
    (dict(nba_date="2026-12-20", scoring_period_id=1, current_scoring_period_id=None, final_scoring_period_id=None),
     [(i, i + 2) for i in range(7)]),
    # a board that doesn't know its day
    (dict(nba_date=None, scoring_period_id=64), []),
])
def test_later_days_are_the_ones_espn_will_answer_for(anchor, expected):
    state = LineupState(provider=FantasyProvider.ESPN, team_name="t", roster_version="v", fetched_at="now", **anchor)
    assert svc.later_periods(state, DATES) == expected


def test_the_verdicts_asked_for_are_capped_at_a_fortnight_and_sixty_players():
    dates = [date(2027, 2, 9 + i).isoformat() for i in range(16)]
    days = [{"date": d, "day_type": "today" if i == 0 else "future",
             "your_team": {"roster": [{"nba_player_id": 100 + i * 5 + k} for k in range(5)]},
             "opponent_team": {"roster": [{"nba_player_id": None}, {"nba_player_id": 0}]}}
            for i, d in enumerate(dates)]
    ids, start, end = svc.verdict_ask(days, [], [None, None])
    assert ids == list(range(100, 160)) and (start, end) == (date(2027, 2, 9), date(2027, 2, 22))
    assert svc.verdict_ask([{**d, "day_type": "past"} for d in days], [], []) is None


# ---- a later week ----


def ahead_week(status=None):
    """The week as one still to come: every day a future one, with the opponent's player `status`."""
    days = [day(i, "future") for i in range(7)]
    for d in days:
        d.opponent_team.roster[0].injury_status = status
    return WeeklyMatchupResp(status=ApiStatus.SUCCESS, message="Weekly matchup",
                             data=WeeklyMatchupData(matchup_period=10, days=days))


def returning(i, back=DATES[3]):
    return Verdict(nba_player_id=OPP_NBA, game_date=DATES[i], verdict="day_to_day", decided_by="espn_injuries",
                   expected_return=back)


def test_a_later_week_has_every_day_s_board_and_no_today(reads):
    reads.state.weekly = ahead_week()
    facts = asyncio.run(svc.read_ahead(TEAM, 10))
    assert reads.asked["ahead"] == 10 and reads.asked["live"] == []
    assert reads.asked["boards"] == [63, 64, 65, 66, 67, 68, 69]          # ESPN's number for each day of the week
    assert facts.body["today_day"] is None and facts.body["live"] is None
    assert facts.body["matchup"]["opponent_team"]["team_name"] == "Rival"
    assert "returns" not in reads.asked                                    # nobody is out


def test_a_board_that_can_t_be_read_is_missing_from_a_later_week(reads):
    reads.state.weekly = ahead_week()
    reads.state.broken = {65}
    facts = asyncio.run(svc.read_ahead(TEAM, 10))
    assert [b and b["scoring_period_id"] for b in facts.body["boards"]] == [63, 64, None, 66, 67, 68, 69]


def test_a_player_out_now_is_day_to_day_from_the_day_he_is_due_back(reads):
    reads.state.weekly = ahead_week("OUT")
    reads.state.returns = [returning(3), returning(4)]
    facts = asyncio.run(svc.read_ahead(TEAM, 10))
    assert reads.asked["returns"] == ([OPP_NBA], date(2026, 12, 21), date(2026, 12, 27))
    assert [(v["nba_player_id"], v["game_date"], v["verdict"]) for v in facts.body["verdicts"]] == [
        (WEMBY_NBA, DATES[2], "questionable"), (OPP_NBA, DATES[3], "day_to_day"), (OPP_NBA, DATES[4], "day_to_day")]


def test_our_own_verdict_on_a_day_stands_over_the_day_he_is_due_back(reads, monkeypatch):
    async def for_team(nba_ids, start, end):
        return TeamAvailabilityResp(status=ApiStatus.SUCCESS, message="1", data=TeamAvailabilityData(
            start=start.isoformat(), end=end.isoformat(),
            verdicts=[Verdict(nba_player_id=OPP_NBA, game_date=DATES[3], verdict="out")]))

    monkeypatch.setattr(svc.AvailabilityService, "for_team", staticmethod(for_team))
    reads.state.weekly = ahead_week("OUT")
    reads.state.returns = [returning(3), returning(4)]
    facts = asyncio.run(svc.read_ahead(TEAM, 10))
    assert [(v["game_date"], v["verdict"]) for v in facts.body["verdicts"]] == [
        (DATES[3], "out"), (DATES[4], "day_to_day")]


def test_an_injury_list_that_can_t_be_read_leaves_espn_s_statuses_standing(reads):
    reads.state.weekly = ahead_week("INJURY_RESERVE")
    reads.state.returns = None
    facts = asyncio.run(svc.read_ahead(TEAM, 10))
    assert [v["verdict"] for v in facts.body["verdicts"]] == ["questionable"]


def test_a_later_week_with_no_opponent_yet_has_no_facts(reads):
    reads.state.matchup = MatchupResp(status=ApiStatus.SUCCESS, message="Week 20 has no opponent yet", data=None)
    facts = asyncio.run(svc.read_ahead(TEAM, 20))
    assert facts.body is None and facts.message == "Week 20 has no opponent yet"


def test_a_later_week_with_no_prices_is_no_week(reads):
    reads.state.matchup = matchup(source=None)
    with pytest.raises(ServiceUnavailableError) as refused:
        asyncio.run(svc.read_ahead(TEAM, 10))
    assert refused.value.error_code == svc.UNAVAILABLE
