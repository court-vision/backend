"""
services/desks/sample_week/week.py: the demo's made-up week, and what each thing sent in the demo does to it.
The numbers are the sample's own (data.json): 21:55 ET on Tuesday 2026-11-10, day 1 of matchup 4.
"""

from datetime import date, datetime, timezone

import pytest

from cv_core.errors import NotFoundError
from schemas.sample_week import SampleBase
from schemas.stream_lane import LanePlayer, LaneProjection, StreamLanePlan, StreamLanePlanOther
from services.moves.lineup_editor_service import RosterMoveInvalid
from services.moves.roster_transaction_service import RosterTransactionInvalid
from services.desks.sample_week import week as sample
from services.moves.scheduled_pickup_service import ScheduledPickupDuplicate
from services.moves.stream_lane_service import StreamLaneEnded, StreamLaneExists, StreamLaneInvalid

pytestmark = pytest.mark.unit

MAXEY, GARLAND, MURPHY, HART, WHITE, KESSLER, MURRAY = 4431678, 3908809, 4397002, 4278073, 3078576, 4433136, 4594327
JALEN_WILLIAMS = 4593803                    # his game is on
CAMARA, DANIELS, LOPEZ, CARRINGTON = 4683749, 4869342, 3448, 4873138      # free agents
PG, UT, BE, IR = 0, 11, 12, 13
NOW = datetime(2026, 11, 11, 2, 55, tzinfo=timezone.utc)


def after(*sent):
    return sample.after(SampleBase(sent=list(sent)).sent)


def slots(state, day):
    return {p.player_id: p.lineup_slot_id for p in sample.board(state, day).players}


def projection(gain=0.0):
    return LaneProjection(as_of=NOW, days=[], value=gain, hold_value=0.0, gain=gain, adds=0, rehold_after=2)


def lane(player, *others):
    plan = StreamLanePlan(
        holder=LanePlayer(player_id=player, name="Holder"), start_period=24, end_period=28,
        end_date=date(2026, 11, 15), first_decision_at=NOW, projection=projection(12.5),
        others=[StreamLanePlanOther(lane_id=i, holder=LanePlayer(player_id=1, name="Other"), projection=projection(g))
                for i, g in others])
    return {"do": "lane", "player": player, "plan": plan.model_dump(mode="json")}


# ------------------------------- as it opens ------------------------------- #


def test_the_week_opens_on_tuesday_night_with_the_demo_s_score():
    body = sample.facts(after())
    assert [d["day_type"] for d in body["week"]["days"]] == ["past", "today", *["future"] * 5]
    assert body["today_day"] == 1 and body["boards"][0] is None and all(body["boards"][1:])
    live = body["live"]
    assert (live["your_team"]["team_name"], live["your_team"]["current_score"]) == ("Paint Beasts", 449.5)
    assert (live["opponent_team"]["team_name"], live["opponent_team"]["current_score"]) == ("Splash Dept.", 477.5)


def test_monday_is_as_it_was_stored():
    """Who has joined since wasn't there, who was cut since was, and the bench didn't count."""
    monday = sample.facts(after())["week"]["days"][0]["your_team"]
    names = {r["player_id"]: r for r in monday["roster"]}
    since = sample.DATA["monday"]
    assert not names.keys() & set(since["joined_since"]) and since["cut_since"]["id"] in names
    counted = [r["fpts"] for r in monday["roster"] if r["fpts"] is not None and r["lineup_slot_id"] not in (BE, IR)]
    assert monday["total_fpts"] == round(sum(counted), 1)
    assert sample.history()[1]["your_score"] == monday["total_fpts"]


def test_a_player_whose_game_has_started_is_locked_tonight_alone():
    board = {d: {p.player_id: p for p in sample.board(after(), d).players} for d in (1, 2)}
    assert board[1][JALEN_WILLIAMS].locked and not board[2][JALEN_WILLIAMS].locked
    assert not board[1][WHITE].locked and board[1][WHITE].game_time_et == "22:30"


def test_who_is_out_has_a_verdict_each_day_he_would_play_and_may_go_to_ir():
    state = after()
    on = {v["game_date"] for v in sample.facts(state)["verdicts"]}
    maxey = next(p for p in sample.DATA["roster"] if p["id"] == MAXEY)
    assert on == {d.isoformat() for i, d in enumerate(sample.DATES) if i >= 1 and sample.game_on(maxey["team"], i)}
    assert IR in next(p for p in sample.board(state, 1).players if p.player_id == MAXEY).eligible_slot_ids


# ------------------------------- the lineup ------------------------------- #


