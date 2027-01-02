"""
/v1/week/sample over the test app: the made-up week is the real one (tests/unit/test_sample_week.py
checks it) and the features service is stood in for. What is checked: the service is asked with the
sample's facts after what was sent, the answers are laid out as a real team's, nobody signs in, and
a send that can't be made comes back with the code a real one has.
"""

import pytest
from typestry import features

from services.numbers.multi_stream_planner import MultiStreamPlan
from services.desks.sample_week import desk as sample_desk
from tests.features_standin import no_service, serve, whole

PG, UT, BE, IR = 0, 11, 12, 13
MAXEY, HART, WHITE, KESSLER = 4431678, 4278073, 3078576, 4433136
CAMARA, THOMPSON, DANIELS = 4683749, 4683678, 4869342
MARSHALL, HUFF, LOPEZ = 4066372, 4278052, 3448

SKENES, SKUBAL, SALE, LUZARDO, WILLIAMS, WACHA = 4719507, 42409, 30948, 39667, 4345076, 32640

pytestmark = pytest.mark.api


def desk_answer(payload):
    return whole(features.DeskView, {"choices": payload["choices"], "ms": 4.0})


@pytest.fixture
def asked(monkeypatch):
    """The service, answering for the desk, its market and today's plan: what it was asked."""
    start = {"player_id": WHITE, "from_slot_id": BE, "to_slot_id": UT, "role": "start", "note": None}
    bench = {"player_id": HART, "from_slot_id": UT, "to_slot_id": BE, "role": "bench", "note": None}
    return serve(monkeypatch, {
        features.WEEK_DESK: desk_answer,
        features.WEEK_DESK_MARKET: lambda p: whole(features.PoolAnswer),
        features.DAY_PLAN: lambda p: whole(features.DayAnswer, {
            "fill": {"moves": [start, bench], "summary": "1 start, 1 bench"}, "ir": []}),
    })


def post(client, path, **body):
    return client.post(f"/v1/week/sample{path}", json=body)


def test_what_never_changes_is_one_read(client):
    data = client.get("/v1/week/sample").json()["data"]
    assert data["team_name"] == "Paint Beasts" and len(data["schedules"]) > 20
    assert [w["matchup_period"] for w in data["past_weeks"]] == [1, 2, 3] and data["breakouts"]


def test_the_desk_opens_with_nothing_asked_or_sent(client, asked):
    r = client.post("/v1/week/sample/desk")
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert (data["period"], data["protected"]) == (4, []) and data["pickups"]["pending"] == data["lanes"]["open"] == []
    [(route, sent)] = asked
    assert route is features.WEEK_DESK and sent["desk"]["sample"] is True and sent["desk"]["now"].startswith("2026-11-10T21:55")
    assert "ms" not in data["desk"]


def test_a_press_is_worked_out_after_what_was_sent(client, asked):
    r = post(client, "/desk", act={"do": "autoslot", "days": [2]}, choices={"add": {"player": DANIELS, "drop": None}},
             free_agents=[{"player_id": DANIELS, "name": "Dyson Daniels", "team": "ATL"}],
             sent=[{"do": "roster", "add": CAMARA, "drop": HART}, {"do": "protect", "player": KESSLER},
                   {"do": "pickup", "add": DANIELS, "day": 3}])
    assert r.status_code == 200, r.text
    facts = asked[-1][1]
    tonight, tomorrow = ([p["player_id"] for p in b["players"]] for b in facts["week"]["boards"][1:3])
    assert HART in tonight and CAMARA not in tonight            # tonight's games are on: it counts from tomorrow
    assert CAMARA in tomorrow and HART not in tomorrow
    assert facts["desk"]["protected"] == [KESSLER] and len(facts["desk"]["pickups"]) == 1
    assert list(facts["desk"]["schedules"]) == ["ATL"]
    data = r.json()["data"]
    assert data["protected"] == [KESSLER] and data["pickups"]["pending"][0]["add"]["name"] == "Dyson Daniels"


def test_autoslot_today_stages_the_lineup_editor_s_own_plan(client, asked):
    """Priced as the board has the players: the engine knows them at today's prices."""
    assert post(client, "/desk", act={"do": "autoslot", "days": [1, 2]}).status_code == 200
    (route, plan), (_, desk) = asked
    assert route is features.DAY_PLAN and all(p["nba_id"] is None for p in plan["players"])
    assert desk["act"]["today"] == [(WHITE, UT), (HART, BE)]


