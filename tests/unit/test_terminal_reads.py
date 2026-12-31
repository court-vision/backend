"""
services/desks/terminal_reads.py: the words a night and a time are said in, whose news is read, and what
goes with a read when part of it can't be had. The week and the features service are stood in for
(tests/api/test_api_terminal_reads.py checks the routes).
"""

import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from cv_core.errors import BadRequestError, NotFoundError, ServiceUnavailableError
from schemas.common import ApiStatus
from schemas.daily_actions import DailyAction, DailyActionPlayer, DailyActionsData, DailyActionTransaction
from schemas.games import GameInfo, GamesOnDateData, GamesOnDateResp
from schemas.lineup_editor import LineupMoveResult
from schemas.streamer import StreamerPlayerResp
from services.nba import news_service
from services.desks import week_desk
from services.desks import terminal_reads as svc

TEAM = SimpleNamespace(team_id=7, user_id=42)
WED = date(2026, 12, 23)
NOW = datetime(2026, 12, 23, 20, 0, tzinfo=timezone.utc)          # 3 PM in New York, 2 PM in Chicago


@pytest.mark.unit
@pytest.mark.parametrize("word, on", [
    (None, WED), ("tonight", WED), ("Yesterday", date(2026, 12, 22)), ("tomorrow", date(2026, 12, 24)),
    ("wed", WED), ("tue", date(2026, 12, 29)), ("friday", date(2026, 12, 25)),
    ("12/25", date(2026, 12, 25)), ("1-3", date(2027, 1, 3)), ("11/30", date(2026, 11, 30)),
    ("2026-11-10", date(2026, 11, 10)), ("2/29", date(2028, 2, 29)),
])
def test_a_night_is_named_in_a_word(word, on, monkeypatch):
    today = date(2027, 12, 1) if word == "2/29" else WED
    assert svc.night(word, today) == on


@pytest.mark.unit
@pytest.mark.parametrize("word", ["tu", "13/45", "2/29", "next week", "2026-13-01"])
def test_a_night_that_isnt_one_is_refused_in_words(word):
    with pytest.raises(BadRequestError) as refused:
        svc.night(word, WED)
    assert refused.value.error_code == "NIGHT_INVALID" and f"no night named {word}" in refused.value.message


@pytest.mark.unit
def test_a_time_is_said_as_briefly_as_it_can_be():
    def said(**ago):
        return svc.moment(NOW - timedelta(**ago), "America/Chicago", NOW)
    assert said(hours=1) == "1:00P"
    assert said(hours=14) == "12:00A"
    assert said(hours=20) == "Tue 6:00P"
    assert said(days=9) == "12/14"
    assert svc.moment(NOW, None, NOW) == "3:00P", "Eastern without a zone"
    assert svc.moment(None, None, NOW) is None


# ---- today's moves ----


def slot(player, frm, to, role="start"):
    return LineupMoveResult(player_id=player, name="", from_slot_id=frm, from_slot="", to_slot_id=to, to_slot="", role=role)


def move(kind, moves=(), other=None, **more):
    return DailyAction(id=kind, kind=kind, title=kind, moves=list(moves), counterpart=other,
                       player=DailyActionPlayer(player_id=1, nba_player_id=11, name="Victor Wembanyama", team="SAS"), **more)


HART = DailyActionPlayer(player_id=2, name="Josh Hart", team="NYK")
PICK = DailyActionTransaction(pickup=StreamerPlayerResp(
    player_id=1, name="Victor Wembanyama", team="SAS", valid_positions=["C"], avg_points_last_n=50.0,
    avg_points_season=50.0, games_remaining=2, has_b2b=False, b2b_game_count=0, game_days=[1], streamer_score=1.0, injured=False))


