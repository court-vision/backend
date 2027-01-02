"""
POST /v1/internal/terminal/{id}/plans, .../plans/{plan_id}/send and DELETE .../plans/{plan_id} over
the test app: the week read and the desk's facts are stood in for (tests/unit/test_week_desk.py
checks them), and so are the features service and the three write paths a send goes through. What
is checked: the shell's op reaches the service as it reads it, the plan comes back named and kept,
a send plans again and makes the fresh write only when it is still the one planned, and every way
it isn't made is `ok` false with the sentence the shell prints.
"""

from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from typestry import features

from cv_core.errors import AppError, ServiceUnavailableError
from schemas.common import ApiStatus
from schemas.lineup_editor import LineupPlayer, DaySent
from schemas.scheduled_pickup import ScheduledPickup
from services.moves import lineup_editor_service
from services.desks import week_desk as svc
from services.moves.lineup_editor_service import LineupEditorService, RosterMoveInvalid, RosterStale
from services.moves.roster_transaction_service import RosterTransactionInvalid, RosterTransactionService
from services.moves.scheduled_pickup_service import ScheduledPickupService
from tests.features_standin import serve, whole

BODY = {"week": {"matchup_period": 10, "days": [{"day_index": 0, "date": "2026-12-22", "day_type": "today"}]},
        "live": None, "matchup": None, "boards": [None], "today_day": 0, "verdicts": []}
TEAM_NAME = "James's Finest Team"
POOL = [{"player_id": 4432, "name": "New Guy", "team": "SAS"}]
DAYS = ["Tue 12/22", "Wed 12/23", "Thu 12/24"]


@pytest.fixture(autouse=True)
def no_plans():
    svc.clear_plans()
    yield
    svc.clear_plans()


@pytest.fixture
def owned(monkeypatch):
    """The caller owns whichever team the path names; `.user_id` is who the caller is."""
    from api import deps
    from services.accounts import user_sync_service
    me = SimpleNamespace(user_id=42)

    def user(clerk_id, email):
        u = MagicMock()
        u.user_id = me.user_id
        return u

    monkeypatch.setattr(user_sync_service.UserSyncService, "get_or_create_user", staticmethod(user))
    monkeypatch.setattr(deps, "ensure_team_owned",
                        lambda team_id, user_id: SimpleNamespace(team_id=team_id, user_id_id=user_id))
    return me


@pytest.fixture
def week(monkeypatch):
    """The week as kept; `.reads` is how much of it each ask read again (and `.strict` whether a
    lineup that can't be read again may stand on the one held), `.pools` how often the market's free
    agents were read. Set `.none` for a team with no matchup now, `.unread` for a lineup ESPN
    can't give again, `.search_fails` for a market search that fails."""
    seen = SimpleNamespace(reads=[], strict=[], pools=0, none=False, unread=False, search_fails=None)

    async def read(team, how, *, strict=False):
        seen.reads.append(how)
        seen.strict.append(strict)
        if seen.unread and strict:
            raise svc.team_week.LineupUnread()
        if seen.none:
            return svc.NoWeek(ApiStatus.SUCCESS, "No current matchup found")
        return svc.Week(body=BODY, read_at=1, history=[], boards_id="b1")

    async def facts(team, week, ask, pool=()):
        return {"pool_teams": sorted({r["team"] for r in pool})}

    async def pool(team, day):
        seen.pools += 1
        if seen.search_fails is not None:
            raise seen.search_fails
        return {"id": "p1", "rows": POOL}

    async def league_info(team):
        return SimpleNamespace(team_name=TEAM_NAME, provider="espn")

    monkeypatch.setattr(svc, "_week", read)
    monkeypatch.setattr(svc, "_facts", facts)
    monkeypatch.setattr(svc, "_pool", pool)
    monkeypatch.setattr(svc, "load_owned_league_info", league_info)
    return seen


class Planner:
    """`POST /v1/terminal/plan`, by hand: a swap, start or bench is a lineup write on the ask's day
    (today when none) moving its players to `.to_slot`; an add is a pickup scheduled for its day
    from `.later` on, made now otherwise; a drop is made now. Every read is a new roster version, as
    ESPN's would be after any change. `.error` answers that instead."""

    def __init__(self):
        self.to_slot = 12
        self.later = 1
        self.error = None
        self.reads = 0

    def __call__(self, payload):
        self.reads += 1
        if self.error is not None:
            return {"error": self.error, "ms": 0.2}
        ask, version = payload["ask"], f"v{self.reads}"
        op, day = ask["op"], ask["day"] if ask["day"] is not None else 0
        plan = {"id": 0, "team": ask["team"], "day": None, "moves": [], "carries": None, "add": None, "games": None,
                "lands": None, "drop": None, "timing": None, "leaves": None, "scheduled": False, "gain": 1.5,
                "addsLeft": None, "choice": False, "over": None, "benched": False, "claim": None}
        if op["kind"] in ("swap", "start", "bench", "set"):
            players = ([op["a"], op["b"]] if op["kind"] == "swap" else [m[0] for m in op["moves"]] if op["kind"] == "set"
                       else [op["p"]])
            slots = [m[1] for m in op["moves"]] if op["kind"] == "set" else [self.to_slot] * len(players)
            moves = [{"player_id": p, "from_slot_id": 0, "to_slot_id": to} for p, to in zip(players, slots)]
            plan.update(kind="lineup", day=DAYS[day], moves=[
                whole(features.WritePlanMove, {"who": {"espnId": p}}) for p in players])
            write = {"kind": "lineup", "day": day, "scoring_period_id": 60 + day, "roster_version": version,
                     "moves": moves}
        elif op["kind"] == "add" and day >= self.later:
            plan.update(kind="add", day=DAYS[day], scheduled=True)
            write = {"kind": "schedule", "add": op["fa"], "drop": op["drop"], "day": day, "scoring_period_id": 60 + day,
                     "start_over_idle": not op["bench"], "claim_on_waivers": op.get("claim") is True}
        elif op["kind"] == "add":
            plan.update(kind="add")
            write = {"kind": "transact", "add": op["fa"], "drop": op["drop"], "scoring_period_id": 60,
                     "roster_version": version}
        else:
            plan.update(kind="drop")
            write = {"kind": "transact", "add": None, "drop": op["p"], "scoring_period_id": 60,
                     "roster_version": version}
        return {"plan": plan, "write": write, "ms": 0.4}