def test_a_finished_week_opens_from_its_record(client, asked):
    r = post(client, "/desk", period=2)
    assert r.status_code == 200, r.text
    assert asked[0][1]["desk"]["finished"] is True and asked[0][1]["week"]["week"]["matchup_period"] == 2
    missing = post(client, "/desk", period=9)
    assert missing.status_code == 404 and missing.json()["error_code"] == "WEEK_NOT_FOUND"


def test_the_football_sample_is_a_week_to_look_at(client, asked):
    """One lineup day for the whole week, each game on a date of its own, and no send it takes."""
    r = post(client, "/desk", sport="nfl")
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert (data["period"], data["periods"], data["today_day"]) == (10, [10], 0)
    [board] = data["boards"]
    assert (board["sport"], board["nba_date"], board["can_write"]) == ("nfl", "2026-11-10", False)
    assert board["write_blocked_reason"] == "sport_not_supported"
    [(_, sent)] = asked
    assert sent["week"]["live"]["your_team"]["team_name"] == "Fourth and Long"
    assert sent["desk"]["now"].startswith("2026-11-15T17:40") and "sample" not in sent["desk"]

    for refused in ({"sent": [{"do": "protect", "player": KESSLER}]}, {"period": 1}):
        assert post(client, "/desk", sport="nfl", **refused).status_code == 422
    assert len(asked) == 1


def test_the_baseball_sample_is_a_week_to_look_at(client, asked):
    """Two days played, today, and a board for each day from it on."""
    data = post(client, "/desk", sport="mlb").json()["data"]
    assert (data["period"], data["today_day"]) == (16, 2)
    assert [b and (b["sport"], b["nba_date"], b["can_write"]) for b in data["boards"]] == [
        None, None, *(("mlb", f"2026-07-{d}", False) for d in range(22, 27))]
    [(_, sent)] = asked
    assert [d["day_type"] for d in sent["week"]["week"]["days"]] == ["past"] * 2 + ["today"] + ["future"] * 4
    # a move can be staged with who is left, and its board is what keeps it from being sent
    assert len(sent["desk"]["history"]) == 3 and sent["desk"]["sample"] is True
    refused = post(client, "/desk", sport="mlb", period=1)
    assert refused.status_code == 422 and "the baseball sample is one week" in refused.text


def test_baseball_s_free_agents_come_with_the_days_they_play(client, asked):
    """What the model says of a real team's, whom it knows: on the market's list, and of one the desk has picked."""
    week = post(client, "/desk/market", sport="mlb").json()["data"]
    [(route, sent)] = asked
    assert route is features.WEEK_DESK_MARKET and [f["player_id"] for f in sent["pool"]] == [f["player_id"] for f in week["pool"]]
    williams = next(f for f in sent["pool"] if f["player_id"] == WILLIAMS)
    assert williams["game_days"] == [2, 3, 4, 5, 6] and [held["starts"] for [held] in williams["holds"]] == [0, 0.97, 0, 0, 0]
    assert williams["live_values"] == [0, 13.2, 0, 0, 0] and williams["valid_positions"] == ["SP", "P"]
    assert sent["desk"]["schedules"]["CLE"][0] == {"date": "2026-07-20", "home": True, "status": "final", "opponent": "MIN"}

    thursday = post(client, "/desk/market", sport="mlb", ask="day", day=3).json()["data"]["pool"]
    assert [f["player_id"] for f in thursday][:2] == [WILLIAMS, WACHA] and all(f["live_day"] for f in thursday)
    picked = {"player_id": WILLIAMS, "name": "Gavin Williams", "team": "CLE"}
    post(client, "/desk", sport="mlb", free_agents=[picked])
    assert asked[-1][1]["desk"]["free_agents"] == [williams]


def test_the_market_weighs_who_is_left_and_a_day_s_own_players(client, asked):
    week = post(client, "/desk/market", sent=[{"do": "roster", "add": CAMARA, "drop": HART}]).json()["data"]
    assert len(week["pool"]) == 23 and CAMARA not in [f["player_id"] for f in week["pool"]]
    day = post(client, "/desk/market", ask="day", day=1).json()["data"]
    assert 0 < len(day["pool"]) < 24 and all(1 in f["game_days"] and f["live_day"] for f in day["pool"])