@pytest.mark.unit
@pytest.mark.parametrize("action, write, other", [
    (move("start", [slot(1, 12, 11)]), "start", None),
    (move("start", [slot(1, 12, 11), slot(2, 11, 12, "bench")], HART), "swap", "Josh Hart"),
    (move("scratch", [slot(1, 12, 11), slot(2, 11, 12, "bench")], HART), "swap", "Josh Hart"),
    # a third player shifts to make the room: that takes the whole lineup's command
    (move("start", [slot(1, 12, 4), slot(3, 4, 11, "shift"), slot(2, 11, 12, "bench")], HART), "auto", None),
    (move("ir_in", [slot(1, 4, 13, "shift")]), "ir", None),
    (move("ir_out", [slot(1, 13, 12, "shift")]), "bench", None),
    (move("ir_out", [slot(1, 13, 4)]), "start", None),
    (move("ir_out", blocked_reason="roster_full"), None, None),
    (move("add", transaction=PICK), "add", None),
    (move("add_drop", other=HART, transaction=PICK), "add", "Josh Hart"),
])
def test_a_move_of_today_names_the_command_that_makes_it(action, write, other):
    found = svc.todays_moves(DailyActionsData(nba_date="2026-12-23", actions=[action]), None)
    made = found.moves[0]
    assert found.day == "Wed 12/23" and made.write == write and made.player.nba_id == 11
    assert (made.other and made.other.name) == other


@pytest.mark.unit
def test_todays_times_are_on_the_readers_clock():
    late = move("start", [slot(1, 12, 11)], detail="@ LAL · 10:30 PM · UT over Josh Hart (no game today)")
    noon = move("add", transaction=PICK, detail="plays tonight vs LAL · 12:00 PM · 24.1 tonight")
    data = DailyActionsData(nba_date="2026-12-23", actions=[late, noon])
    said = [m.detail for m in svc.todays_moves(data, "Europe/London").moves]
    assert said == ["@ LAL · 3:30A · UT over Josh Hart (no game today)", "plays tonight vs LAL · 5:00P · 24.1 tonight"]
    assert "10:30P" in svc.todays_moves(data, None).moves[0].detail, "Eastern without a zone"


# ---- games ----


def slate(monkeypatch, games):
    async def on_date(on):
        data = None if games is None else GamesOnDateData(date=on.isoformat(), games=games, count=len(games))
        return GamesOnDateResp(status=ApiStatus.SUCCESS if data else ApiStatus.ERROR, message="", data=data)
    monkeypatch.setattr(svc.GamesService, "get_games_on_date", staticmethod(on_date))


GAME = GameInfo(game_id="1", game_date="2026-12-23", home_team="SAS", away_team="LAL", status="scheduled",
                start_time_et="20:00")


@pytest.mark.unit
def test_a_team_whose_week_cant_be_read_still_has_the_nights_games(monkeypatch):
    slate(monkeypatch, [GAME])
    asked = []

    async def down(team, ask, **kw):
        raise ServiceUnavailableError("ESPN_DOWN", "ESPN is down")

    async def read_out(week, facts, ask, context, **given):
        asked.append((week, ask, given))
        return {"games": given["games"]}

    monkeypatch.setattr(week_desk, "terminal_read", down)
    monkeypatch.setattr(week_desk, "read_out", read_out)
    found = asyncio.run(svc.games(TEAM, "2026-12-23", None))
    assert found.data["games"][0]["home_team"] == "SAS"
    assert asked[0][:2] == (None, {"what": "games", "date": "2026-12-23"})


@pytest.mark.unit
def test_games_that_cant_be_read_say_so(monkeypatch):
    slate(monkeypatch, None)
    with pytest.raises(ServiceUnavailableError) as said:
        asyncio.run(svc.games(None, None, None))
    assert said.value.error_code == "GAMES_UNAVAILABLE"


# ---- news ----


def item(**kw):
    return news_service.Item(**{**dict(
        id=1, source="Rotowire", kind="injury", headline="Wembanyama (calf) questionable for Wednesday", body="b" * 400,
        url="https://example.test/1", attribution=None, published_at=NOW - timedelta(hours=1),
        players=((1641705, "Victor Wembanyama"),), teams=("SAS",)), **kw})


