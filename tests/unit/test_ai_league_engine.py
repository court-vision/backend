"""
What Dime reads from the rest of the app since the "Dime's new tools and data" audit (2026-12-07):

- the Team desk's league engine (services/dime/league_engine.py): get_league_outlook, test_move and
  find_trades, in the AI desk's chats only, NBA ids in and no ESPN id out;
- its roster priced as the Week desk prices it (services/dime/prices.py): ros_per_game on get_matchup's
  rows, expected_on_day on get_lineup's, the matchup's win_chance, and the projection's note on
  get_player_status.

The desk's services are stubbed: what they compute is tested beside them.
"""

import asyncio
import json
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from typestry import features

from cv_core.errors import BadRequestError
from services.dime import agent, league_engine as le, prices as ai_prices, tools
from services.numbers import live_projection as live
from services.scoring.resolver import ResolvedScoring
from tests.features_standin import whole

pytestmark = pytest.mark.unit

MON = date(2026, 12, 7)


def run(coro):
    return asyncio.run(coro)


# ---- the definitions ----------------------------------------------------------------------


@pytest.mark.parametrize("tool, model", [
    (le.GET_LEAGUE_OUTLOOK, le.LeagueOutlookInput),
    (le.TEST_MOVE, le.TestMoveInput),
    (le.FIND_TRADES, le.FindTradesInput),
])
def test_the_definitions_match_their_inputs_and_carry_no_digits(tool, model):
    assert set(tool["input_schema"]["properties"]) == set(model.model_fields)
    assert set(tool["input_schema"]["required"]) == {n for n, f in model.model_fields.items() if f.is_required()}
    assert tool["input_schema"]["additionalProperties"] is False
    assert not any(ch.isdigit() for ch in tool["description"])
    assert tool["name"] in agent.STATUS


def test_the_engine_comes_after_the_asks_in_the_ai_desk_s_list_and_nowhere_else():
    names = [t["name"] for t in agent.TOOLS]
    at = names.index("get_league_outlook")
    assert names[at - 1] == "cancel_ask" and names[at:at + 3] == ["get_league_outlook", "test_move", "find_trades"]
    assert agent.TOOLS[:len(agent._BASE)] == agent._BASE              # the cached prefix is unchanged
    assert le.LEAGUE_ENGINE_TOOL_NAMES <= agent.ALLOWED
    # a check-in's list (written fresh each run) and a draft note's stay the size they were
    for allowed, listed in ((agent.CHECKIN_ALLOWED, agent.CHECKIN_TOOLS), (agent.DRAFT_ALLOWED, agent.DRAFT_TOOLS)):
        assert not (le.LEAGUE_ENGINE_TOOL_NAMES & allowed)
        assert not (le.LEAGUE_ENGINE_TOOL_NAMES & {t["name"] for t in listed})
    out = run(tools.run_tool("find_trades", {"team_id": 22}, ctx=tools.ToolContext(user_id=42),
                             allowed=agent.CHECKIN_ALLOWED))
    assert out.is_error and out.content == "Unknown tool: find_trades"


def test_a_move_names_someone_and_a_trade_window_is_one_the_desk_knows():
    with pytest.raises(ValueError):
        le.TestMoveInput(team_id=22)
    assert le.TestMoveInput(team_id=22, drop=[1]).drop == [1]
    with pytest.raises(ValueError):
        le.FindTradesInput(team_id=22, window="next_week")
    assert le.FindTradesInput(team_id=22).window == "rest_of_season"


# ---- what comes back ------------------------------------------------------------------------