def test_today_s_moves_offer_the_night_s_pickup(client, asked):
    actions = post(client, "/actions").json()["data"]["actions"]
    kinds = {a["kind"]: a for a in actions}
    assert kinds["add_drop"]["id"] == f"add_drop:{THOMPSON}:{KESSLER}"
    # one that is protected is never offered up
    kept = post(client, "/actions", sent=[{"do": "protect", "player": KESSLER}]).json()["data"]["actions"]
    assert all(str(KESSLER) not in a["id"] for a in kept)
    # a spot opened on IR takes him with nobody dropped
    opened = post(client, "/actions", sent=[{"do": "lineup", "day": 1, "moves": [[MAXEY, IR]]}]).json()["data"]
    (offer,) = [a["transaction"] for a in opened["actions"] if a["transaction"]]
    assert (offer["pickup"]["player_id"], offer["drop_player_id"]) == (THOMPSON, None)


def test_no_pickup_is_offered_once_the_matchup_s_adds_are_used(client, asked):
    five = [CAMARA, DANIELS, MARSHALL, HUFF, LOPEZ]
    spent = [{"do": "roster", "add": add, "drop": drop} for add, drop in zip(five, [HART, *five])]
    data = post(client, "/actions", sent=spent).json()["data"]
    assert data["adds_blocked"] == "Every add this matchup allows is used (7 of 7)"
    assert all(a["transaction"] is None for a in data["actions"])


@pytest.fixture
def planner(monkeypatch):
    """The lane planner, keeping everyone where he is."""
    seen = []

    async def keep(problem, context):
        seen.append(problem)
        ids, days = tuple(h.player_id for h in problem.holders), len(problem.rest_by_day)
        nights = tuple((10.0,) * days for _ in ids)
        return MultiStreamPlan(
            holder_ids=ids, spots=tuple((i,) * days for i in ids), stretches=tuple(() for _ in ids),
            day_values=(10.0 * len(ids),) * days, value=10.0 * days * len(ids), hold_value=10.0 * days * len(ids),
            adds=0, switches=(), optimal=True, marginals=nights, hold_values=(10.0 * days,) * len(ids))

    monkeypatch.setattr(sample_desk, "solve_lanes", keep)
    return seen


def test_a_lane_in_baseball_is_planned_in_starts(client, planner):
    plan = post(client, "/lane-plan", sport="mlb", player_id=SALE).json()["data"]
    assert (plan["holder"]["name"], plan["end_date"], plan["projection"]["adds_left"]) == ("Chris Sale", "2026-07-26", None)
    assert [d["nba_date"] for d in plan["projection"]["days"]] == [f"2026-07-{d}" for d in range(23, 27)]
    [problem] = planner
    # twelve, less the one before today, the two under way and none still to come
    assert (problem.sport, problem.starts_left) == ("mlb", 9)
    williams = next(c for c in problem.candidates if c.player_id == WILLIAMS)
    assert (williams.values, williams.starts) == ((13.2, 0, 0, 0), (0.97, 0, 0, 0))
    thursday = {p.player_id: p for p in problem.rest_by_day[0]}
    assert SALE not in thursday and LUZARDO not in thursday and thursday[SKUBAL].starts == 0.96
    assert post(client, "/lane-plan", sport="mlb", player_id=LUZARDO).json()["error_code"] == "STREAM_LANE_INVALID"
    # A football week is one lineup day, so there is nothing to stream a spot over
    assert post(client, "/lane-plan", sport="nfl", player_id=1).json()["error_code"] == "ROSTER_WRITE_BLOCKED"


def test_a_lane_is_planned_with_the_ones_running(client, planner):
    first = post(client, "/lane-plan", player_id=KESSLER)
    assert first.status_code == 200, first.text
    plan = first.json()["data"]
    assert (plan["holder"]["name"], plan["end_date"], plan["others"]) == ("Walker Kessler", "2026-11-15", [])
    second = post(client, "/lane-plan", player_id=HART, sent=[{"do": "lane", "player": KESSLER, "plan": plan}])
    assert [o["lane_id"] for o in second.json()["data"]["others"]] == [1]
    assert [h.player_id for h in planner[1].holders] == [KESSLER, HART]
    assert KESSLER not in [c.player_id for c in planner[1].candidates]


