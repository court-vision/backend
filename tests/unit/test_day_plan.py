"""
services.day_plan: the day's lineup (the fill, IR's moves, the late-scratch reaction) planned by the
features service on the engine's prices for the day (Rust plan step 4a; its Python planner deleted at
step 7c).

The board goes as the service takes it: every player with his ESPN status and the board's value, our
verdict only where it changes his status, Dime's holds as the two lists the fill reads (`pinned`,
`sitting`) and cv-core's vocabulary. The answer comes back in the planner's own types; one that
doesn't read back, a refused board or no service at all is an error (503, PRICING_UNAVAILABLE). A category
board sends no weights, so its players keep their category values.
"""

import asyncio
from collections import deque
from dataclasses import replace
from datetime import date
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr
from structlog.testing import capture_logs

from core.errors import BadRequestError, ServiceUnavailableError
from core.settings import settings
from schemas.lineup_editor import LineupPlayer, LineupState
from services import day_plan
from services import fantasy_client as fc
from services import optimizer_client as oc
from services import optimizer_shadows, steering
from services.lineup_planner import BENCH_SLOT_ID, IR_SLOT_ID, IrAction, Move, Plan

pytestmark = pytest.mark.unit

DAY = date(2026, 12, 14)
C, UT = 4, 11
ENGINE = {"version": 1765267200000, "as_of": "2026-12-14", "built_at": "2026-12-14T08:00:20", "stored_run": "abc"}


def run(coro):
    return asyncio.run(coro)


def player(espn, nba, slot, value, *, status=None, game=True, injured=False, kind="fpts", name=None):
    return LineupPlayer(player_id=espn, nba_player_id=nba, name=name or f"Player {espn}", team="SAS",
                        lineup_slot_id=slot, lineup_slot=str(slot), eligible_slot_ids=[C, UT, BENCH_SLOT_ID, IR_SLOT_ID],
                        eligible_slots=[], injured=injured, injury_status=status, has_game_today=game,
                        opponent="vs LAL" if game else None, game_time_et="19:30" if game else None,
                        avg_points=value, value_kind=kind)


def board(*players, ir=1):
    return LineupState(provider="espn", team_name="Test", nba_date=DAY.isoformat(),
                       slot_counts={str(C): 1, str(UT): 1, str(BENCH_SLOT_ID): 3, str(IR_SLOT_ID): ir},
                       players=list(players), roster_version="v1", fetched_at="2026-12-14T12:00:00")


def wemby_board():
    """Wemby (ESPN 1, NBA 1641705) on the bench with a game; a starter without one in UT."""
    return board(
        player(1, 1641705, BENCH_SLOT_ID, 30.0, name="Victor Wembanyama"),
        player(2, 202, C, 25.0),
        player(3, 203, UT, 40.0, game=False),
        player(4, 204, BENCH_SLOT_ID, 20.0, status="OUT", injured=True),
    )