@pytest.fixture
def planner(monkeypatch):
    planner = Planner()
    planner.asked = serve(monkeypatch, {features.TERMINAL_PLAN: planner})
    return planner


@pytest.fixture
def writes(monkeypatch):
    """The three write paths a send makes its write through. `.made` is what each was asked;
    `.fails` an error the next one raises, `.answers` a failure it answers instead; `.verified`
    whether ESPN's read after it shows it."""
    seen = SimpleNamespace(made=[], fails=None, answers=None, verified=True, ir_counts_from=None)

    def made(kind, req):
        seen.made.append((kind, req.model_dump(exclude_none=True)))
        if seen.fails is not None:
            raise seen.fails
        if seen.answers is not None:
            return SimpleNamespace(status=seen.answers[0], message=seen.answers[1], data=None)
        return SimpleNamespace(status=ApiStatus.SUCCESS, message="sent",
                               data=SimpleNamespace(verified=seen.verified, ir_counts_from=seen.ir_counts_from))

    async def lineup(team, league_info, req, **kw):
        return made("lineup", req)

    async def transact(team, league_info, req, **kw):
        return made("transact", req)

    async def schedule(team, league_info, req, **kw):
        return made("schedule", req)

    monkeypatch.setattr(LineupEditorService, "apply_manual", staticmethod(lineup))
    monkeypatch.setattr(RosterTransactionService, "apply", staticmethod(transact))
    monkeypatch.setattr(ScheduledPickupService, "schedule", staticmethod(schedule))
    return seen


def plan(client, op, day=None, tz=None, team=7):
    r = client.post(f"/v1/internal/terminal/{team}/plans", json={"op": op, "day": day, "tz": tz})
    assert r.status_code == 200, r.text
    return r.json()["data"]["plan"]


def send(client, plan_id, team=7):
    return client.post(f"/v1/internal/terminal/{team}/plans/{plan_id}/send")


def sent(client, plan_id, team=7):
    r = send(client, plan_id, team)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert isinstance(data["ms"], int) and data["ms"] >= 0
    return data["ok"], data["message"]


def gone(r):
    assert r.status_code == 404, r.text
    assert r.json()["error_code"] == "TERMINAL_PLAN_GONE"
    assert r.json()["message"] == "that plan is gone: run the command again"


SWAP = {"kind": "swap", "a": 5104157, "b": 4066261}


# ---- planning ----


@pytest.mark.api
def test_a_plan_comes_back_named_and_is_kept_for_its_send(authed_client, owned, week, planner, writes):
    p = plan(authed_client, SWAP, day=1, tz="America/Chicago")
    assert isinstance(p["id"], int) and 0 < p["id"] < 2 ** 53
    assert p["kind"] == "lineup" and p["day"] == "Wed 12/23" and p["team"] == TEAM_NAME
    route, asked = planner.asked[0]
    assert route is features.TERMINAL_PLAN and asked["week"] == BODY and asked["pool"] == []
    assert asked["ask"] == {"team": TEAM_NAME, "day": 1, "tz": "America/Chicago", "op": SWAP}
    assert week.reads == ["lineup"] and week.strict == [True] and week.pools == 0 and writes.made == []
    assert sent(authed_client, p["id"])[0] is True


@pytest.mark.api
def test_a_lineup_that_can_t_be_read_again_is_never_planned_on_from_the_one_held(authed_client, owned, week, planner):
    week.unread = True
    r = authed_client.post("/v1/internal/terminal/7/plans", json={"op": SWAP})
    assert r.status_code == 400 and r.json()["error_code"] == "TERMINAL_PLAN_REFUSED"
    assert r.json()["message"] == svc.LINEUP_UNREAD and planner.asked == []


@pytest.mark.api
def test_a_send_whose_lineup_can_t_be_read_again_makes_nothing(authed_client, owned, week, planner, writes):
    p = plan(authed_client, SWAP)
    week.unread = True
    assert sent(authed_client, p["id"]) == (False, svc.LINEUP_UNREAD)
    assert writes.made == [] and len(planner.asked) == 1


@pytest.mark.api
def test_an_add_on_a_bye_has_no_plan_even_when_the_search_fails(authed_client, owned, week, planner):
    week.none, week.search_fails = True, ServiceUnavailableError("STREAMERS_UNAVAILABLE", "no search")
    r = authed_client.post("/v1/internal/terminal/7/plans", json={"op": {"kind": "add", "fa": 4432}})
    assert r.status_code == 200 and r.json()["data"] is None and planner.asked == []


@pytest.mark.api
def test_an_add_whose_search_fails_is_the_search_s_error(authed_client, owned, week, planner):
    week.search_fails = ServiceUnavailableError("STREAMERS_UNAVAILABLE", "The free agents can't be read just now.")
    r = authed_client.post("/v1/internal/terminal/7/plans", json={"op": {"kind": "add", "fa": 4432}})
    assert r.status_code == 503 and planner.asked == []


@pytest.mark.api
def test_an_add_is_planned_with_the_market_s_free_agents(authed_client, owned, week, planner, writes):
    plan(authed_client, {"kind": "add", "fa": 4432, "drop": None})
    asked = planner.asked[0][1]
    assert asked["pool"] == POOL and asked["desk"] == {"pool_teams": ["SAS"]}
    # A `cv` too old to show who sits for a scheduled pickup says nothing of it: he joins the bench
    assert asked["ask"]["op"] == {"kind": "add", "fa": 4432, "drop": None, "bench": True, "claim": None}
    assert week.pools == 1