@pytest.mark.parametrize("sent,player,code", [
    ([], CAMARA, "STREAM_LANE_INVALID"), ([{"do": "protect", "player": KESSLER}], KESSLER, "STREAM_LANE_INVALID"),
    ([{"do": "lineup", "day": 1, "moves": [[MAXEY, IR]]}], MAXEY, "STREAM_LANE_INVALID")])
def test_a_spot_that_can_t_be_streamed_is_refused(client, planner, sent, player, code):
    r = post(client, "/lane-plan", player_id=player, sent=sent)
    assert r.status_code == 422 and r.json()["error_code"] == code and planner == []


@pytest.mark.parametrize("sent,status,code", [
    ({"do": "roster", "add": HART}, 422, "ROSTER_TRANSACTION_INVALID"),
    ({"do": "lineup", "day": 1, "moves": [[WHITE, IR]]}, 422, "ROSTER_MOVE_INVALID"),
    ({"do": "stop_lane", "id": 4}, 409, "STREAM_LANE_ENDED"),
    ({"do": "cancel_pickup", "id": 4}, 404, "SCHEDULED_PICKUP_NOT_FOUND")])
def test_a_send_that_can_t_be_made_is_refused_as_a_real_one(client, asked, sent, status, code):
    r = post(client, "/desk", sent=[sent])
    assert r.status_code == status and r.json()["error_code"] == code and asked == []


@pytest.mark.parametrize("body", [
    {"sent": [{"do": "teleport"}]}, {"sent": [{"do": "lineup", "day": 7, "moves": [[WHITE, BE]]}]},
    {"sent": [{"do": "pickup", "add": CAMARA, "day": 7}]}, {"sent": [{"do": "roster", "add": "x"}]}, {"read": "sometimes"},
    {"sent": [{"do": "protect", "player": KESSLER}] * 201}])
def test_an_ask_out_of_shape_is_refused(client, asked, body):
    assert post(client, "/desk", **body).status_code == 422 and asked == []


@pytest.mark.parametrize("path", ["/desk", "/desk/market"])
def test_without_the_service_the_sample_is_a_503(client, monkeypatch, path):
    no_service(monkeypatch)
    r = post(client, path)
    assert r.status_code == 503 and r.json()["error_code"] == "WEEK_UNAVAILABLE"


# ------------------------------- the terminal on the demo ------------------------------- #


@pytest.fixture
def terminal(monkeypatch):
    """The service, answering the terminal's week, macros and plans: what it was asked."""
    def plan(p):
        op = p["ask"]["op"]
        if op["kind"] == "bench" and op["p"] == WHITE:
            return whole(features.WritePlanAnswer, {"error": "Derrick White is on the bench already"})
        writes = {
            "swap": {"kind": "lineup", "day": 2, "scoring_period_id": 30, "roster_version": "v",
                     "moves": [{"player_id": MAXEY, "from_slot_id": PG, "to_slot_id": UT},
                               {"player_id": HART, "from_slot_id": UT, "to_slot_id": PG}]},
            "set": {"kind": "lineup", "day": 2, "scoring_period_id": 30, "roster_version": "v", "moves": [
                {"player_id": player, "from_slot_id": PG, "to_slot_id": slot} for player, slot in op.get("moves", [])]},
            "drop": {"kind": "transact", "add": None, "drop": op.get("p"), "scoring_period_id": 29,
                     "roster_version": "v"},
            "add": {"kind": "schedule", "add": op.get("fa"), "drop": op.get("drop"), "day": 3,
                    "scoring_period_id": 31, "start_over_idle": not op.get("bench", True)},
            "auto": {"kind": "lineups", "days": [
                {"day": day, "scoring_period_id": 28 + day, "lineup": [[MAXEY, UT], [HART, PG]],
                 "moves": [{"player_id": MAXEY, "from_slot_id": PG, "to_slot_id": UT}]} for day in (1, 2)]},
            "cancel": {"kind": "cancel", "pickup": 1},
        }
        planned = whole(features.WritePlan, {"kind": op["kind"], "team": p["ask"]["team"], "day": "Wed"})
        return whole(features.WritePlanAnswer, {"plan": planned, "write": writes[op["kind"]]})

    def week(p):
        players = [whole(features.ShellPlayer, {"name": f["name"]}) for f in p.get("pool", [])]
        return whole(features.WeekAnswer, {"terminal": {"label": p["terminal"]["team_name"], "players": players}})

    return serve(monkeypatch, {
        features.TEAM_WEEK: week,
        features.TERMINAL_MACRO: lambda p: whole(features.MacroAnswer, {"picks": [], "about": p["ask"]["name"], "ms": 1.0}),
        features.TERMINAL_PLAN: plan,
        features.DAY_PLAN: lambda p: whole(features.DayAnswer, {"fill": {"moves": [
            {"player_id": WHITE, "from_slot_id": BE, "to_slot_id": UT, "role": "start", "note": None},
            {"player_id": HART, "from_slot_id": UT, "to_slot_id": BE, "role": "bench", "note": None}],
            "summary": "1 start, 1 bench"}, "ir": []}),
    })