PROJECTION = {
    "league_name": "League", "format": "points", "today": "2026-12-07", "projection_as_of": "2026-12-07",
    "teams_count": 2, "playoff_teams": 1, "seed_tiebreaker": "points_for", "lineup_slots": {"PG": 1},
    "current_matchup": 8, "regular_season_matchups": 18, "playoff_matchups": [19, 20], "playoff_weeks": [19, 20],
    "incomplete_weeks": [], "typical_week": 900.0, "simulations": 2000, "in_playoffs": False,
    "benchmarks": {"regular_season": {"you": 950.0, "rank": 1, "median": 900.0, "low": 880.0, "high": 920.0,
                                      "line": 900.0, "best": 950.0, "worst": 850.0, "teams": 2},
                   "playoffs": {"you": 960.0, "rank": 1, "median": 910.0, "low": None, "high": None,
                                "line": 910.0, "best": 960.0, "worst": 860.0, "teams": 2}},
    "teams": [
        {"league_team_id": 3, "team_name": "Mine", "mine": True, "standing": 1, "wins": 6, "losses": 1, "ties": 0,
         "points_for": 6500.0, "points_against": 6000.0, "regular_season_week": 950.0, "regular_season_rank": 1,
         "playoff_week": 960.0, "playoff_rank": 1, "projected_wins": 13.5, "playoff_odds": 0.91,
         "title_odds": 0.42, "seed_odds": [0.8, 0.2], "players_projected": 13, "players_unprojected": []},
        {"league_team_id": 5, "team_name": "Theirs", "mine": False, "standing": 2, "wins": 1, "losses": 6,
         "ties": 0, "points_for": 6000.0, "points_against": 6500.0, "regular_season_week": 850.0,
         "regular_season_rank": 2, "playoff_week": 860.0, "playoff_rank": 2, "projected_wins": 4.5,
         "playoff_odds": 0.09, "title_odds": 0.03, "seed_odds": [0.2, 0.8], "players_projected": 12,
         "players_unprojected": ["Rookie"]},
    ],
    "matchups": [
        {"matchup": 7, "weeks": [7], "start": "2026-11-30", "end": "2026-12-06", "status": "final",
         "playoffs": False, "schedule_incomplete": False, "opponent": "Theirs", "opponent_league_team_id": 5,
         "you": 1000.0, "opponent_score": 900.0, "result": "W"},
        {"matchup": 8, "weeks": [8], "start": "2026-12-07", "end": "2026-12-13", "status": "current",
         "playoffs": False, "schedule_incomplete": False, "opponent": "Theirs", "opponent_league_team_id": 5,
         "you": 940.0, "rank": 1, "median": 900.0, "opponent_score": 870.0, "win_chance": 0.71},
    ],
    "notes": ["Seeds by record."],
}


def test_the_outlook_keeps_the_matchups_to_play_and_the_seed_odds_of_the_user_s_team_alone():
    out = le.outlook(22, PROJECTION)
    assert out["team_id"] == 22 and "lineup_slots" not in out
    assert out["my_matchups"] == [{
        "matchup": 8, "status": "current", "start": "2026-12-07", "end": "2026-12-13", "playoffs": False,
        "schedule_incomplete": False, "opponent": "Theirs", "opponent_league_team_id": 5,
        "projected_you": 940.0, "projected_opponent": 870.0, "win_chance": 0.71}]
    mine, theirs = out["teams"]
    assert (mine["mine"], mine["seed_odds"], mine["playoff_odds"], mine["title_odds"]) == (True, [0.8, 0.2], 0.91, 0.42)
    assert "seed_odds" not in theirs and "mine" not in theirs and theirs["players_unprojected"] == ["Rookie"]
    assert out["benchmarks"]["regular_season"] == {"you": 950.0, "rank": 1, "median": 900.0, "line": 900.0,
                                                   "best": 950.0, "worst": 850.0, "teams": 2}


def _mp(name, espn_id, nba_id):
    return {"name": name, "espn_id": espn_id, "player_id": nba_id, "nba_team": "SAS", "positions": ["C"],
            "per_game": 52.0, "season_value": 2600.0}