@pytest.mark.api
def test_a_write_the_week_can_t_take_is_refused_with_the_service_s_sentence(authed_client, owned, week, planner):
    planner.error = "Victor Wembanyama is locked: his game has started"
    r = authed_client.post("/v1/internal/terminal/7/plans", json={"op": {"kind": "bench", "p": 5104157}})
    assert r.status_code == 400
    assert r.json()["error_code"] == "TERMINAL_PLAN_REFUSED"
    assert r.json()["message"] == "Victor Wembanyama is locked: his game has started"


@pytest.mark.api
def test_a_team_with_no_matchup_now_has_no_plan(authed_client, owned, week, planner):
    week.none = True
    r = authed_client.post("/v1/internal/terminal/7/plans", json={"op": SWAP})
    assert r.status_code == 200 and r.json()["data"] is None
    assert r.json()["message"] == "No current matchup found" and planner.asked == []


@pytest.mark.api
@pytest.mark.parametrize("answer", [{"ms": 0.4}, {"write": {"kind": "transact", "add": None, "drop": 5104157,
                                                            "scoring_period_id": 60, "roster_version": "v1"}, "ms": 0.4}])
def test_an_answer_with_neither_a_plan_nor_an_error_is_a_503(authed_client, owned, week, monkeypatch, answer):
    serve(monkeypatch, {features.TERMINAL_PLAN: answer})
    r = authed_client.post("/v1/internal/terminal/7/plans", json={"op": SWAP, "day": None, "tz": None})
    assert r.status_code == 503 and r.json()["error_code"] == "WEEK_UNAVAILABLE"


@pytest.mark.api
def test_a_day_the_week_doesn_t_have_is_the_caller_s_400(authed_client, owned, week, monkeypatch):
    def refuse(payload):
        request = httpx.Request("POST", "http://features.test:8080/v1/terminal/plan")
        response = httpx.Response(422, json={"code": "WEEK_BAD_ASK", "error": "the week has no day 6"}, request=request)
        raise httpx.HTTPStatusError("422", request=request, response=response)

    serve(monkeypatch, {features.TERMINAL_PLAN: refuse})
    r = authed_client.post("/v1/internal/terminal/7/plans", json={"op": SWAP, "day": 6})
    assert r.status_code == 400 and r.json()["error_code"] == "WEEK_BAD_ASK"


@pytest.mark.api
@pytest.mark.parametrize("body", [
    {}, {"op": {"kind": "teleport", "p": 1}}, {"op": {"kind": "swap", "a": 1}}, {"op": {"kind": "start"}},
    {"op": {"kind": "add", "drop": 3}}, {"op": {"kind": "drop", "p": 0}}, {"op": SWAP, "day": 14},
    {"op": SWAP, "day": -1}, {"op": SWAP, "tz": "x" * 65}, {"op": SWAP, "tz": "Mars/Olympus"}])
def test_an_ask_out_of_shape_is_refused_before_anything_is_read(authed_client, owned, week, planner, body):
    r = authed_client.post("/v1/internal/terminal/7/plans", json=body)
    assert r.status_code in (400, 422), r.text
    assert week.reads == [] and planner.asked == []


# ---- sending ----


@pytest.mark.api
def test_a_send_plans_again_and_makes_the_fresh_write(authed_client, owned, week, planner, writes):
    p = plan(authed_client, SWAP, day=1, tz="America/Chicago")
    assert sent(authed_client, p["id"]) == (True, "ESPN has it")
    # planned again with the same ask, and the write made is the fresh read's (roster version v2)
    assert [a[1]["ask"] for a in planner.asked] == [planner.asked[0][1]["ask"]] * 2
    assert writes.made == [("lineup", {
        "moves": [{"player_id": 5104157, "from_slot_id": 0, "to_slot_id": 12},
                  {"player_id": 4066261, "from_slot_id": 0, "to_slot_id": 12}],
        "expected_scoring_period_id": 61, "roster_version": "v2"})]
    assert week.reads == ["lineup", "lineup"]
    gone(send(authed_client, p["id"]))                          # a send uses its plan up


@pytest.mark.api
def test_a_move_to_ir_in_the_evening_says_from_when_it_counts(authed_client, owned, week, planner, writes):
    writes.ir_counts_from = "2026-12-24"
    p = plan(authed_client, SWAP)
    assert sent(authed_client, p["id"]) == (True, "ESPN has it, and the move to or from IR counts from Thu Dec 24")


@pytest.mark.api
def test_a_write_espn_hasn_t_shown_yet_is_sent_and_says_so(authed_client, owned, week, planner, writes):
    writes.verified = False
    p = plan(authed_client, {"kind": "start", "p": 5104157})
    assert sent(authed_client, p["id"]) == (True, "sent; ESPN hasn't shown it yet, it is read again")


@pytest.mark.api
def test_an_add_made_now_is_a_roster_transaction(authed_client, owned, week, planner, writes):
    p = plan(authed_client, {"kind": "add", "fa": 4432, "drop": 4066261})
    assert sent(authed_client, p["id"]) == (True, "ESPN made it")
    assert writes.made == [("transact", {"add_player_id": 4432, "drop_player_id": 4066261,
                                         "expected_scoring_period_id": 60, "roster_version": "v2"})]
    assert week.pools == 2                                      # the market read with each plan


@pytest.mark.api
def test_a_drop_is_a_roster_transaction(authed_client, owned, week, planner, writes):
    writes.verified = False
    p = plan(authed_client, {"kind": "drop", "p": 4066261})
    assert sent(authed_client, p["id"]) == (True, "sent; ESPN hasn't shown it yet, it is read again")
    assert writes.made == [("transact", {"drop_player_id": 4066261, "expected_scoring_period_id": 60,
                                         "roster_version": "v2"})]
    assert week.pools == 0