def test_the_terminal_reads_the_sample_week_as_a_team_s(client, terminal):
    r = post(client, "/terminal/week", tz="America/Chicago", sent=[{"do": "roster", "add": CAMARA, "drop": HART}])
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert (data["label"], data["players"]) == ("Paint Beasts", [])
    [(route, sent)] = terminal
    assert sent["terminal"] == {"team_id": 1, "team_name": "Paint Beasts", "tz": "America/Chicago"}
    tomorrow = [p["player_id"] for p in sent["facts"]["boards"][2]["players"]]
    assert route is features.TEAM_WEEK and CAMARA in tomorrow and HART not in tomorrow and "market" not in sent
    # With the market, its free agents are named too.
    r = post(client, "/terminal/week", market=True)
    assert r.json()["data"]["players"] and terminal[-1][1]["market"] is True


def test_a_macro_on_the_sample_week_names_its_free_agents_only_for_fa(client, terminal):
    r = post(client, "/terminal/macros/fa", day=2, n=5)
    assert r.status_code == 200, r.text
    assert r.json()["data"] == {"picks": [], "about": "fa"}                 # the service's timing stays behind
    [(route, sent)] = terminal
    assert route is features.TERMINAL_MACRO and sent["ask"] == {"name": "fa", "n": 5, "day": 2, "tz": None}
    assert sent["pool"] and sent["desk"]["sample"] is True
    post(client, "/terminal/macros/bench")
    assert terminal[-1][1]["pool"] == []
    assert post(client, "/terminal/macros/everyone").status_code == 422


@pytest.mark.parametrize("op,sent", [
    ({"kind": "swap", "a": MAXEY, "b": HART}, {"do": "lineup", "day": 2, "moves": [[MAXEY, UT], [HART, PG]]}),
    ({"kind": "drop", "p": HART}, {"do": "roster", "add": None, "drop": HART}),
    ({"kind": "add", "fa": CAMARA, "drop": HART}, {"do": "pickup", "add": CAMARA, "drop": HART, "day": 3,
                                                       "start_over_idle": False, "claim_on_waivers": False}),
    ({"kind": "add", "fa": CAMARA, "drop": HART, "bench": False}, {"do": "pickup", "add": CAMARA, "drop": HART, "day": 3,
                                                                   "start_over_idle": True, "claim_on_waivers": False})])
def test_a_write_on_the_sample_is_planned_with_the_send_that_makes_it(client, terminal, op, sent):
    r = post(client, "/terminal/plans", day=2, op=op, sent=[{"do": "protect", "player": KESSLER}])
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert (data["plan"]["kind"], data["plan"]["team"], data["plan"]["day"]) == (op["kind"], "Paint Beasts", "Wed")
    assert data["sent"] == sent
    [(route, asked)] = terminal
    assert route is features.TERMINAL_PLAN and asked["ask"]["day"] == 2 and asked["desk"]["protected"] == [KESSLER]
    assert bool(asked["pool"]) == (op["kind"] == "add")


def test_a_move_to_a_spot_on_the_sample_is_asked_as_that_one_move(client, terminal):
    r = post(client, "/terminal/plans", day=2, op={"kind": "move", "p": MAXEY, "slot": "UT"})
    assert r.status_code == 200, r.text
    assert terminal[0][1]["ask"]["op"] == {"kind": "set", "moves": [[MAXEY, UT]]}
    assert r.json()["data"]["sent"] == {"do": "lineup", "day": 2, "moves": [[MAXEY, UT]]}
    assert post(client, "/terminal/plans", day=2, op={"kind": "move", "p": MAXEY, "slot": "bench"}).status_code == 422