def test_no_espn_id_survives_a_tested_move_or_a_found_trade():
    tested = le.tested(22, {"league_name": "League", "today": "2026-12-07", "notes": [], **whole(features.MoveTest, {
        "from_day": "2026-12-08", "move": {"give": [_mp("Victor Wembanyama", 4610139, 1641705)]},
        "you": {"league_team_id": 3, "team_name": "Mine", "before": {"playoff_odds": 0.9},
                "after": {"playoff_odds": 0.8}, "change": {"playoff_odds": -0.1}},
        "matchups": [{"matchup": 8, "status": "current", "before": {"you": 940.0, "opponent_score": 870.0,
                                                                     "win_chance": 0.7, "rank": 1},
                      "after": {"you": 900.0, "opponent_score": 870.0, "win_chance": 0.6, "rank": 2}}],
        "simulations": 2000})})
    assert "4610139" not in json.dumps(tested)
    assert tested["move"]["give"][0]["player_id"] == 1641705
    assert tested["my_matchups"][0]["after"] == {"projected_you": 900.0, "projected_opponent": 870.0,
                                                 "win_chance": 0.6}
    found = le.trades(22, {**whole(features.FoundTrades, {
        "trades": [{"give": [_mp("A", 1, 11)], "get": [_mp("B", 2, 12)]}] * 7,
        "free_agent_moves": [{"add": _mp("C", 3, 13)}]}), "window": {"key": "rest_of_season"}}, 2)
    assert len(found["trades"]) == 2 and found["trades_found"] == 7
    assert "espn_id" not in json.dumps(found)


# ---- NBA ids in -------------------------------------------------------------------------------


def _ids(monkeypatch, found):
    async def run_db(name, fn, *args):
        return found
    monkeypatch.setattr(le, "run_db", run_db)


def test_a_move_is_sent_to_the_tester_in_espn_ids_and_its_refusal_comes_back_in_nba_ids(monkeypatch):
    from services.numbers import league_moves_service

    _ids(monkeypatch, {1641705: 4610139, 1630178: 4278104, 1629029: 3936299})
    seen = {}

    async def move_test(league_info, move, league_now=None):
        seen["move"] = move
        raise BadRequestError("LEAGUE_MOVE_NOT_THEIRS", "Player 4278104 isn't on Theirs's roster")
    monkeypatch.setattr(league_moves_service, "move_test", move_test)

    args = le.TestMoveInput(team_id=22, give=[1641705], get=[1630178], drop=[1629029], partner_league_team_id=5)
    with pytest.raises(BadRequestError) as refused:
        run(le.test_move(22, SimpleNamespace(provider="espn"), args))
    move = seen["move"]
    assert (move.give, move.get, move.add, move.drop, move.partner) == ((4610139,), (4278104,), (), (3936299,), 5)
    assert refused.value.error_code == "LEAGUE_MOVE_NOT_THEIRS"
    assert refused.value.message == "Player 1630178 isn't on Theirs's roster"


def test_a_player_with_no_espn_match_or_no_row_is_refused_by_his_player_id(monkeypatch):
    _ids(monkeypatch, {1641705: None})
    with pytest.raises(BadRequestError, match="ESPN has no player matched to player_id 1641705"):
        run(le.to_espn([1641705]))
    _ids(monkeypatch, {})
    with pytest.raises(BadRequestError, match="No player with player_id 77"):
        run(le.to_espn([77]))


def test_the_finder_is_asked_for_the_user_s_team_window_and_partner(monkeypatch):
    from services.numbers import league_moves_service
    seen = {}

    async def finder(team_id, league_info, *, window=None, partner=None, league_now=None):
        seen.update(team_id=team_id, window=window, partner=partner)
        return {"trades": [], "notes": ["none"]}
    monkeypatch.setattr(league_moves_service, "find_trades", finder)

    out = run(le.find_trades(22, SimpleNamespace(), le.FindTradesInput(team_id=22, window="playoffs",
                                                                       partner_league_team_id=5)))
    assert seen == {"team_id": 22, "window": "playoffs", "partner": 5}
    assert out["trades"] == [] and out["notes"] == ["none"]