@pytest.mark.api
@pytest.mark.parametrize("bench", [False, True])
def test_an_add_on_a_later_day_is_a_scheduled_pickup(authed_client, owned, week, planner, writes, bench):
    p = plan(authed_client, {"kind": "add", "fa": 4432, "drop": None, "bench": bench}, day=2)
    assert sent(authed_client, p["id"]) == (
        True, "queued: it tries before Thu 12/24's games, and the Week desk's pickups list shows how it goes")
    assert writes.made == [("schedule", {"add_player_id": 4432, "scoring_period_id": 62, "start_over_idle": not bench,
                                         "claim_on_waivers": False})]


@pytest.mark.api
@pytest.mark.parametrize("claim", [None, False, True])
def test_a_pickup_claims_him_off_waivers_only_when_the_terminal_asked(authed_client, owned, week, planner, writes, claim):
    op = {"kind": "add", "fa": 4432, "drop": None, **({} if claim is None else {"claim": claim})}
    p = plan(authed_client, op, day=2)
    # Left out by a `cv` too old to ask, which the service then isn't told of as a no
    assert planner.asked[0][1]["ask"]["op"]["claim"] is claim
    when = "his claim goes in before ESPN runs them early Thu 12/24" if claim else "it tries before Thu 12/24's games"
    assert sent(authed_client, p["id"]) == (True, f"queued: {when}, and the Week desk's pickups list shows how it goes")
    [(_, req)] = writes.made
    assert req["claim_on_waivers"] is (claim is True)


@pytest.mark.api
@pytest.mark.asyncio
async def test_the_desk_says_for_a_chip_who_sits_for_a_scheduled_pickup(week, planner):
    """`propose_move`'s question (`services/dime/proposals.py`): the date's own day of this week, or nothing."""
    team, tuesday = SimpleNamespace(team_id=7, user_id=42), date(2026, 12, 22)
    planner.later = 0
    planned = await svc.pickup_plan(team, 4432, 4066261, tuesday, bench=True)
    assert planned["scheduled"] is True and planned["choice"] is False
    [(_, asked)] = planner.asked
    assert (asked["ask"]["day"], asked["ask"]["op"]) == (
        0, {"kind": "add", "fa": 4432, "drop": 4066261, "bench": True})
    assert asked["pool"] == POOL
    assert await svc.pickup_plan(team, 4432, None, date(2026, 12, 30)) is None
    planner.error = "no free agent 4432 in the market"
    assert await svc.pickup_plan(team, 4432, None, tuesday) is None


@pytest.mark.api
def test_a_lineup_that_moved_since_the_plan_sends_nothing(authed_client, owned, week, planner, writes):
    p = plan(authed_client, SWAP, day=1)
    planner.to_slot = 11
    assert sent(authed_client, p["id"]) == (False, "Wed 12/23's lineup changed since this plan: nothing sent, "
                                                   "run it again")
    assert writes.made == []
    gone(send(authed_client, p["id"]))


@pytest.mark.api
def test_a_roster_that_moved_since_the_plan_sends_nothing(authed_client, owned, week, planner, writes):
    p = plan(authed_client, {"kind": "add", "fa": 4432, "drop": None}, day=1)
    planner.later = 2                                           # day 1 is today now: the add would be made now
    assert sent(authed_client, p["id"]) == (False, "your roster changed since this plan: nothing sent, run it again")
    assert writes.made == []


@pytest.mark.api
def test_a_plan_the_fresh_week_refuses_is_not_made(authed_client, owned, week, planner, writes):
    p = plan(authed_client, {"kind": "bench", "p": 5104157})
    planner.error = "Victor Wembanyama is locked: his game has started"
    assert sent(authed_client, p["id"]) == (False, "Victor Wembanyama is locked: his game has started")
    assert writes.made == []
    gone(send(authed_client, p["id"]))


@pytest.mark.api
def test_a_week_that_can_t_be_planned_again_sends_nothing(authed_client, owned, week, planner, writes, monkeypatch):
    p = plan(authed_client, SWAP)
    from tests.features_standin import no_service
    no_service(monkeypatch)
    ok, message = sent(authed_client, p["id"])
    assert ok is False and message.startswith("The week couldn't be worked out just now")
    assert writes.made == []


@pytest.mark.api
@pytest.mark.parametrize("op,error,message", [
    (SWAP, RosterStale(data={"lineup": {}}), "your lineup changed on ESPN since: run it again"),
    ({"kind": "drop", "p": 4066261}, RosterStale(data={"lineup": {}}), "your roster changed on ESPN since: run it again"),
    (SWAP, RosterMoveInvalid(data={"errors": [{"player_id": 5104157, "code": "not_eligible",
                                               "message": "Victor Wembanyama can't play PG"}]}),
     "Victor Wembanyama can't play PG"),
    (SWAP, RosterMoveInvalid(), "Those moves are not allowed"),
    ({"kind": "add", "fa": 4432, "drop": None},
     RosterTransactionInvalid(message="New Guy is on waivers until Thu", data={"reason": "add_on_waivers"}),
     "New Guy is on waivers until Thu"),
    ({"kind": "drop", "p": 4066261}, ServiceUnavailableError("ROSTER_WRITE_UNAVAILABLE", "ESPN writes are down"),
     "ESPN writes are down"),
])
def test_a_refused_write_is_not_made_with_the_sentence(authed_client, owned, week, planner, writes, op, error, message):
    p = plan(authed_client, op)
    writes.fails = error
    assert sent(authed_client, p["id"]) == (False, message)
    assert len(writes.made) == 1
    gone(send(authed_client, p["id"]))                          # it reached the write path: used up


@pytest.mark.api
@pytest.mark.parametrize("op,day", [(SWAP, None), ({"kind": "drop", "p": 4066261}, None),
                                    ({"kind": "add", "fa": 4432, "drop": None}, 2)])
def test_a_write_path_that_answers_a_failure_is_taken_at_its_word(authed_client, owned, week, planner, writes,
                                                                  op, day):
    p = plan(authed_client, op, day=day)
    writes.answers = (ApiStatus.CONFLICT, "ESPN said no")
    assert sent(authed_client, p["id"]) == (False, "ESPN said no")