def test_the_roster_lock_on_the_sample_calls_off_what_would_drop_him(client, terminal):
    pickup = {"do": "pickup", "add": CAMARA, "drop": HART, "day": 3}
    r = post(client, "/terminal/plans", op={"kind": "protect", "p": HART}, sent=[pickup])
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["sent"] == {"do": "protect", "player": HART} and data["plan"]["add"]["who"]["name"] == "Josh Hart"
    assert data["plan"]["cancels"] == ["Thu's pickup of Toumani Camara"]
    after = [pickup, data["sent"]]
    r = post(client, "/terminal/plans", op={"kind": "protect", "p": HART}, sent=after)
    assert r.status_code == 400 and r.json()["message"] == "Josh Hart is protected already"
    r = post(client, "/terminal/plans", op={"kind": "unprotect", "p": HART}, sent=after)
    assert r.json()["data"]["sent"] == {"do": "unprotect", "player": HART} and r.json()["data"]["plan"]["cancels"] == []
    assert terminal == []


def test_a_whole_week_s_lineups_on_the_sample_start_from_the_lineup_editor_s_today(client, terminal):
    r = post(client, "/terminal/plans", op={"kind": "auto", "week": True})
    assert r.status_code == 200, r.text
    lineup = [[MAXEY, UT], [HART, PG]]
    sent = {"do": "lineups", "days": [{"day": 1, "lineup": lineup}, {"day": 2, "lineup": lineup}]}
    assert r.json()["data"]["sent"] == sent
    assert [route for route, _ in terminal] == [features.DAY_PLAN, features.TERMINAL_PLAN]
    assert terminal[-1][1]["ask"]["today"] == [(WHITE, UT), (HART, BE)]
    # Made, tomorrow has it, and a later day carries it; the second day's own is made already by then.
    r = post(client, "/terminal/week", sent=[sent])
    assert r.status_code == 200, r.text
    for day in (1, 2, 5):
        seats = {p["player_id"]: p["lineup_slot_id"] for p in terminal[-1][1]["facts"]["boards"][day]["players"]}
        assert (seats[MAXEY], seats[HART]) == (UT, PG)
    # A later day alone is worked out without today's.
    terminal.clear()
    assert post(client, "/terminal/plans", day=3, op={"kind": "auto", "week": False}).status_code == 200
    assert [route for route, _ in terminal] == [features.TERMINAL_PLAN]


def test_a_pickup_on_the_sample_is_called_off(client, terminal):
    made = {"do": "pickup", "add": CAMARA, "drop": HART, "day": 3}
    r = post(client, "/terminal/plans", op={"kind": "cancel", "pickup": 1}, sent=[made])
    assert r.status_code == 200, r.text
    assert r.json()["data"]["sent"] == {"do": "cancel_pickup", "id": 1}
    [held] = terminal[-1][1]["desk"]["pickups"]
    assert held["id"] == 1 and held["add"]["id"] == CAMARA
    assert post(client, "/terminal/week", sent=[made, r.json()["data"]["sent"]]).status_code == 200


def test_a_write_the_sample_can_t_take_is_refused_as_a_team_s(client, terminal):
    r = post(client, "/terminal/plans", op={"kind": "bench", "p": WHITE})
    assert r.status_code == 400 and r.json()["error_code"] == "TERMINAL_PLAN_REFUSED"
    assert r.json()["message"] == "Derrick White is on the bench already"


@pytest.mark.parametrize("path,body", [
    ("/terminal/week", {"tz": "Mars/Olympus"}), ("/terminal/macros/out", {"tz": "Mars/Olympus"}),
    ("/terminal/plans", {"op": {"kind": "start", "p": WHITE}, "tz": "Mars/Olympus"})])
def test_the_terminal_on_the_sample_refuses_a_zone_that_isn_t_one(client, terminal, path, body):
    r = post(client, path, **body)
    assert r.status_code == 400 and r.json()["error_code"] == "TZ_INVALID" and terminal == []


def test_a_terminal_ask_after_a_send_the_sample_can_t_take_is_refused(client, terminal):
    r = post(client, "/terminal/week", sent=[{"do": "roster", "add": HART}])
    assert r.status_code == 422 and r.json()["error_code"] == "ROSTER_TRANSACTION_INVALID" and terminal == []