def test_a_lineup_holds_for_the_later_days_up_to_one_of_their_own():
    state = after({"do": "lineup", "day": 1, "moves": [[WHITE, PG], [MAXEY, BE]]},
                  {"do": "lineup", "day": 3, "moves": [[WHITE, BE], [MAXEY, PG]]})
    assert [slots(state, d)[WHITE] for d in (1, 2, 3, 6)] == [PG, PG, BE, BE]
    assert sample.board(state, 1).roster_version != sample.board(after(), 1).roster_version


def test_a_lineup_espn_would_refuse_is_refused():
    with pytest.raises(RosterMoveInvalid) as refused:
        after({"do": "lineup", "day": 1, "moves": [[JALEN_WILLIAMS, BE]]})
    assert [e["player_id"] for e in refused.value.data["errors"]] == [JALEN_WILLIAMS]


def test_a_day_already_played_can_t_be_set():
    with pytest.raises(RosterTransactionInvalid):
        after({"do": "lineup", "day": 0, "moves": [[WHITE, PG]]})


# ------------------------------- the roster ------------------------------- #


def test_an_add_and_drop_changes_the_roster_the_pool_and_the_adds_used():
    state = after({"do": "roster", "add": CAMARA, "drop": HART})
    assert slots(state, 2)[CAMARA] == BE and HART not in slots(state, 2) and HART not in slots(state, 6)
    assert CAMARA not in [f.player_id for f in state.free_agents()]
    used = [sample.board(s, 1).acquisitions.matchup_used for s in (after(), state)]
    assert used[1] == used[0] + 1


def test_a_move_after_tonight_s_first_tip_counts_from_tomorrow():
    before = sample.facts(after())
    # Everyone who has scored tonight dropped, one after another: his points stay on the board.
    scored = [p["id"] for p in sample.DATA["roster"] if "tonight" in p]
    sent = [{"do": "roster", "drop": pid} for pid in scored]
    state = after(*sent, {"do": "roster", "add": CAMARA})
    facts = sample.facts(state)
    assert facts["live"] == before["live"] and facts["week"]["days"][1] == before["week"]["days"][1]
    assert slots(state, 1) == slots(after(), 1) and not set(scored) & set(slots(state, 2))
    tomorrow = [r["player_id"] for r in facts["week"]["days"][2]["your_team"]["roster"]]
    assert CAMARA in tomorrow and not set(scored) & set(tomorrow)
    # He is off the team all the same: he can't be dropped twice.
    with pytest.raises(RosterTransactionInvalid):
        after(*sent, sent[0])


def test_an_open_spot_takes_an_add_with_nobody_dropped():
    for opened in ({"do": "roster", "drop": HART}, {"do": "lineup", "day": 1, "moves": [[MAXEY, IR]]}):
        assert CAMARA in slots(after(opened, {"do": "roster", "add": CAMARA}), 2)


def test_a_drop_alone_uses_no_add():
    state = after({"do": "roster", "drop": HART})
    assert sample.board(state, 1).acquisitions.matchup_used == sample.ADDS_USED


@pytest.mark.parametrize("sent,reason", [
    ({"do": "roster", "add": HART}, "add_already_on_roster"), ({"do": "roster", "add": 1}, "add_not_found"),
    ({"do": "roster", "add": CAMARA, "drop": LOPEZ}, "drop_not_on_roster"),
    ({"do": "roster", "add": CAMARA}, "roster_full"),
    ({"do": "roster", "add": CARRINGTON, "drop": HART}, "add_on_waivers"),
    ({"do": "pickup", "add": CAMARA, "day": 1}, "not_future")])
def test_a_transaction_that_can_t_be_made_says_why(sent, reason):
    with pytest.raises(RosterTransactionInvalid) as refused:
        after(sent)
    assert refused.value.data["reason"] == reason


def test_a_protected_player_is_neither_dropped_nor_scheduled_to_go():
    kept = {"do": "protect", "player": KESSLER}
    for sent in ({"do": "roster", "drop": KESSLER}, {"do": "pickup", "add": CAMARA, "drop": KESSLER, "day": 4}):
        with pytest.raises(RosterTransactionInvalid) as refused:
            after(kept, sent)
        assert refused.value.data["reason"] == "drop_protected"


def test_the_sample_night_is_eastern_standard_time():
    assert sample.NOW.utcoffset().total_seconds() == -5 * 3600


# ------------------------------- the pickups ------------------------------- #