@pytest.mark.api
def test_an_unknown_plan_is_gone(authed_client, owned, week, planner, writes):
    gone(send(authed_client, 12345))
    assert planner.asked == [] and writes.made == []


@pytest.mark.api
def test_another_user_s_plan_is_gone(authed_client, owned, week, planner, writes):
    p = plan(authed_client, SWAP)
    owned.user_id = 43
    gone(send(authed_client, p["id"]))
    owned.user_id = 42                                          # still the planner's to send
    assert sent(authed_client, p["id"]) == (True, "ESPN has it")


@pytest.mark.api
def test_a_plan_for_another_team_is_gone(authed_client, owned, week, planner, writes):
    p = plan(authed_client, SWAP, team=7)
    gone(send(authed_client, p["id"], team=8))
    assert writes.made == []


@pytest.mark.api
@pytest.mark.parametrize("plan_id", [0, -1, 2 ** 53])
def test_a_plan_id_out_of_range_is_refused(authed_client, owned, week, planner, plan_id):
    assert send(authed_client, plan_id).status_code == 422


# ---- forgetting ----


@pytest.mark.api
def test_a_plan_let_go_of_can_t_be_sent(authed_client, owned, week, planner, writes):
    p = plan(authed_client, SWAP)
    assert authed_client.delete(f"/v1/internal/terminal/7/plans/{p['id']}").status_code == 200
    gone(send(authed_client, p["id"]))
    assert authed_client.delete(f"/v1/internal/terminal/7/plans/{p['id']}").status_code == 200
    assert writes.made == []


@pytest.mark.api
def test_another_user_can_t_let_go_of_a_plan(authed_client, owned, week, planner, writes):
    p = plan(authed_client, SWAP)
    owned.user_id = 43
    assert authed_client.delete(f"/v1/internal/terminal/7/plans/{p['id']}").status_code == 200
    owned.user_id = 42
    assert sent(authed_client, p["id"]) == (True, "ESPN has it")


# ---- kept in Redis ----


@pytest.mark.api
def test_a_plan_is_kept_in_redis_for_fifteen_minutes(authed_client, owned, week, planner, writes, shared_redis):
    p = plan(authed_client, SWAP)
    key = next(k for k in shared_redis.values if k.endswith(f":kept:terminal_plan:7:{p['id']}"))
    assert shared_redis.expires[key] == pytest.approx(15 * 60)
    assert svc._own_plans == {}
    shared_redis.now = 15 * 60
    gone(send(authed_client, p["id"]))


@pytest.mark.api
def test_a_plan_kept_in_redis_is_sent_once(authed_client, owned, week, planner, writes, shared_redis):
    p = plan(authed_client, SWAP)
    assert sent(authed_client, p["id"]) == (True, "ESPN has it")
    assert not any(":terminal_plan:" in k for k in shared_redis.values)
    gone(send(authed_client, p["id"]))
    assert len(writes.made) == 1


@pytest.mark.api
def test_a_redis_that_can_t_keep_a_plan_is_a_503_and_one_that_can_t_read_it_sends_nothing(
        authed_client, owned, week, planner, writes, shared_redis):
    shared_redis.fail = True
    r = authed_client.post("/v1/internal/terminal/7/plans", json={"op": SWAP})
    assert r.status_code == 503 and r.json()["error_code"] == "TERMINAL_PLAN_UNAVAILABLE"
    from core import shared_state
    shared_state.use_client_for_tests(shared_redis)            # the breaker closed again
    shared_redis.fail = False
    p = plan(authed_client, SWAP)
    shared_redis.fail = True
    shared_state.use_client_for_tests(shared_redis)
    assert sent(authed_client, p["id"]) == (False, "the kept plan couldn't be reached just now: nothing sent, "
                                                   "run it again")
    assert writes.made == []
    assert authed_client.delete(f"/v1/internal/terminal/7/plans/{p['id']}").status_code == 200


# ---- into a named spot ----

@pytest.mark.api
@pytest.mark.parametrize("slot, slot_id", [("G", 5), ("UT", 11), ("BE", 12)])
def test_a_move_to_a_spot_is_that_one_move_planned_and_sent(authed_client, owned, week, planner, writes, slot, slot_id):
    p = plan(authed_client, {"kind": "move", "p": 5104157, "slot": slot}, day=0)
    ask = planner.asked[0][1]["ask"]
    assert ask["op"] == {"kind": "set", "moves": [[5104157, slot_id]]} and ask["day"] == 0
    assert sent(authed_client, p["id"]) == (True, svc.SEEN_LINEUP)
    [(kind, req)] = writes.made
    assert kind == "lineup" and [(m["player_id"], m["to_slot_id"]) for m in req["moves"]] == [(5104157, slot_id)]


# ---- the roster lock ----

@pytest.fixture
def lock(monkeypatch):
    """The team's roster lock: `.roster` who ESPN has on the team now, `.held` who is protected, `.cancels` what protecting would call off, `.set` what was sent."""
    seen = SimpleNamespace(held={}, cancels=[], set=[], roster={5104157: "Victor Wembanyama"})

    def listed():
        return SimpleNamespace(message="", data=SimpleNamespace(players=[
            SimpleNamespace(espn_id=p, nba_player_id=None, name=name, team="SAS") for p, name in seen.held.items()]))

    async def list_for_team(team):
        return listed()

    async def would_cancel(team_id, player_id, name):
        return list(seen.cancels)

    async def protect(team, league_info, player_id):
        seen.set.append(("protect", player_id))
        return SimpleNamespace(message="Protected Victor Wembanyama")

    async def unprotect(team, player_id):
        seen.set.append(("unprotect", player_id))
        return SimpleNamespace(message="Victor Wembanyama is no longer protected")

    async def on_roster(team, league_info, player_id):
        if player_id not in seen.roster:
            raise AppError(svc.roster_protection.NOT_ON_ROSTER, "That player is not on your roster", status_code=422)
        return LineupPlayer(player_id=player_id, nba_player_id=1641705, name=seen.roster[player_id], team="SAS",
                            lineup_slot_id=11, lineup_slot="UT", eligible_slot_ids=[11, 12],
                            eligible_slots=["UT", "BE"])

    monkeypatch.setattr(svc.roster_protection, "would_cancel", would_cancel)
    for name, fn in (("list_for_team", list_for_team), ("on_roster", on_roster), ("protect", protect), ("unprotect", unprotect)):
        monkeypatch.setattr(svc.RosterProtectionService, name, staticmethod(fn))
    return seen