@pytest.fixture
def news(monkeypatch):
    seen = SimpleNamespace(feeds=[], player=SimpleNamespace(id=1641705, name="Victor Wembanyama"), week=None, reads=[])

    async def run_db(name, fn, *args):
        return seen.player

    async def verdict_for(player_id, today):
        return {"game_date": "2026-12-23", "has_game": True, "verdict": "day_to_day", "final": False,
                "decided_by": "espn_injuries", "reason": "Calf", "detail": None, "expected_return": "2026-12-28",
                "previous_verdict": None, "changed_at": (NOW - timedelta(hours=20)).isoformat()}

    async def player_news(player_id, **kw):
        return [item()]

    async def feed(**kw):
        seen.feeds.append(kw)
        return [item()]

    async def current_week(team, read="kept"):
        seen.reads.append(read)
        return seen.week

    monkeypatch.setattr(svc, "run_db", run_db)
    monkeypatch.setattr(svc, "datetime", SimpleNamespace(now=lambda tz: NOW, fromisoformat=datetime.fromisoformat))
    for name, fn in (("verdict_for", verdict_for), ("player_news", player_news), ("news_feed", feed)):
        monkeypatch.setattr(news_service, name, fn)
    monkeypatch.setattr(week_desk, "current_week", current_week)
    return seen


@pytest.mark.unit
def test_a_players_news_opens_with_whether_he_plays(news):
    found = asyncio.run(svc.news(None, player=1641705, tz="America/Chicago")).data
    assert found.player.name == "Victor Wembanyama"
    assert found.verdict.model_dump() == {"word": "day to day", "day": "Wed 12/23", "why": "Calf",
                                          "source": "ESPN's injury list", "back": "12/28", "since": "Tue 6:00P"}
    assert found.items[0].at == "1:00P" and len(found.items[0].body) == news_service.BODY_CHARS + 1

    news.player = None
    with pytest.raises(NotFoundError):
        asyncio.run(svc.news(None, player=5))


@pytest.mark.unit
def test_the_box_scores_code_isnt_printed_as_an_injury():
    found = {"game_date": "2026-12-22", "has_game": True, "verdict": "out", "decided_by": "nba_boxscore",
             "reason": "INACTIVE_INJURY", "expected_return": None, "changed_at": None}
    verdict = svc._verdict(found, None, NOW)
    assert (verdict.word, verdict.why, verdict.source) == ("out", None, "the NBA box score")


def week_of(live, days=()):
    return week_desk.Week(body={"week": {"matchup_period": 10, "days": list(days)}, "live": live, "matchup": None,
                                "boards": None, "today_day": None, "verdicts": []}, read_at=1, history=[], boards_id="b")


@pytest.mark.unit
def test_a_teams_news_is_its_rosters(news):
    news.week = week_of({"your_team": {"roster": [{"nba_player_id": 1641705}, {"nba_player_id": None}]}})
    found = asyncio.run(svc.news(TEAM)).data
    assert news.feeds[0]["player_ids"] == [1641705]
    assert news.reads == ["live"], "a player added in ESPN's own app is on the roster at once"
    assert found.player is None and found.items[0].body is None
    assert found.items[0].players[0].nba_id == 1641705

    # Without a live matchup, the first day still to play has the roster.
    day = {"day_type": "today", "your_team": {"roster": [{"nba_player_id": 77}]}}
    news.week = week_of(None, [{"day_type": "past", "your_team": {"roster": []}}, day])
    asyncio.run(svc.news(TEAM))
    assert news.feeds[1]["player_ids"] == [77]

    asyncio.run(svc.news(None))
    assert "player_ids" not in news.feeds[2], "the league's, outside a team"


@pytest.mark.unit
def test_a_team_with_no_matchup_has_no_news_of_its_own(news):
    news.week = week_desk.NoWeek(ApiStatus.SUCCESS, "No current matchup found")
    found = asyncio.run(svc.news(TEAM))
    assert found.data is None and found.message == "No current matchup found" and news.feeds == []


# ---- the chance to win ----


@pytest.mark.unit
def test_no_live_matchup_no_chance(monkeypatch):
    async def never(*a, **kw):
        raise AssertionError("nothing to price")
    monkeypatch.setattr(svc.matchup_whatif, "projection", never)
    assert asyncio.run(svc._chance(TEAM, week_of(None))) is None
