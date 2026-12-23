"""
Integration: get_checkin_board (services/ai/checkin_board.py) over the real schema: the parts that are
the database's (Dime's notes and calls, the moves' results, the automations, the news and the player
cards), in the shapes the tables hold. What ESPN and the features service answer is left unread, which
is also what a check-in gets when they are down.
"""

import asyncio
import json
from datetime import date, datetime, timedelta, timezone

import pytest

from cv_core.nba_calendar import fantasy_day
from db.models.ai_conversations import AiMemory
from db.models.autopilot import AiCheckin, AiDecision
from services.ai import agent, checkin_board, proposals, tools
# The tables both services use are on their way to cv-core (backend#285), so they come from the modules that
# read them: these imports hold before and after the move
from services.ai.checkins import Team
from services.ai.spend_report import User
from services.ai.timeline import MoveOutcome
from services.news_service import NewsItem, NewsItemPlayer, Player

pytestmark = pytest.mark.integration

WEMBY, SCRUB = 1641705, 104
NOW = datetime.now(timezone.utc)
TODAY = fantasy_day(NOW)
YESTERDAY = TODAY - timedelta(days=1)


@pytest.fixture
def team(integration_db, monkeypatch):
    user = User.create(email="dime@courtvision.dev", clerk_user_id="user_dime", created_at=NOW)
    info = {"provider": "espn", "league_id": 1001, "team_name": "Atlas", "year": 2027, "espn_team_id": 1}
    row = Team.create(user_id=user.user_id, team_identifier="1001Atlas", league_info=json.dumps(info))
    for pid, espn_id, name in ((WEMBY, 5104157, "Victor Wembanyama"), (SCRUB, 13, "Some Scrub")):
        Player.create(id=pid, espn_id=espn_id, name=name, name_normalized=name.lower())
    AiMemory.create(user_id=user.user_id, team_id=row.team_id, kind="plan", text="Stream guards", author="dime",
                    recheck_on=TODAY + timedelta(days=2))
    AiMemory.create(user_id=user.user_id, team_id=None, kind="preference", text="Never drop Wemby", author="user")
    checkins = [AiCheckin.create(team_id=row.team_id, user_id=user.user_id, kind="morning", nba_date=day, manual=False,
                                 due_at=NOW, state="done", started_at=NOW)
                for day in (YESTERDAY - timedelta(days=3), YESTERDAY)]
    for checkin, summary in zip(checkins, ("An older call", "Hold the lineup")):
        AiDecision.create(checkin_id=checkin.id, user_id=user.user_id, team_id=row.team_id, area="lineup",
                          automation="auto_lineup", call="hold", summary=summary, reason="He plays tonight",
                          verdict="agree", verdict_at=NOW)
    window = {"start": YESTERDAY.isoformat(), "end": YESTERDAY.isoformat(), "net": 6.5, "complete": True}
    MoveOutcome.create(
        provider="espn", provider_league_id="1001", season=2027, provider_team_id=1, team_name="Atlas",
        scoring_period_id=60, nba_date=YESTERDAY, add_player_id=13, add_nba_id=SCRUB, add_name="Some Scrub",
        drop_player_id=99, drop_nba_id=None, drop_name="Gone Guy", paired=True, source="you", team_id=row.team_id,
        format="points", windows={"day": window, "matchup": {**window, "complete": False}}, net_points=6.5)
    item = NewsItem.create(source="espn_player_news", source_item_id="rw-1", kind="availability",
                           headline="Wemby: Available Tuesday", published_at=NOW - timedelta(hours=2), body="He will play.", raw={})
    NewsItemPlayer.create(news_item=item, player=WEMBY, linked_by="espn_id")

    async def down(*args, **kw):
        raise RuntimeError("ESPN is down")
    monkeypatch.setattr(checkin_board, "_week", down)
    monkeypatch.setattr(checkin_board, "_win_chance", down)
    monkeypatch.setattr(proposals, "_board", down)

    async def lineup(team, league_info, args):
        player = {"player_id": WEMBY, "name": "Victor Wembanyama", "team": "SAS", "slot": "C", "injury": None,
                  "eligible_slots": ["C"], "ros_per_game": 58.0}
        return {"players": [player], "fill": {"moves": [], "unfilled": []}, "to_ir": [], "can_write": True,
                "write_blocked_reason": None}
    monkeypatch.setattr(proposals, "get_lineup", lineup)
    return row


def _board(team, **kw):
    raw = {"team_id": team.team_id, "players": [SCRUB], **{k: v.isoformat() for k, v in kw.items()}}
    outcome = asyncio.run(tools.run_tool("get_checkin_board", raw, ctx=tools.ToolContext(user_id=team.user_id_id),
                                         allowed=agent.CHECKIN_RUN_ALLOWED))
    assert not outcome.is_error, outcome.content
    return json.loads(outcome.content)


def test_the_stored_half_of_the_board(team):
    out = _board(team, night=YESTERDAY, calls_since=YESTERDAY)
    assert {line.split(":")[0] for line in out["unread"]} == {"week", "win_chance"}
    # Only the night's own calls, with their reasons and what the user made of them
    assert out["decisions"] == [{"date": YESTERDAY.isoformat(), "checkin": "morning", "call": "hold", "area": "lineup",
                                 "summary": "Hold the lineup", "reason": "He plays tonight", "user_says": "agree"}]
    notes = {n["text"]: n for n in out["notes"]}
    assert notes["Stream guards"]["recheck_on"] == (TODAY + timedelta(days=2)).isoformat()
    assert "author" not in notes["Stream guards"] and notes["Never drop Wemby"]["author"] == "user"
    assert out["moves"] == [{"date": YESTERDAY.isoformat(), "by": "you", "add": {"player_id": SCRUB, "name": "Some Scrub"},
                             "drop": {"player_id": None, "name": "Gone Guy"}, "day": [6.5, "final"],
                             "matchup": [6.5, "so far"]}]
    assert [row[1:] for row in out["news"]] == [["espn_player_news", "Victor Wembanyama", "Wemby: Available Tuesday"]]
    assert [p["player_id"] for p in out["players"]["players"]] == [SCRUB]
    assert "auto_lineup" in out["automations"] and out["roster"]["rows"][0][1] == "Victor Wembanyama"


def test_a_morning_s_calls_are_the_latest_without_their_reasons(team):
    out = _board(team)
    assert [d["summary"] for d in out["decisions"]] == ["Hold the lineup", "An older call"]
    assert "reason" not in out["decisions"][0] and "moves" not in out


def test_a_yahoo_team_keeps_no_ledger_and_that_is_nothing_missing(team):
    Team.update(league_info=json.dumps({"provider": "yahoo", "league_id": 7, "team_name": "Atlas", "year": 2027,
                                        "yahoo_team_key": "466.l.7.t.1"})).where(Team.team_id == team.team_id).execute()
    out = _board(team, night=YESTERDAY)
    assert "moves" not in out and not any(line.startswith("moves") for line in out["unread"])


def test_someone_else_s_team_has_no_board(team):
    outcome = asyncio.run(tools.run_tool("get_checkin_board", {"team_id": team.team_id},
                                         ctx=tools.ToolContext(user_id=team.user_id_id + 1)))
    assert outcome.is_error
    assert "isn't" in outcome.content or "not one of the user's" in outcome.content