@pytest.mark.api
def test_protecting_a_player_is_planned_with_what_it_calls_off_and_made_on_the_send(authed_client, owned, week, planner,
                                                                                    writes, lock):
    lock.cancels = ["Thu's pickup of Coby White"]
    op = {"kind": "protect", "p": 5104157}
    p = plan(authed_client, op)
    assert (p["kind"], p["team"], p["cancels"]) == ("protect", TEAM_NAME, ["Thu's pickup of Coby White"])
    assert p["add"]["who"]["espnId"] == 5104157 and p["add"]["who"]["name"] == "Victor Wembanyama"
    assert sent(authed_client, p["id"]) == (True, "Protected Victor Wembanyama")
    assert lock.set == [("protect", 5104157)]
    gone(send(authed_client, p["id"]))
    # ESPN and the engine have no part in it.
    assert writes.made == [] and planner.asked == []
    # What it would call off has changed since: nothing is done.
    p = plan(authed_client, op)
    lock.cancels = []
    ok, why = sent(authed_client, p["id"])
    assert not ok and "changed since this plan" in why and len(lock.set) == 1


@pytest.mark.api
def test_the_lock_is_lifted_and_says_when_there_is_nothing_to_do(authed_client, owned, week, planner, lock):
    def refused(op):
        r = authed_client.post("/v1/internal/terminal/7/plans", json={"op": op})
        assert r.status_code == 400 and r.json()["error_code"] == "TERMINAL_PLAN_REFUSED"
        return r.json()["message"]
    assert refused({"kind": "unprotect", "p": 5104157}) == "Victor Wembanyama isn't protected"
    # Whoever ESPN has on the team now can be protected: the week kept for the desk names neither player.
    assert refused({"kind": "protect", "p": 1}) == "he isn't on your roster"
    lock.roster[1] = "Coby White"
    assert plan(authed_client, {"kind": "protect", "p": 1})["add"]["who"]["name"] == "Coby White"
    lock.held = {5104157: "Victor Wembanyama"}
    assert refused({"kind": "protect", "p": 5104157}) == "Victor Wembanyama is protected already"
    p = plan(authed_client, {"kind": "unprotect", "p": 5104157})
    assert sent(authed_client, p["id"]) == (True, "Victor Wembanyama is no longer protected")
    assert lock.set == [("unprotect", 5104157)]


# ---- ir, auto and cancel ----

AUTO = {"kind": "auto", "week": False}
AUTO_WEEK = {"kind": "auto", "week": True}


def bench_move(player):
    return {"player_id": player, "from_slot_id": 0, "to_slot_id": 12}


@pytest.fixture
def auto(monkeypatch, planner):
    """The service's plan for `ir`, `auto` and `cancel`, and what each write path beside the pinned one
    is asked: `.lineups` the whole lineups sent, `.cancelled` the pickups called off. `.days` is the
    days the week's plan writes, `.fill` today's fill (or the error it fails with), `.refuse` a
    day's error by its ESPN number, `.has_it` the ones ESPN had already, `.claims` the move a pickup's
    waiver claim was, by the pickup."""
    seen = SimpleNamespace(days=[0, 1, 2], lineups=[], cancelled=[], fills=0, fill=[(5104157, 11)], refuse={},
                           has_it=set(), version="v1", claims={})
    other = planner.__call__

    def answer(payload):
        ask = payload["ask"]
        op, day = ask["op"], ask["day"] if ask["day"] is not None else 0

        def planned(kind, write, **shown):
            plan = whole(features.WritePlan, {"team": ask["team"], "kind": kind, "gain": 1.5, **shown})
            return {"plan": plan, "write": write, "ms": 0.1}
        if op["kind"] == "cancel":
            return planned("cancel", dict(op), day=DAYS[2])
        if op["kind"] == "ir" or op["kind"] == "auto" and not op["week"]:
            write = {"kind": "lineup", "day": day, "scoring_period_id": 60 + day, "roster_version": "v2",
                     "moves": [bench_move(op.get("p", 5104157))]}
            return planned("lineup", write, day=DAYS[day])
        if op["kind"] == "auto":
            days = [{"day": d, "scoring_period_id": 60 + d, "lineup": [[4066261, 0], [5104157, 12]],
                     "moves": [bench_move(5104157)]} for d in seen.days]
            return planned("lineup", {"kind": "lineups", "days": days},
                           days=[{"day": DAYS[d], "moves": [{}]} for d in seen.days])
        return other(payload)

    planner.asked = serve(monkeypatch, {features.TERMINAL_PLAN: answer})

    async def plan_today(team, league_info, *, league_now=None):
        seen.fills += 1
        if isinstance(seen.fill, Exception):
            raise seen.fill
        moves = [SimpleNamespace(player_id=p, to_slot_id=slot) for p, slot in seen.fill]
        return SimpleNamespace(message="planned", data=SimpleNamespace(moves=moves, roster_version=seen.version))

    async def send_day(team, league_info, adapter, ask, as_shown, on_or_off_ir):
        period = ask.scoring_period_id
        if period in seen.refuse:
            raise seen.refuse[period]
        seen.lineups.append((period, {s.player_id: s.to_slot_id for s in ask.slots}))
        return DaySent(scoring_period_id=period, outcome="had_it" if period in seen.has_it else "sent",
                          verified=period not in seen.has_it | seen.unseen)

    async def cancel(team, pickup_id):
        if pickup_id in seen.refuse:
            raise seen.refuse[pickup_id]
        seen.cancelled.append((team.team_id, pickup_id))
        return SimpleNamespace(status=ApiStatus.SUCCESS, message="cancelled", data=ScheduledPickup(
            id=pickup_id, team_id=team.team_id, scoring_period_id=62, nba_date="2026-12-24", status="cancelled",
            add={"player_id": 4432, "name": "Toumani Camara"}, not_before_at="2026-12-24T00:00:00Z",
            created_at="2026-12-22T17:00:00Z", claim_on_waivers=True, audit_id=seen.claims.get(pickup_id)))

    seen.unseen = set()
    monkeypatch.setattr(LineupEditorService, "plan_today", staticmethod(plan_today))
    monkeypatch.setattr(LineupEditorService, "_send_day", staticmethod(send_day))
    monkeypatch.setattr(lineup_editor_service, "_writes_lineups", lambda league_info: None)
    monkeypatch.setattr(ScheduledPickupService, "cancel", staticmethod(cancel))
    monkeypatch.setitem(BODY, "boards", [{"roster_version": "v1"}])
    return seen


