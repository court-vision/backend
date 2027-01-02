"""
services/desks/sample_week/to_look_at.py, baseball's: a made-up week as the facts a real team's is read into.
17:20 ET on Wednesday 2026-07-22, a day on which PIT and NYY play twice, and BAL and BOS.
"""

import pytest

from cv_core.sports import MLB
from services.desks.sample_week import to_look_at

pytestmark = pytest.mark.unit

RICE, SOTO, OHTANI, SKENES, SKUBAL, CHAPMAN, HARPER, LUZARDO = (
    5016968, 36969, 39832, 4719507, 42409, 30442, 30951, 39667)
SAMPLE = to_look_at.league("mlb")


@pytest.fixture(scope="module")
def body():
    return SAMPLE.facts


def players(side):
    return {p["player_id"]: p for p in side["roster"]}


def test_a_week_of_days_with_two_played(body):
    days = body["week"]["days"]
    assert [(d["date"], d["day_of_week"]) for d in days][::3] == [
        ("2026-07-20", "Mon"), ("2026-07-23", "Thu"), ("2026-07-26", "Sun")]
    assert body["today_day"] == 2 and [b is None for b in body["boards"]] == [True, True] + [False] * 5
    scores = [(d["your_team"]["total_fpts"], d["opponent_team"]["total_fpts"]) for d in days[:2]]
    assert [(h.get("your_score"), h.get("opponent_score")) for h in SAMPLE.history()] == [
        (0, 0), scores[0], (scores[0][0] + scores[1][0], scores[0][1] + scores[1][1])]


def test_a_day_with_two_games_is_on_between_them(body):
    mine = players(body["live"]["your_team"])
    assert (mine[RICE]["opponent"], mine[RICE]["game_time_et"]) == ("vs PIT x2", "13:05")
    assert mine[RICE]["live"]["game_status"] == mine[SKENES]["live"]["game_status"] == 2
    assert mine[CHAPMAN]["live"]["live_fpts"] == 0 and mine[CHAPMAN]["live"]["stats"] == {}
    assert mine[SOTO]["live"]["game_status"] == 3
    assert mine[OHTANI]["live"] is None


def test_a_pitcher_is_worth_something_on_the_days_he_starts(body):
    on = [next(p for p in b["players"] if p["player_id"] == SKUBAL) for b in body["boards"][2:]]
    assert [p["starts"] for p in on] == [False, True, False, False, False]
    # the 18.1 a start of his is worth, and the small chance that he is put off
    assert [p["live_night"] for p in on] == [0, 17.4, 0, 0, 0] and all(p["has_game_today"] for p in on)
    twice = next(p for p in body["boards"][2]["players"] if p["player_id"] == RICE)
    assert twice["live_night"] == 2 * twice["avg_points"]


def test_each_day_to_come_says_what_it_holds_for_him(body):
    """What the model says of a real team's players, whom it knows."""
    of = lambda player, day: players(body["week"]["days"][day]["your_team"])[player]["holds"]
    assert of(SKUBAL, 3) == [{"kind": 1, "value": 18.1, "chance": 0.96, "starts": 0.96}]
    assert of(SKUBAL, 4) == [{"kind": 1, "value": 18.1, "chance": 0.0, "starts": 0.0}]
    assert of(RICE, 2) == [{"kind": 0, "value": 2.8, "chance": 2, "starts": 0.0}]
    assert of(CHAPMAN, 2)[0]["kind"] == 1 and "holds" not in players(body["week"]["days"][1]["your_team"])[RICE]


def test_the_league_counts_so_many_starts(body):
    """One before today, two under way; Sale's on Tuesday was made on the bench."""
    assert body["live"]["limit"] == {"stat": "gs", "label": "GS", "most": 12, "you": {"before": 1, "today": 2},
                                     "opponent": {"before": 1, "today": 2}}
    assert body["boards"][2]["limit"] == {"stat": "gs", "label": "GS", "most": 12, "before": 1, "today": 2,
                                          "last_day": "2026-07-26"}


def test_what_counts_goes_by_the_slot(body):
    """Ohtani pitched on Tuesday too, from a hitter's slot."""
    tuesday = players(body["week"]["days"][1]["your_team"])[OHTANI]
    assert {"outs", "k", "er"} <= set(SAMPLE.data["roster"][8]["lines"]["1"])
    assert tuesday["stats"] == {"g": 1, "pa": 4, "ab": 3, "bb": 1}
    assert tuesday["fpts"] == 1  # the walk


def test_the_score_is_what_the_lineup_did_by_espn_s_own_scoring(body):
    for side in ("your_team", "opponent_team"):
        today = sum(p["live"]["live_fpts"] for p in body["live"][side]["roster"]
                    if p["live"] and p["lineup_slot"] not in ("BE", "IR"))
        before = sum(d[side]["total_fpts"] for d in body["week"]["days"][:2])
        assert body["live"][side]["current_score"] == pytest.approx(before + today)
    # 5 innings, 10 strikeouts, 5 hits, a walk and 2 earned runs
    assert players(body["live"]["your_team"])[SKENES]["live"]["live_fpts"] == 15 + 10 - 5 - 1 - 2 * 2


def test_a_lineup_as_espn_sets_a_new_league_up(body):
    for board in body["boards"][2:]:
        seated = [p["lineup_slot_id"] for p in board["players"]]
        assert all(seated.count(int(slot)) == n for slot, n in board["slot_counts"].items() if int(slot) != MLB.ir_slot_id)
        assert all(p["lineup_slot_id"] in p["eligible_slot_ids"] for p in board["players"])
        assert next(p for p in board["players"] if p["player_id"] == LUZARDO)["injured"]
        assert not board["can_write"] and board["write_blocked_reason"] == "sport_not_supported"


def test_every_player_has_done_only_what_his_team_had_a_game_for():
    for p in [*SAMPLE.data["roster"], *SAMPLE.data["opponents"]]:
        assert p["team"] in MLB.pro_teams.values() and p["slot"] in SAMPLE._eligible(p)
        for day, line in p["lines"].items():
            assert set(line) <= set(MLB.stats) and any(g.game_status > 1 for g in SAMPLE.plays(p, int(day)))
