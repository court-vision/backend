"""
services/desks/sample_week/to_look_at.py, football's: a made-up week as the facts a real team's is read into.
17:40 ET on Sunday 2026-11-15 of week 10, whose lineup day is Tuesday the 10th.
"""

import pytest

from cv_core.sports import NFL
from services.desks.sample_week import to_look_at

pytestmark = pytest.mark.unit

SAMPLE = to_look_at.league("nfl")
ALLEN, HENRY, LAMB, NIX, KRAFT, SEAHAWKS = 3918298, 3043078, 4241389, 4426338, 4572680, -16026


@pytest.fixture(scope="module")
def body():
    return SAMPLE.facts


def players(side):
    return {p["player_id"]: p for p in side["roster"]}


def test_the_week_is_one_lineup_day_filed_under_its_tuesday(body):
    [day] = body["week"]["days"]
    assert (day["date"], day["day_of_week"], day["day_type"]) == ("2026-11-10", "Wk 10", "today")
    assert body["week"]["sport"] == body["live"]["sport"] == body["boards"][0]["sport"] == "nfl"
    assert body["today_day"] == 0


def test_a_game_has_a_date_of_its_own_and_a_team_can_be_off(body):
    [day] = body["week"]["days"]
    mine = players(day["your_team"])
    assert (mine[HENRY]["opponent"], mine[HENRY]["game_date"], mine[HENRY]["game_time_et"]) == ("vs LAC", "2026-11-16", "20:15")
    assert not mine[NIX]["has_game"] and mine[NIX]["game_date"] is None


def test_who_has_kicked_off_is_locked_and_the_lineup_is_to_look_at(body):
    [board] = body["boards"]
    on = {p["player_id"]: p for p in board["players"]}
    assert on[ALLEN]["locked"] and on[LAMB]["locked"] and not on[HENRY]["locked"]
    assert on[KRAFT]["injured"] and not on[KRAFT]["playable"]
    assert not board["can_write"] and board["write_blocked_reason"] == "sport_not_supported"
    assert (board["first_game_date"], board["first_game_time_et"]) == ("2026-11-12", "20:15")
    seated = [p["lineup_slot_id"] for p in board["players"]]
    assert all(seated.count(int(slot)) == n for slot, n in board["slot_counts"].items())


def test_the_score_is_what_the_starters_did_by_espn_s_own_scoring(body):
    live = body["live"]
    mine = players(live["your_team"])
    # 281 passing yards, 2 touchdowns, 1 interception, 46 rushing yards and a touchdown
    assert mine[ALLEN]["live"]["live_fpts"] == 27.84
    # 3 sacks, 1 interception, 10 points and 171 yards allowed
    assert mine[SEAHAWKS]["live"]["live_fpts"] == 11.0
    assert mine[HENRY]["live"] is None
    for side in ("your_team", "opponent_team"):
        counted = sum(p["live"]["live_fpts"] for p in live[side]["roster"]
                      if p["live"] and p["lineup_slot"] not in ("BE", "IR"))
        assert live[side]["current_score"] == pytest.approx(counted)
    assert (mine[LAMB]["live"]["game_status"], mine[LAMB]["live"]["period"], mine[LAMB]["live"]["game_clock"]) == (2, 2, "1:47")


def test_every_player_is_on_a_team_of_the_league_and_has_done_only_what_it_counts():
    for p in [*SAMPLE.data["roster"], *SAMPLE.data["opponents"]]:
        assert p["team"] in NFL.pro_teams.values()
        line = p["lines"].get("0")
        assert set(line or {}) <= set(NFL.stats)
        started = any(g.game_status > 1 for g in SAMPLE.plays(p, 0))
        assert (line is not None) == (started and p["slot"] != NFL.ir_slot_id)