def test_a_pickup_waits_for_its_day_and_is_known_by_its_place_in_the_list():
    state = after({"do": "roster", "drop": HART}, {"do": "pickup", "add": DANIELS, "drop": MURPHY, "day": 4},
                  {"do": "pickup", "add": CAMARA, "day": 2})
    assert [(p.id, p.add.player_id, p.scoring_period_id) for p in state.pickups] == [(3, CAMARA, 24), (2, DANIELS, 26)]
    assert state.pickups[1].drop.player_id == MURPHY and DANIELS not in slots(state, 4)
    assert state.pickups[1].not_before_at < state.pickups[1].deadline_at
    assert after({"do": "pickup", "add": CAMARA, "day": 2}, {"do": "cancel_pickup", "id": 1}).pickups == ()


def test_the_same_pickup_twice_and_a_cancel_of_none_are_refused():
    pickup = {"do": "pickup", "add": DANIELS, "day": 4}
    with pytest.raises(ScheduledPickupDuplicate):
        after(pickup, {**pickup, "day": 5})
    with pytest.raises(NotFoundError):
        after({"do": "cancel_pickup", "id": 1})


# ------------------------------- the stream lanes ------------------------------- #


def test_a_lane_starts_on_its_plan_and_the_lanes_planned_with_it_follow_theirs():
    state = after(lane(KESSLER), lane(MURRAY, (1, 7.0)))
    assert [(o.id, o.holder.player_id, o.status, o.projection.gain) for o in state.lanes] == [
        (1, KESSLER, "active", 7.0), (2, MURRAY, "active", 12.5)]


def test_a_lane_can_t_start_where_the_plan_no_longer_holds():
    with pytest.raises(StreamLaneExists):
        after(lane(KESSLER), lane(KESSLER))
    for first in ({"do": "protect", "player": KESSLER}, {"do": "roster", "drop": KESSLER},
                  {"do": "pickup", "add": CAMARA, "drop": KESSLER, "day": 4}):
        with pytest.raises(StreamLaneInvalid):
            after(first, lane(KESSLER))


def test_a_lane_pauses_resumes_and_stops():
    [paused] = after(lane(KESSLER), {"do": "update_lane", "id": 1, "status": "paused", "notify": "desk"}).lanes
    assert (paused.status, paused.next_decision_at, paused.notify) == ("paused", None, "desk")
    back = after(lane(KESSLER), {"do": "update_lane", "id": 1, "status": "paused"},
                 {"do": "update_lane", "id": 1, "status": "active"})
    assert back.lanes[0].next_decision_at == sample.window_for(2).not_before_at
    stopped = after(lane(KESSLER), {"do": "stop_lane", "id": 1})
    assert stopped.lanes == () and (stopped.ended[0].status, stopped.ended[0].reason) == ("ended", "stopped")
    with pytest.raises(StreamLaneEnded):
        after(lane(KESSLER), {"do": "stop_lane", "id": 1}, {"do": "update_lane", "id": 1, "status": "paused"})


def test_protecting_a_player_ends_what_would_drop_him():
    sent = [lane(KESSLER), {"do": "pickup", "add": DANIELS, "drop": KESSLER, "day": 4},
            {"do": "pickup", "add": CAMARA, "drop": HART, "day": 4}, {"do": "protect", "player": KESSLER}]
    state = after(*sent)
    assert state.protected == {KESSLER} and [p.add.player_id for p in state.pickups] == [CAMARA]
    assert [(o.id, o.reason) for o in state.ended] == [(1, "stopped_for_protected")]
    assert after(*sent, {"do": "unprotect", "player": KESSLER}).protected == frozenset()


# ------------------------------- the finished weeks, and what never changes ------------------------------- #


def test_a_finished_week_s_days_add_up_to_its_final():
    for spec in sample.DATA["past_weeks"]:
        week = sample.finished(spec["matchup_period"])
        for side in ("your", "opponent"):
            total = sum(d[f"{side}_team"]["total_fpts"] for d in week["days"])
            assert week["final"][f"{side}_score"] == pytest.approx(total)
    assert sample.finished(9) is None


def test_the_schedules_name_each_team_s_games():
    schedules = sample.about().schedules
    games = {g.date.isoformat() if hasattr(g.date, "isoformat") else g.date: g for g in schedules["BOS"]}
    tonight = games["2026-11-10"]
    assert (tonight.opponent, tonight.home, tonight.status) == ("LAL", False, "scheduled")
    assert next(g for g in schedules["HOU"] if str(g.date) == "2026-11-10").status == "in_progress"


def test_the_free_agents_are_priced_on_the_nights_they_play():
    for f in sample.free_agents():
        assert len(f.live_values) == len(f.game_days) == f.games_remaining
        assert all(sample.game_on(f.team, d) for d in f.game_days)