@pytest.mark.api
def test_ir_is_a_lineup_write(authed_client, owned, week, auto, writes):
    p = plan(authed_client, {"kind": "ir", "p": 4066261})
    assert sent(authed_client, p["id"]) == (True, "ESPN has it")
    assert writes.made == [("lineup", {"moves": [bench_move(4066261)], "expected_scoring_period_id": 60,
                                       "roster_version": "v2"})]
    assert auto.fills == 0


@pytest.mark.api
@pytest.mark.parametrize("op,day,filled", [(AUTO, None, True), (AUTO, 0, True), (AUTO, 1, False),
                                           (AUTO_WEEK, 1, True)])
def test_auto_takes_todays_fill_from_the_lineup_editor(authed_client, owned, week, planner, auto, op, day, filled):
    plan(authed_client, op, day=day)
    assert auto.fills == int(filled)
    assert planner.asked[0][1]["ask"].get("today") == ([(5104157, 11)] if filled else None)


@pytest.mark.api
def test_auto_without_todays_fill_says_why(authed_client, owned, week, planner, auto):
    auto.fill = ServiceUnavailableError("ESPN_DOWN", "ESPN isn't answering")
    r = authed_client.post("/v1/internal/terminal/7/plans", json={"op": AUTO})
    assert (r.status_code, r.json()["message"]) == (400, "ESPN isn't answering")
    assert planner.asked == []


@pytest.mark.api
def test_a_week_of_lineups_is_sent_a_day_at_a_time(authed_client, owned, week, auto, writes):
    auto.has_it = {61}
    p = plan(authed_client, AUTO_WEEK)
    assert [d["day"] for d in p["days"]] == DAYS
    assert sent(authed_client, p["id"]) == (True, "ESPN has them")
    assert auto.lineups == [(60 + d, {4066261: 0, 5104157: 12}) for d in range(3)]
    assert writes.made == []


@pytest.mark.api
def test_a_week_of_lineups_stops_at_the_first_that_is_not_made(authed_client, owned, week, auto):
    auto.refuse = {61: RosterStale()}
    p = plan(authed_client, AUTO_WEEK)
    assert sent(authed_client, p["id"]) == (
        False, "Wed 12/23: your lineup changed on ESPN since: run it again (Tue 12/22 went through)")
    assert [period for period, _ in auto.lineups] == [60]
    auto.refuse = {60: RosterMoveInvalid()}
    p = plan(authed_client, AUTO_WEEK)
    assert sent(authed_client, p["id"]) == (False, "Tue 12/22: Those moves are not allowed")


@pytest.mark.api
def test_a_day_espn_hasn_t_shown_yet_is_named(authed_client, owned, week, auto):
    auto.unseen = {62}
    p = plan(authed_client, AUTO_WEEK)
    assert sent(authed_client, p["id"]) == (True, "Thu 12/24: sent; ESPN hasn't shown it yet, it is read again")


@pytest.mark.api
def test_a_week_that_plans_other_days_now_sends_nothing(authed_client, owned, week, auto):
    p = plan(authed_client, AUTO_WEEK)
    auto.days = [1, 2]
    assert sent(authed_client, p["id"]) == (
        False, "the week's lineups changed since this plan: nothing sent, run it again")
    assert auto.lineups == []


@pytest.mark.api
def test_a_pickup_is_called_off(authed_client, owned, week, auto):
    p = plan(authed_client, {"kind": "cancel", "pickup": 31})
    assert auto.cancelled == []
    assert sent(authed_client, p["id"]) == (True, "called off: nothing goes to ESPN")
    assert auto.cancelled == [(7, 31)]
    auto.claims = {33: 900}
    p = plan(authed_client, {"kind": "cancel", "pickup": 33})
    assert sent(authed_client, p["id"]) == (True, "called off, and his waiver claim on ESPN with it")
    auto.refuse = {32: ServiceUnavailableError("PICKUP_BUSY", "it is being made right now")}
    p = plan(authed_client, {"kind": "cancel", "pickup": 32})
    assert sent(authed_client, p["id"]) == (False, "it is being made right now")


# ---- Dime's moves (chips), sent from the terminal ----

WEMBY, MAXEY, NEW_GUY = 5104157, 4066261, 4432