def test_the_tools_check_the_team_is_the_user_s_before_reading_the_league(monkeypatch):
    from services.numbers import league_projection_service
    called = []

    async def owned(ctx, team_id):
        called.append(team_id)
        raise BadRequestError("TEAM_NOT_FOUND", "That team is not one of the user's teams")

    async def projection(league_info):
        called.append("projection")
    monkeypatch.setattr(tools, "_owned", owned)
    monkeypatch.setattr(league_projection_service, "league_projection", projection)

    out = run(tools.run_tool("get_league_outlook", {"team_id": 23}, ctx=tools.ToolContext(user_id=42),
                             allowed=agent.ALLOWED))
    assert out.is_error and called == [23]


# ---- the roster priced as the Week desk prices it ------------------------------------------------


POINTS = ResolvedScoring("points", None, True, {"pts": 1.0, "reb": 1.0})


def _live(pid, team="SAS", parts=None):
    return live.LivePlayer(player_id=pid, name=f"P{pid}", espn_id=9000 + pid, name_normalized=f"p{pid}", team=team,
                           parts=parts or {})


def test_roster_prices_are_the_engine_s_under_the_team_s_scoring(monkeypatch):
    from services.numbers import stream_rank

    asked = {}

    async def player_prices(league_info, nba_ids, *, team_id=None, days=(), points_only=False, context=None, **kw):
        asked.update(ids=list(nba_ids), team_id=team_id, days=list(days), points_only=points_only)
        return {1: stream_rank.PlayerPrices(30.0, (30.0, None)), 2: stream_rank.PlayerPrices(15.0, (15.0, None))}

    monkeypatch.setattr(stream_rank, "player_prices", player_prices)
    tue = MON + timedelta(days=1)

    found = run(ai_prices.roster_prices(SimpleNamespace(), 22, [1, 2, None, 3], days=[MON, tue]))

    # points leagues only, as the tools describe the fields; the team's own scoring
    assert asked == {"ids": [1, 2, 3], "team_id": 22, "days": [MON, tue], "points_only": True}
    assert ai_prices.on_day(found, 1, MON) == 30.0
    assert ai_prices.on_day(found, 1, tue) is None                                # no game that day
    assert ai_prices.on_day(found, 1, MON + timedelta(days=2)) is None            # a day not asked
    assert ai_prices.ros_per_game(found, 2) == 15.0
    assert ai_prices.ros_per_game(found, 3) is None and ai_prices.ros_per_game(None, 1) is None


async def _sync(value):
    return value


def test_a_failed_price_read_is_no_prices(monkeypatch):
    from services.numbers import stream_rank
    from services.numbers.optimizer_client import unavailable

    async def down(*a, **k):
        raise unavailable()

    monkeypatch.setattr(stream_rank, "player_prices", down)
    assert run(ai_prices.roster_prices(SimpleNamespace(), 22, [1])) is None
    assert run(ai_prices.roster_prices(SimpleNamespace(), 22, [None])) is None


class _Prices:
    def __init__(self, ros, day):
        self.ros, self.day = ros, day

    def season(self, nba_id):
        return self.ros.get(nba_id)

    def on(self, nba_id, day):
        return self.day.get(nba_id)