@pytest.fixture
def service(monkeypatch):
    """The service set up, an empty dashboard queue, and the board's scoring read without a database."""
    monkeypatch.setattr(settings, "features_token", SecretStr("t0ken"))
    monkeypatch.setattr(oc, "FEATURES_SERVER_ENDPOINT", "http://features.test:8080")
    monkeypatch.setattr(optimizer_shadows, "_rows", deque())
    monkeypatch.setattr(fc, "board_scoring", lambda info: {"weights": {"pts": 1.0, "reb": 1.2}})

    async def run_db(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(day_plan, "run_db", run_db)
    monkeypatch.setattr(day_plan, "_paused_until", 0.0)
    return monkeypatch


def unavailable():
    return pytest.raises(ServiceUnavailableError, match="pricing engine couldn't answer")


# ---- no service: an error ----------------------------------------------------------------------


def test_without_the_service_the_day_is_an_error(service):
    service.setattr(settings, "features_token", None)
    service.setattr(oc, "post", lambda *a, **k: pytest.fail("asked"))
    with unavailable():
        run(day_plan.plan(wemby_board(), None, fill="espn", ir="espn"))
    assert [(r["endpoint"], r["outcome"]) for r in optimizer_shadows._take(10)] == [("day_plan", "failed")]


def test_a_board_without_a_day_is_refused(service):
    service.setattr(oc, "post", lambda *a, **k: pytest.fail("asked"))
    with pytest.raises(BadRequestError):
        run(day_plan.plan(wemby_board().model_copy(update={"nba_date": None}), None, fill="espn"))


def test_asks_that_can_t_be_planned_are_refused():
    with pytest.raises(ValueError):
        run(day_plan.plan(wemby_board(), None, fill="ours"))
    with pytest.raises(ValueError):
        run(day_plan.plan(wemby_board(), None, fill="espn", ir_first_=True))


# ---- the request -------------------------------------------------------------------------------


def test_the_board_goes_as_the_service_takes_it():
    state = wemby_board()
    espn = day_plan.planner_players(state)
    verdicts = {202: ("out", "available"), 203: ("available", None), 999: ("out", None)}
    ours = day_plan.planner_players(state, verdicts)
    body = day_plan.request(state, espn, ours, day=DAY, weights={"pts": 1.0}, pinned=[2], sitting=[], fill="verdicts",
                            ir_first_=True, ir="verdicts", reaction=None, reaction_on="verdicts")
    assert body["day"] == "2026-12-14" and body["weights"] == {"pts": 1.0}
    assert body["slot_counts"] == {"4": 1, "11": 1, "12": 3, "13": 1}
    assert body["rules"]["bench"] == BENCH_SLOT_ID and body["rules"]["ir"] == IR_SLOT_ID
    assert "SUSPENSION" in body["rules"]["out"] and "SUSPENSION" not in body["rules"]["ir_statuses"]
    wemby, starter, idle, hurt = body["players"]
    assert wemby == {"player_id": 1, "nba_id": 1641705, "name": "Victor Wembanyama", "slot_id": BENCH_SLOT_ID,
                     "eligible_slot_ids": [C, UT, BENCH_SLOT_ID, IR_SLOT_ID], "has_game": True, "locked": False,
                     "injured": False, "game_note": "vs LAL · 7:30 PM", "status": None, "value": 30.0}
    assert starter["verdict"] == {"status": "OUT", "previous": "ACTIVE"}
    assert idle["verdict"] == {"status": "ACTIVE", "previous": None}   # ours names him, ESPN doesn't
    assert "verdict" not in hurt
    assert (body["pinned"], body["sitting"]) == ([2], [])
    assert body["fill"] == {"statuses": "verdicts", "ir_first": True} and body["ir"] == {"playing": "verdicts"}
    assert "reaction" not in body


def test_dime_s_holds_are_the_fill_s_two_lists():
    espn = day_plan.planner_players(wemby_board())
    hold = steering.Hold
    holds = [hold(1, steering.PIN, 1, DAY, DAY), hold(2, steering.OVERRIDE, 2, DAY, DAY, share=0.0),
             hold(3, steering.OVERRIDE, 3, DAY, DAY, share=0.0), hold(4, steering.OVERRIDE, 3, DAY, DAY, share=0.5),
             hold(5, steering.PIN, 4, date(2026, 12, 15), date(2026, 12, 15))]
    # the override set last stands (3 counts at half), a pin on another day is no pin today
    assert day_plan.held(holds, espn, DAY) == ([1], [2])
    assert day_plan.held(holds, espn, None) == ([], [])
    assert day_plan.held([], espn, DAY) == ([], [])
    # A pin binds only a player who plays that day: the starter with no game (3) and the OUT
    # bench player (4) are left to the fill, so a pinned starter's spot can still be filled
    pins = [hold(6, steering.PIN, 3, DAY, DAY), hold(7, steering.PIN, 4, DAY, DAY), hold(8, steering.PIN, 2, DAY, DAY)]
    assert day_plan.held(pins, espn, DAY) == ([2], [])


# ---- the service's answer ---------------------------------------------------------------------


def rust_answer(**parts):
    base = {"values": [{"player_id": 1, "day": 51.3, "ahead": 49.0, "projected": True}], "fill": None, "ir": None,
            "reaction": None, "engine": ENGINE, "ms": 0.2}
    return {**base, **parts}


BENCH_THE_STARTER = {"moves": [{"player_id": 1, "from_slot_id": BENCH_SLOT_ID, "to_slot_id": C, "role": "start",
                                "note": "vs LAL · 7:30 PM"},
                               {"player_id": 2, "from_slot_id": C, "to_slot_id": BENCH_SLOT_ID, "role": "bench",
                                "note": None}],
                     "unfilled": [], "summary": "1 start, 1 bench"}


def test_the_service_s_plan_is_the_plan(service):
    sent = {}

    def answer(kind, body, context, check=None, on_failure=None):
        sent.update(kind=kind, body=body, context=context)
        found = rust_answer(fill=BENCH_THE_STARTER, ir=[{"kind": "ir_in", "player_id": 4, "move": {
            "player_id": 4, "from_slot_id": BENCH_SLOT_ID, "to_slot_id": IR_SLOT_ID, "role": "shift", "note": "OUT"},
            "blocked_reason": None}])
        check(found)
        return found

    service.setattr(fc, "answer", answer)
    with capture_logs() as logs:
        planned = run(day_plan.plan(wemby_board(), SimpleNamespace(), fill="espn", ir="espn",
                                    context={"team_id": 23, "caller": "test"}))
    assert sent["kind"] == "day_plan" and sent["body"]["weights"] == {"pts": 1.0, "reb": 1.2}
    assert sent["context"] == {"players": 4, "team_id": 23, "caller": "test"}
    assert planned.engine_as_of == "2026-12-14"
    assert planned.fill == Plan(moves=(Move(1, BENCH_SLOT_ID, C, role="start", note="vs LAL · 7:30 PM"),
                                       Move(2, C, BENCH_SLOT_ID, role="bench")),
                                unfilled=(), summary="1 start, 1 bench")
    assert planned.ir == (IrAction("ir_in", 4, Move(4, BENCH_SLOT_ID, IR_SLOT_ID, role="shift", note="OUT")),)
    assert not [e for e in logs if e["event"] == "optimizer_answer_failed"]


SET = {"moves": [], "unfilled": [], "summary": "Lineup is set"}


def answered(sent):
    """A stand-in for `fantasy_client.answer` that keeps the request and answers a set lineup."""
    def answer(kind, body, context, check=None, on_failure=None):
        sent.update(body=body)
        return rust_answer(fill=SET)
    return answer


NINE = [{"key": "pts", "higher_is_better": True, "numerator": None, "denominator": None},
        {"key": "fg_pct", "higher_is_better": True, "numerator": "fgm", "denominator": "fga"}]


def test_a_pin_binds_by_the_statuses_the_fill_plans_with(service):
    """A starter ESPN still lists active but our verdict rules out is free to be replaced when the
    fill plans on verdicts; on ESPN's statuses he stays pinned."""
    pin = [steering.Hold(1, steering.PIN, 2, DAY, DAY)]
    ruled_out = {202: ("out", None)}
    sent = {}
    service.setattr(fc, "answer", answered(sent))
    run(day_plan.plan(wemby_board(), None, day=DAY, holds=pin, verdicts=ruled_out, fill="verdicts"))
    assert sent["body"]["pinned"] == []
    run(day_plan.plan(wemby_board(), None, day=DAY, holds=pin, verdicts=ruled_out, fill="espn"))
    assert sent["body"]["pinned"] == [2]


def test_a_category_board_sends_its_categories(service):
    service.setattr(fc, "board_scoring", lambda info: {"weights": {}, "categories": NINE})
    state = board(player(1, 1641705, BENCH_SLOT_ID, 1.4, kind="cat_value"), player(2, 202, C, 0.3, kind="cat_value"))
    assert day_plan._scoring(None, state) == {"weights": {}, "categories": NINE}
    sent = {}
    service.setattr(fc, "answer", answered(sent))
    run(day_plan.plan(state, None, fill="espn"))
    assert sent["body"]["weights"] == {} and sent["body"]["categories"] == NINE


def test_a_board_off_its_league_s_scoring_keeps_its_values(service):
    """Category values under a points scoring (or points under categories) are on no scale the
    service can price beside: the players keep their values, and nothing is sent to price them."""
    state = board(player(1, 1641705, BENCH_SLOT_ID, 1.4, kind="cat_value"), player(2, 202, C, 0.3, kind="cat_value"))
    assert day_plan._scoring(None, state) == {"weights": None}
    service.setattr(fc, "board_scoring", lambda info: {"weights": {}, "categories": NINE})
    assert day_plan._scoring(None, wemby_board()) == {"weights": None}
    sent = {}
    service.setattr(fc, "answer", answered(sent))
    run(day_plan.plan(wemby_board(), None, fill="espn"))
    assert sent["body"]["weights"] is None and "categories" not in sent["body"]


def test_board_scoring_follows_the_board_s_scoring(monkeypatch):
    from services.player_value_service import PlayerValueService

    points = SimpleNamespace(is_categories=False, points=SimpleNamespace(
        weights={"pts": 1.0, "blk": 0.5, "tov": -1.0, "reb": 0, "oreb": 0.5}, uses_game_only_stats=False))
    monkeypatch.setattr(PlayerValueService, "scoring_for", staticmethod(lambda info, team_id=None: points))
    assert fc.board_scoring(None) == {"weights": {"pts": 1.0, "blk": 0.5, "tov": -1.0}}
    # a double-double bonus: the service prices the line's chance of one
    bonus = SimpleNamespace(is_categories=False, points=SimpleNamespace(weights={"pts": 1.0, "dd": 5.0, "td": 10.0},
                                                                        uses_game_only_stats=True))
    monkeypatch.setattr(PlayerValueService, "scoring_for", staticmethod(lambda info, team_id=None: bonus))
    assert fc.board_scoring(None) == {"weights": {"pts": 1.0, "dd": 5.0, "td": 10.0}}


def _status(code):
    request = httpx.Request("POST", "http://features.test:8080/v1/day/plan")
    return httpx.HTTPStatusError(str(code), request=request,
                                 response=httpx.Response(code, json={"error": "no", "code": "DAY_BAD_REQUEST"},
                                                         request=request))


@pytest.mark.parametrize("failure", [
    _status(400),                                                         # a board the service refuses
    httpx.ConnectError("refused"),
    rust_answer(),                                                        # no fill though one was asked
    rust_answer(fill={**BENCH_THE_STARTER, "moves": [{**BENCH_THE_STARTER["moves"][0], "player_id": 77}]}),
    rust_answer(fill={**BENCH_THE_STARTER, "moves": [{**BENCH_THE_STARTER["moves"][0], "role": "drop"}]}),
    rust_answer(fill={**BENCH_THE_STARTER, "summary": None}),
    rust_answer(fill={**BENCH_THE_STARTER, "moves": {}}),                # not a list
    # a center-only board with Wemby into a slot he can't fill: the Week desk's check refuses it
    rust_answer(fill={**BENCH_THE_STARTER, "moves": [{**BENCH_THE_STARTER["moves"][0], "to_slot_id": 0}]}),
    # a move from a slot he isn't in
    rust_answer(fill={**BENCH_THE_STARTER, "moves": [{**BENCH_THE_STARTER["moves"][0], "from_slot_id": UT}]}),
    # Wemby starts in C, but its holder stays: two in one slot
    rust_answer(fill={**BENCH_THE_STARTER, "moves": BENCH_THE_STARTER["moves"][:1]}),
])
def test_an_answer_that_can_t_be_used_is_an_error(service, failure):
    def post(path, payload, timeout):
        assert path == "/v1/day/plan"
        if isinstance(failure, Exception):
            raise failure
        return failure

    service.setattr(oc, "post", post)
    with capture_logs() as logs, unavailable():
        run(day_plan.plan(wemby_board(), None, fill="espn"))
    assert [e["endpoint"] for e in logs if e["event"] == "optimizer_answer_failed"] == ["day_plan"]
    assert [(r["endpoint"], r["outcome"]) for r in optimizer_shadows._take(10)] == [("day_plan", "failed")]


@pytest.mark.parametrize("ir", [
    {},                                                                   # not a list
    [{"kind": "ir_out", "player_id": 77, "move": None, "blocked_reason": "roster_full"}],   # not on the board
    [{"kind": "ir_in", "player_id": 4, "move": {"player_id": 2, "from_slot_id": C, "to_slot_id": IR_SLOT_ID,
                                                 "role": "shift", "note": "OUT"}, "blocked_reason": None}],
    [{"kind": "ir_in", "player_id": 1, "move": {"player_id": 1, "from_slot_id": BENCH_SLOT_ID,   # not injured
                                                 "to_slot_id": IR_SLOT_ID, "role": "shift", "note": "OUT"},
      "blocked_reason": None}],
])
def test_ir_actions_that_can_t_be_used_are_an_error(service, ir):
    service.setattr(oc, "post", lambda path, payload, timeout: rust_answer(ir=ir))
    with unavailable():
        run(day_plan.plan(wemby_board(), None, ir="espn"))


def test_a_blocked_ir_action_reads_back(service):
    blocked = [{"kind": "ir_out", "player_id": 4, "move": None, "blocked_reason": "roster_full"}]
    service.setattr(oc, "post", lambda path, payload, timeout: rust_answer(ir=blocked))
    planned = run(day_plan.plan(wemby_board(), None, ir="espn"))
    assert planned.ir == (IrAction("ir_out", 4, None, "roster_full"),)


def test_a_reaction_moves_the_player_it_answers(service):
    """Wemby's verdict changed: a reaction that only moves someone else is no answer."""
    other = {"moves": [{"player_id": 2, "from_slot_id": C, "to_slot_id": BENCH_SLOT_ID, "role": "bench",
                        "note": None}], "unfilled": [], "summary": "1 bench"}
    service.setattr(oc, "post", lambda path, payload, timeout: rust_answer(reaction=other))
    with unavailable():
        run(day_plan.plan(wemby_board(), None, reaction=1, reaction_on="espn"))
    empty = {"moves": [], "unfilled": [], "summary": "Lineup is set"}
    service.setattr(oc, "post", lambda path, payload, timeout: rust_answer(reaction=empty))
    planned = run(day_plan.plan(wemby_board(), None, reaction=1, reaction_on="espn"))
    assert planned.reaction.moves == ()


def _moves(*moves):
    return [{"player_id": pid, "from_slot_id": a, "to_slot_id": b, "role": role, "note": None}
            for pid, a, b, role in moves]


@pytest.mark.parametrize("moves,usable", [
    (_moves((1, BENCH_SLOT_ID, C, "start"), (2, C, BENCH_SLOT_ID, "bench")), True),
    # the same chain and a move it doesn't need: the reaction is that one chain and nothing else
    (_moves((1, BENCH_SLOT_ID, C, "start"), (2, C, BENCH_SLOT_ID, "bench"), (3, UT, BENCH_SLOT_ID, "bench")), False),
    (_moves((3, UT, BENCH_SLOT_ID, "bench"), (1, BENCH_SLOT_ID, C, "start"), (2, C, BENCH_SLOT_ID, "bench")), False),
    # a chain that starts the player it answers' replacement but benches someone else
    (_moves((1, BENCH_SLOT_ID, UT, "start"), (3, UT, BENCH_SLOT_ID, "bench")), False),
])
def test_a_reaction_is_one_chain(service, moves, usable):
    """The starter at C (player 2) is now out: Wemby takes his slot, and nothing else moves."""
    reaction = {"moves": moves, "unfilled": [], "summary": "1 start, 1 bench"}
    service.setattr(oc, "post", lambda path, payload, timeout: rust_answer(reaction=reaction))
    if usable:
        assert len(run(day_plan.plan(wemby_board(), None, reaction=2, reaction_on="espn")).reaction.moves) == 2
    else:
        with unavailable():
            run(day_plan.plan(wemby_board(), None, reaction=2, reaction_on="espn"))


def test_a_player_moved_in_two_chains_is_one_move():
    """The fill may shift a player and then move him again; the transaction is where he ends."""
    espn = day_plan.planner_players(wemby_board())
    moves = [Move(2, C, UT, role="shift"), Move(3, UT, BENCH_SLOT_ID, role="bench"),
             Move(2, UT, C, role="shift"), Move(1, BENCH_SLOT_ID, UT, role="start")]
    assert day_plan.net_moves(espn, moves) == [Move(3, UT, BENCH_SLOT_ID), Move(1, BENCH_SLOT_ID, UT)]
    with pytest.raises(ValueError):
        day_plan.net_moves(espn, [Move(2, UT, C)])


@pytest.mark.parametrize("hop,locked", [
    (Move(2, C, UT, role="shift"), True),                                 # a locked player away and back
    (Move(2, C, 0, role="shift"), False),                                 # a stop in a slot he can't fill
])
def test_every_move_of_a_player_is_checked_on_its_own(hop, locked):
    """Every move goes to the writer as it is, so one that ends where it began still has to be
    sendable at each step: the net transaction alone would hide it."""
    espn = [replace(p, locked=True) if locked and p.player_id == 2 else p
            for p in day_plan.planner_players(wemby_board())]
    back = Move(2, hop.to_slot_id, C, role="shift")
    with pytest.raises(ValueError, match="LOCKED" if locked else "INELIGIBLE"):
        day_plan.net_moves(espn, [hop, back, Move(1, BENCH_SLOT_ID, UT, role="start"),
                                  Move(3, UT, BENCH_SLOT_ID, role="bench")])


START_THE_OUT_PLAYER = {"moves": [{"player_id": 4, "from_slot_id": BENCH_SLOT_ID, "to_slot_id": UT, "role": "start",
                                   "note": None},
                                  {"player_id": 3, "from_slot_id": UT, "to_slot_id": BENCH_SLOT_ID, "role": "bench",
                                   "note": None}],
                        "unfilled": [], "summary": "1 start, 1 bench"}
TO_IR = [{"kind": "ir_in", "player_id": 4, "move": {"player_id": 4, "from_slot_id": BENCH_SLOT_ID,
                                                    "to_slot_id": IR_SLOT_ID, "role": "shift", "note": "OUT"},
          "blocked_reason": None}]


def test_a_fill_on_ir_s_board_never_starts_a_player_headed_to_ir(service):
    """IR before a start: the bench player IR takes is on IR for the fill, so a fill that starts him
    is no answer."""
    service.setattr(oc, "post", lambda path, payload, timeout: rust_answer(fill=START_THE_OUT_PLAYER, ir=TO_IR))
    state = wemby_board()
    with unavailable():
        run(day_plan.plan(state, None, fill="espn", ir_first_=True, ir="espn"))
    planned = run(day_plan.plan(state, None, fill="espn", ir="espn"))        # a fill on ESPN's own board
    assert 4 in {m.player_id for m in planned.fill.moves}


def test_a_pinned_player_never_moves(service):
    hold = steering.Hold(1, steering.PIN, 2, DAY, DAY)
    service.setattr(oc, "post", lambda path, payload, timeout: rust_answer(fill=BENCH_THE_STARTER))
    with unavailable():
        run(day_plan.plan(wemby_board(), None, holds=[hold], fill="espn"))


def test_a_coded_refusal_is_the_league_s_own_error(service):
    request = httpx.Request("POST", "http://features.test:8080/v1/day/plan")

    def post(path, payload, timeout):
        raise httpx.HTTPStatusError("422", request=request, response=httpx.Response(
            422, json={"error": "no", "code": "DAY_REFUSED"}, request=request))

    service.setattr(oc, "post", post)
    with pytest.raises(BadRequestError) as raised:
        run(day_plan.plan(wemby_board(), None, fill="espn"))
    assert raised.value.error_code == "DAY_REFUSED"


def test_a_timeout_pauses_the_asks_for_a_while(service):
    service.setattr(day_plan, "_paused_until", 0.0)
    asked = []

    def post(path, payload, timeout):
        asked.append(path)
        raise httpx.ReadTimeout("slow")

    service.setattr(oc, "post", post)
    with capture_logs() as logs:
        for _ in range(3):
            with unavailable():
                run(day_plan.plan(wemby_board(), None, fill="espn"))
    assert asked == ["/v1/day/plan"]                                       # only the first waited
    # the ones turned away unasked are recorded like the timeout
    assert [e["error"] for e in logs if e["event"] == "optimizer_answer_failed"] == ["ReadTimeout", "Paused", "Paused"]
    failed = [(r["endpoint"], r["outcome"], r["error"]) for r in optimizer_shadows._take(10)]
    assert failed == [("day_plan", "failed", "ReadTimeout")] + [("day_plan", "failed", "Paused")] * 2
    service.setattr(day_plan, "_paused_until", 0.0)
    service.setattr(oc, "post", lambda path, payload, timeout: (_ for _ in ()).throw(_status(400)))
    for _ in range(2):
        with unavailable():
            run(day_plan.plan(wemby_board(), None, fill="espn"))
    assert day_plan._paused_until == 0.0                                   # a refusal doesn't pause


def test_bad_telemetry_never_costs_the_plan(service):
    service.setattr(oc, "post", lambda path, payload, timeout: rust_answer(fill=BENCH_THE_STARTER, values=1))
    planned = run(day_plan.plan(wemby_board(), None, fill="espn"))
    assert len(planned.fill.moves) == 2


def test_with_no_engine_state_the_service_still_plans(service):
    """The day's plan is the one answer taken without engine state: the board's values order it,
    which are the engine's own prices (step 7e)."""
    service.setattr(oc, "post", lambda path, payload, timeout: rust_answer(engine=None, fill=BENCH_THE_STARTER))
    priced = wemby_board()
    priced = priced.model_copy(update={"players": [p.model_copy(update={"value_source": "engine"})
                                                   for p in priced.players]})
    planned = run(day_plan.plan(priced, None, fill="espn"))
    assert planned.engine_as_of is None and len(planned.fill.moves) == 2
    service.setattr(oc, "post", lambda path, payload, timeout: {"teams": [], "engine": None})
    with unavailable():                                                   # the league's answers still need one
        fc.answer("league_projection", {"rosters": []})


def test_a_plan_on_a_board_with_no_prices_and_no_engine_state_is_an_error(service):
    """A board whose prices couldn't be read carries none, and with no engine state either the plan
    would order its players by nothing and could bench a star: nothing is written from it, and a
    job leaves the team for its next run. With engine state the service prices the board itself."""
    service.setattr(oc, "post", lambda path, payload, timeout: rust_answer(engine=None, fill=BENCH_THE_STARTER))
    with unavailable():
        run(day_plan.plan(wemby_board(), None, fill="espn"))
    assert [(r["endpoint"], r["outcome"]) for r in optimizer_shadows._take(10)] == [("day_plan", "failed")]
    assert day_plan._paused_until == 0.0                                   # not a timeout: no pause

    service.setattr(oc, "post", lambda path, payload, timeout: rust_answer(fill=BENCH_THE_STARTER))
    assert len(run(day_plan.plan(wemby_board(), None, fill="espn")).fill.moves) == 2


def test_a_scoring_read_that_fails_is_an_error(service):
    def broken(info):
        raise RuntimeError("no database")

    service.setattr(fc, "board_scoring", broken)
    service.setattr(fc, "answer", lambda *a, **k: pytest.fail("asked"))
    with unavailable():
        run(day_plan.plan(wemby_board(), None, fill="espn"))
    assert [(r["endpoint"], r["outcome"]) for r in optimizer_shadows._take(10)] == [("day_plan", "failed")]


# ---- the callers ------------------------------------------------------------------------------


def test_the_team_fill_asks_for_the_fill_with_the_team_s_holds(monkeypatch):
    hold = steering.Hold(1, steering.PIN, 1, DAY, DAY)
    seen = {}

    async def holds_for(team_id, today=None):
        seen["holds_for"] = (team_id, today)
        return [hold]

    async def plan(state, league_info, **ask):
        seen.update(ask=ask, league_info=league_info)
        return day_plan.DayPlan(fill=Plan((), (), "Lineup is set"))

    async def no_verdicts(ids, game_date):
        return []

    from services import availability_service
    monkeypatch.setattr(steering, "holds_for", holds_for)
    monkeypatch.setattr(availability_service.AvailabilityService, "today", staticmethod(no_verdicts))
    monkeypatch.setattr(day_plan, "plan", plan)
    info = SimpleNamespace(league_id=7)
    filled = run(steering.team_fill(23, wemby_board(), info, caller="auto_lineup"))
    assert filled.summary == "Lineup is set" and seen["league_info"] is info
    assert seen["holds_for"] == (23, DAY)
    # no verdicts held on the board: ESPN's statuses stand
    assert seen["ask"] == {"day": DAY, "verdicts": None, "holds": [hold], "fill": "verdicts",
                           "context": {"team_id": 23, "caller": "auto_lineup"}}


def test_the_team_fill_plans_on_our_verdicts(monkeypatch):
    """yoyo mama's Dec 14: ESPN still had Kyrie day-to-day at the run while the NBA's report had him
    doubtful. Auto-lineup's fill plans on our verdict, as daily actions and the late-scratch swap do,
    and on ESPN's statuses when the verdicts can't be read."""
    from services import availability_service
    from schemas.availability import Verdict
    seen = {}

    async def holds_for(team_id, today=None):
        return []

    async def today(ids, game_date):
        seen["read"] = (sorted(ids), game_date)
        return [Verdict(nba_player_id=1641705, game_date=DAY.isoformat(), verdict="doubtful", final=False,
                        previous_verdict="day_to_day")]

    async def plan(state, league_info, **ask):
        seen["ask"] = ask
        return day_plan.DayPlan(fill=Plan((), (), "Lineup is set"))

    monkeypatch.setattr(steering, "holds_for", holds_for)
    monkeypatch.setattr(availability_service.AvailabilityService, "today", staticmethod(today))
    monkeypatch.setattr(day_plan, "plan", plan)
    run(steering.team_fill(25, wemby_board(), SimpleNamespace(), caller="auto_lineup"))
    assert seen["read"][1] == DAY and 1641705 in seen["read"][0]
    assert seen["ask"]["fill"] == "verdicts"
    assert seen["ask"]["verdicts"] == {1641705: ("doubtful", "day_to_day")}

    async def broken(ids, game_date):
        raise RuntimeError("db down")

    monkeypatch.setattr(availability_service.AvailabilityService, "today", staticmethod(broken))
    with capture_logs() as logs:
        run(steering.team_fill(25, wemby_board(), SimpleNamespace(), caller="auto_lineup"))
    assert seen["ask"]["verdicts"] is None and seen["ask"]["fill"] == "verdicts"
    assert any(e["event"] == "board_verdicts_failed" and e["team_id"] == 25 for e in logs)