@pytest.fixture
def chips(monkeypatch):
    """The AI desk's chips, by id: each a stored proposal of the caller's on team 7, proposed and
    good for an hour unless the test says otherwise. `.read` is which were read."""
    from datetime import date, datetime, timedelta, timezone

    from cv_core.errors import NotFoundError
    from services.dime import proposals

    soon = datetime.now(timezone.utc) + timedelta(hours=1)

    def row(id, kind, **kw):
        fields = dict(id=id, kind=kind, team_id=7, user_id=42, state="proposed", expires_at=soon,
                      nba_date=date(2026, 12, 22), add_player_id=None, drop_player_id=None, moves=None, action=None)
        return SimpleNamespace(**{**fields, **kw})

    seen = SimpleNamespace(read=[], rows={
        1: row(1, "lineup", moves=[{"espn_id": WEMBY, "from_slot_id": 12, "to_slot_id": 4},
                                   {"espn_id": MAXEY, "from_slot_id": 4, "to_slot_id": 12}]),
        2: row(2, "transaction", add_player_id=NEW_GUY, drop_player_id=MAXEY),
        3: row(3, "transaction", drop_player_id=MAXEY),
        4: row(4, "scheduled", add_player_id=NEW_GUY, drop_player_id=MAXEY,
               action={"start_over_idle": True, "over": None}),
        10: row(10, "scheduled", add_player_id=NEW_GUY, drop_player_id=MAXEY),
        5: row(5, "scheduled", add_player_id=NEW_GUY, nba_date=date(2026, 12, 30)),
        6: row(6, "lineup", state="dismissed", moves=[]),
        7: row(7, "lineup", expires_at=soon - timedelta(hours=2), moves=[]),
        8: row(8, "steer"),
        9: row(9, "transaction", team_id=8, add_player_id=NEW_GUY),
    })

    async def get(proposal_id, user_id):
        seen.read.append(proposal_id)
        found = seen.rows.get(proposal_id)
        if found is None or found.user_id != user_id:
            raise NotFoundError("AI_PROPOSAL_NOT_FOUND", "Proposal not found")
        return found

    monkeypatch.setattr(proposals, "get", get)
    return seen


@pytest.mark.api
def test_a_lineup_chip_is_planned_as_its_moves_on_its_day_and_sent_as_the_chip(authed_client, owned, week, planner,
                                                                               writes, chips):
    p = plan(authed_client, {"kind": "chip", "proposal": 1}, day=2)
    assert p["kind"] == "lineup" and p["day"] == "Tue 12/22"
    asked = planner.asked[0][1]["ask"]
    # The chip's own date's day of the week, whatever day the prompt was in.
    assert asked["day"] == 0 and asked["op"] == {"kind": "set", "moves": [[WEMBY, 4], [MAXEY, 12]]}
    assert sent(authed_client, p["id"]) == (True, svc.SEEN_LINEUP)
    [(kind, req)] = writes.made
    assert kind == "lineup" and req["proposal_id"] == 1
    assert [(m["player_id"], m["to_slot_id"]) for m in req["moves"]] == [(WEMBY, 4), (MAXEY, 12)]
    assert chips.read == [1, 1], "the send reads the chip again"


@pytest.mark.api
@pytest.mark.parametrize("chip,op,day,write", [
    (2, {"kind": "add", "fa": NEW_GUY, "drop": MAXEY, "bench": True}, None, "transact"),
    (3, {"kind": "drop", "p": MAXEY}, None, "transact"),
    (4, {"kind": "add", "fa": NEW_GUY, "drop": MAXEY, "bench": False}, 0, "schedule"),
    (10, {"kind": "add", "fa": NEW_GUY, "drop": MAXEY, "bench": True}, 0, "schedule")])
def test_an_add_or_drop_chip_is_the_terminal_s_own_add_or_drop(authed_client, owned, week, planner, writes, chips,
                                                              chip, op, day, write):
    planner.later = 0 if write == "schedule" else 1
    p = plan(authed_client, {"kind": "chip", "proposal": chip, "bench": False})
    asked = planner.asked[0][1]["ask"]
    assert (asked["op"], asked["day"]) == (op, day)
    assert sent(authed_client, p["id"])[0] is True
    [(kind, req)] = writes.made
    assert kind == write and req["proposal_id"] == chip
    assert write != "schedule" or req["start_over_idle"] is not op["bench"]


@pytest.mark.api
def test_a_cv_too_old_to_show_who_sits_never_sits_him_for_dimes_chip(authed_client, owned, week, planner, writes, chips):
    planner.later = 0
    p = plan(authed_client, {"kind": "chip", "proposal": 4})
    assert planner.asked[0][1]["ask"]["op"]["bench"] is True
    assert sent(authed_client, p["id"])[0] is True and writes.made[0][1]["start_over_idle"] is False


@pytest.mark.api
@pytest.mark.parametrize("chip,why", [
    (6, "This chip was dismissed."),
    (7, "This chip expired: the day it was for has started."),
    (8, svc.CHIP_ELSEWHERE),
    (9, svc.CHIP_GONE),
    (99, svc.CHIP_GONE),
    (5, "that move is for Wed 12/30, a day this week doesn't have")])
def test_a_chip_that_can_t_be_sent_from_here_is_refused_with_why(authed_client, owned, week, planner, chips, chip, why):
    r = authed_client.post("/v1/internal/terminal/7/plans", json={"op": {"kind": "chip", "proposal": chip}})
    assert r.status_code == 400 and r.json()["error_code"] == "TERMINAL_PLAN_REFUSED"
    assert r.json()["message"] == why and planner.asked == []


@pytest.mark.api
def test_a_pickup_chip_whose_day_has_come_is_refused_not_made_now(authed_client, owned, week, planner, writes, chips):
    planner.later = 1                               # the chip's day is today: an add on it is made now
    r = authed_client.post("/v1/internal/terminal/7/plans", json={"op": {"kind": "chip", "proposal": 4}})
    assert r.status_code == 400 and r.json()["message"] == svc.CHIP_CHANGED and writes.made == []


@pytest.mark.api
def test_a_chip_dismissed_while_its_question_waited_is_never_sent(authed_client, owned, week, planner, writes, chips):
    p = plan(authed_client, {"kind": "chip", "proposal": 2})
    chips.rows[2].state = "dismissed"
    assert sent(authed_client, p["id"]) == (False, "This chip was dismissed.")
    assert writes.made == []


@pytest.mark.api
def test_the_sample_takes_no_chips(client):
    r = client.post("/v1/week/sample/terminal/plans", json={"op": {"kind": "chip", "proposal": 1}})
    assert r.status_code == 422