def test_the_matchup_carries_both_rosters_rest_of_season_prices_and_a_win_chance(monkeypatch):
    from services.desks.matchup_service import MatchupService

    def player(espn_id, nba_id, name):
        return SimpleNamespace(player_id=espn_id, nba_player_id=nba_id, name=name, team="SAS", position="C",
                               lineup_slot="C", avg_points=48.0, games_remaining=3, injured=False, injury_status=None)

    md = SimpleNamespace(
        matchup_period=8, matchup_period_start="2026-12-07", matchup_period_end="2026-12-13", scoring_format="points",
        projected_margin=60.0, category_comparison=None, projected_category_comparison=None,
        your_team=SimpleNamespace(team_name="Mine", current_score=300.0, projected_score=960.0,
                                  roster=[player(4610139, 1641705, "Victor Wembanyama")]),
        opponent_team=SimpleNamespace(team_name="Theirs", current_score=250.0, projected_score=900.0,
                                      roster=[player(1, 7, "Other"), player(2, None, "Unmapped")]),
    )

    async def matchup(user_id, team_id, window, league_now=None):
        return SimpleNamespace(data=md, message="ok")

    async def owned(ctx, team_id):
        return SimpleNamespace(team_id=team_id, league=None), SimpleNamespace(provider="yahoo")

    seen = {}

    async def roster_prices(league_info, team_id, nba_ids, days=()):
        seen["ids"] = list(nba_ids)
        return _Prices({1641705: 51.3, 7: 20.0}, {})

    priced = [SimpleNamespace(before=1010.0, opponent=940.0, chance_before=0.7184, categories=None)]

    async def projection(md_, league_info, team_id, *, caller):
        return priced[0]

    monkeypatch.setattr(MatchupService, "get_matchup_by_team_id", staticmethod(matchup))
    monkeypatch.setattr(tools, "_owned", owned)
    monkeypatch.setattr(ai_prices, "roster_prices", roster_prices)
    monkeypatch.setattr(tools.matchup_whatif, "projection", projection)

    out = run(tools.run_tool("get_matchup", {"team_id": 22}, ctx=tools.ToolContext(user_id=42)))
    body = json.loads(out.content)

    assert seen["ids"] == [1641705, 7, None]
    assert body["your_roster"][0]["ros_per_game"] == 51.3 and body["your_roster"][0]["avg_value"] == 48.0
    assert body["opponent_roster"][0]["ros_per_game"] == 20.0
    assert "ros_per_game" not in body["opponent_roster"][1]
    # the pricing engine's chance and finals (services/numbers/matchup_whatif.py)
    assert body["win_chance"] == 0.718 and body["win_chance_finals"] == {"you": 1010.0, "opponent": 940.0}

    priced[0] = None                                       # the features service couldn't price it: no guess
    body = json.loads(run(tools.run_tool("get_matchup", {"team_id": 22}, ctx=tools.ToolContext(user_id=42))).content)
    assert "win_chance" not in body and "win_chance_finals" not in body


def test_no_prices_leave_the_rows_as_they_were():
    row = ai_prices.priced({"player_id": 1}, ros_per_game=None, expected_on_day=None)
    assert row == {"player_id": 1}


def test_the_projection_s_note_is_its_one_line_reason(live_snapshot, monkeypatch):
    monkeypatch.setattr(ai_prices, "run_db", lambda name, fn, *a: _sync(fn(*a)))
    monkeypatch.setattr("core.settings.settings.nba_season", "2026-27")
    monkeypatch.setattr("cv_core.db.models.nba.player_injuries.PlayerInjury.get_current_status",
                        lambda pid, day: SimpleNamespace(expected_return=date(2026, 12, 15)) if pid == 1 else None)
    out_until = {"known": {"return_date": "2026-12-15", "out_next": True}}
    back = {"known": {"return_date": "2026-12-15", "out_next": False}}
    live_snapshot([_live(1, parts=out_until), _live(2), _live(3, parts=back)], as_of=MON)

    note = run(ai_prices.projection_note(1, today=MON))
    assert note["as_of"] == "2026-12-07" and note["reason"] == "Out until about Dec 15 (ESPN's estimate)"
    assert run(ai_prices.projection_note(2, today=MON)) is None                   # nothing to say about him
    assert run(ai_prices.projection_note(3, today=MON)) is None                   # a day on file, and he plays
    assert run(ai_prices.projection_note(77, today=MON)) is None                  # not carried
