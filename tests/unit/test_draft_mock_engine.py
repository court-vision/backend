"""
The mock seats' picks, decided by the features service (Rust plan steps 5b and 5d), with the
room's reads and writes stubbed (no database) and the service stood in for.

`DraftMockService.advance` reads the room, has the picks decided and writes them. The deciding is
the service's: the backend puts the market's queue in order (`order_key_of`, `sort_candidates`),
sends the turns to play, what each seat holds, the caps and the queue (`request_of`), and turns
the answer into the rows to write (`result_of`), refusing an answer that is not a run of the turns
it sent. No Python plays a seat: when the service isn't set up, can't answer or answers something
unusable, the advance is an error (503) and nothing is written. A room that changed between the
read and the write is read again. Who each seat takes, the draw behind a reach and the cap rule
are checked in the features repo (`fantasy/tests/mock.rs`, `fantasy/src/mock.rs`).
"""

import asyncio
import json
from collections import deque
from datetime import date

import httpx
import pytest
from pydantic import SecretStr
from structlog.testing import capture_logs

from core.errors import ConflictError, ServiceUnavailableError
from core.settings import settings
from db import base as db_base
from schemas.draft import MockAdvanceRequest
from services import draft_board_engine as board_engine
from services import draft_mock_service as mock
from services import optimizer_client as oc
from services import optimizer_shadows
from services.draft_board_service import BoardSession
from services.draft_mock_service import (
    DraftMockService,
    MockCandidate,
    MockGeometry,
    MockPlan,
    MockPool,
    order_key_of,
    run_limit,
    sort_candidates,
)
from services.scoring.resolver import resolve_scoring

from tests import features_standin
from tests.unit.test_draft_board_engine import GUARD, ROOKIE, STRANGER, WEMBY, WING, facts, league

pytestmark = pytest.mark.unit

POSITIONS = ["PG", "SG", "SF", "PF", "C"]
COARSE = {"PG": "G", "SG": "G", "SF": "F", "PF": "F", "C": "C"}


def run(coro):
    return asyncio.run(coro)


def candidates(count: int = 20) -> list[MockCandidate]:
    """Player i is the i-th name on the market's board."""
    return [MockCandidate(player_id=i, espn_id=1000 + i, name=f"Player {i}", order_key=float(i))
            for i in range(1, count + 1)]


def market_pool(count: int = 20) -> MockPool:
    """Positions cycling PG..C; player 20 is someone the snapshot gave no primary position."""
    primary = {i: POSITIONS[(i - 1) % 5] for i in range(1, count)}
    coarse = {i: COARSE[POSITIONS[(i - 1) % 5]] for i in range(1, count + 1)}
    return MockPool(candidates=candidates(count), primary=primary, coarse=coarse, market_as_of=date(2026, 9, 1))


def plan(**fields) -> MockPlan:
    """A four-seat, three-round snake at its first pick, me in seat 3, one centre allowed."""
    geometry = fields.pop("geometry", None) or MockGeometry(
        session_id=7, league_size=4, draft_type="snake", total_picks=12, front=1, my_slot=3)
    base = dict(session_id=7, scoring=None, limits={"C": 1}, geometry=geometry, seat_rosters={},
                drafted=frozenset(), pool=market_pool())
    base.update(fields)
    return MockPlan(**base)


def picked(*pairs) -> dict:
    """The service's answer: these (pick, player) pairs made, every turn played."""
    return {"picks": [{"overall_pick": k, "player_id": pid} for k, pid in pairs], "stopped": None,
            "by_value": False, "live_as_of": None, "engine": None, "ms": 0.4}


# ---- the queue's order -------------------------------------------------------------------------


def test_adp_is_preferred_over_the_editorial_rank():
    """What real drafts did beats what ESPN says they should have done."""
    assert order_key_of(14.6, 9) == 14.6
    assert order_key_of(None, 9) == 9.0
    assert order_key_of(None, None) is None


def test_equal_keys_break_on_player_id_rather_than_row_order():
    """Otherwise a mock replays differently after Postgres returns the rows in another order."""
    tied = [
        MockCandidate(player_id=9, order_key=3.0),
        MockCandidate(player_id=2, order_key=3.0),
        MockCandidate(player_id=5, order_key=1.0),
    ]
    assert [c.player_id for c in sort_candidates(tied)] == [5, 2, 9]
    assert sort_candidates(tied) == sort_candidates(list(reversed(tied)))


# ---- how far a run goes -------------------------------------------------------------------------


def replay_room(**fields) -> MockGeometry:
    """The replay league's shape: a 4-team, 13-round snake, me in seat 3."""
    base = dict(session_id=7, league_size=4, draft_type="snake", total_picks=52, front=1, my_slot=3)
    base.update(fields)
    return MockGeometry(**base)


def test_to_my_turn_is_the_pick_before_mine_and_to_the_end_is_the_last():
    assert run_limit(replay_room(), "my_turn") == 2
    assert run_limit(replay_room(), "end") == 52
    # already on the clock: nothing to play. The button is idempotent
    assert run_limit(replay_room(front=3, used=frozenset({1, 2})), "my_turn") == 2
    assert mock.request_of(plan(geometry=replay_room(front=3, used=frozenset({1, 2}))), "my_turn")["turns"] == []


def test_to_my_turn_runs_to_the_end_once_my_last_turn_is_behind_me():
    """How a mock finishes on 'Sim to my pick' alone: my seat's last turn is pick 51 of 52, so the
    button has to be able to draft the 52nd."""
    late = replay_room(front=52, used=frozenset(range(1, 52)))
    assert run_limit(late, "my_turn") == 52
    assert mock.request_of(plan(geometry=late), "my_turn")["turns"] == [{"overall_pick": 52, "seat": 4}]


def test_a_room_with_no_slot_runs_to_the_end():
    assert run_limit(replay_room(my_slot=None), "end") == 52


def test_a_keeper_s_turn_before_mine_is_not_my_turn():
    """Seat 3's pick 3 is a keeper, spent before the draft started: my next turn is pick 6."""
    kept = replay_room(used=frozenset({3}), keeper_picks=frozenset({3}))
    assert run_limit(kept, "my_turn") == 5
    assert [t["overall_pick"] for t in mock.request_of(plan(geometry=kept), "my_turn")["turns"]] == [1, 2, 4, 5]


# ---- the request -------------------------------------------------------------------------------


def test_an_advance_goes_as_the_service_takes_it():
    body = mock.request_of(plan(), "my_turn")

    json.dumps(body, allow_nan=False)
    assert body["session_id"] == 7
    # to my turn: the two seats ahead of me, each named
    assert body["turns"] == [{"overall_pick": 1, "seat": 1}, {"overall_pick": 2, "seat": 2}]
    assert body["seats"] == {} and body["drafted"] == [] and body["position_limits"] == {"C": 1}
    # what the cap rule counts, for everyone the market or the room knows
    assert len(body["people"]) == 20
    assert body["people"][4] == {"player_id": 5, "primary": "C", "coarse": "C"}
    assert body["people"][19] == {"player_id": 20, "primary": None, "coarse": "C"}
    # the market's queue, and no board to rank
    assert body["candidates"][:2] == [{"player_id": 1, "order_key": 1.0}, {"player_id": 2, "order_key": 2.0}]
    assert len(body["candidates"]) == 20 and "board" not in body


def test_the_turns_run_to_the_end_and_step_over_spent_picks():
    # a snake's second round runs back: 4 3 2 1; pick 6 is a keeper, pick 1 already made
    geometry = MockGeometry(session_id=7, league_size=4, draft_type="snake", total_picks=12, front=2, my_slot=3,
                            used=frozenset({1, 6}), keeper_picks=frozenset({6}))
    room = plan(geometry=geometry, seat_rosters={1: frozenset({4}), 3: frozenset({9, 2})},
                drafted=frozenset({4, 9, 2}))
    body = mock.request_of(room, "end")

    assert [(t["overall_pick"], t["seat"]) for t in body["turns"]] == [
        (2, 2), (3, 3), (4, 4), (5, 4), (7, 2), (8, 1), (9, 1), (10, 2), (11, 3), (12, 4)]
    assert body["seats"] == {"1": [4], "3": [2, 9]} and body["drafted"] == [2, 4, 9]
    # nobody already drafted is in the queue, though the cap rule still knows them
    assert {c["player_id"] for c in body["candidates"]} == set(range(1, 21)) - {2, 4, 9}
    assert len(body["people"]) == 20
    # to my turn from here is pick 2 alone
    assert [t["overall_pick"] for t in mock.request_of(room, "my_turn")["turns"]] == [2]


def test_with_no_market_the_room_s_board_goes_for_the_service_to_rank():
    scoring = resolve_scoring(league())
    pool = MockPool(candidates=[], primary={}, coarse={}, fallback=True, facts=facts())
    body = mock.request_of(plan(scoring=scoring, pool=pool, limits={"C": 2}), "my_turn")

    json.dumps(body, allow_nan=False)
    assert body["candidates"] is None
    # the board as the recap ranks it: the league's own size, nobody taken off by a caller
    assert body["board"] == board_engine.request_of(scoring, frozenset(), frozenset(), facts(), BoardSession())
    people = {p["player_id"]: p for p in body["people"]}
    assert set(people) == {WEMBY, ROOKIE, WING, GUARD, STRANGER}
    assert people[WEMBY] == {"player_id": WEMBY, "primary": "C", "coarse": "C"}
    assert people[GUARD] == {"player_id": GUARD, "primary": None, "coarse": "G"}


# ---- the answer --------------------------------------------------------------------------------


def test_the_service_s_picks_become_the_rows_to_write():
    room = plan()
    body = mock.request_of(room, "my_turn")
    result = mock.result_of(room, "my_turn", body, picked((1, 2), (2, 1)))

    first, second = result.picks
    assert (first.overall_pick, first.round, first.slot, first.by_me) == (1, 1, 1, False)
    # the candidate as the pool read him: his name and ESPN id go on the pick
    assert first.candidate == MockCandidate(player_id=2, espn_id=1002, name="Player 2", order_key=2.0)
    assert (second.overall_pick, second.slot, second.candidate.player_id) == (2, 2, 1)
    # every turn played, and the turns ran to my pick
    assert (result.stopped_at, result.stopped_reason, result.blocked_slot) == (3, "my_turn", None)


def test_a_run_to_the_end_says_the_draft_is_over_and_marks_my_picks():
    room = plan()
    body = mock.request_of(room, "end")
    result = mock.result_of(room, "end", body, picked(*((k, k) for k in range(1, 13))))

    assert (result.stopped_at, result.stopped_reason) == (None, "end")
    assert [p.overall_pick for p in result.picks if p.by_me] == [3, 6, 11]
    assert [(p.round, p.slot) for p in result.picks[3:6]] == [(1, 4), (2, 4), (2, 3)]


def test_a_run_that_stopped_short_says_where_and_why():
    room = plan()
    body = mock.request_of(room, "end")
    found = picked((1, 5), (2, 3))
    found["stopped"] = {"at": 3, "reason": "cap_blocked", "seat": 3}
    result = mock.result_of(room, "end", body, found)

    assert len(result.picks) == 2
    assert (result.stopped_at, result.stopped_reason, result.blocked_slot) == (3, "cap_blocked", 3)

    found["stopped"] = {"at": 3, "reason": "pool_exhausted", "seat": None}
    result = mock.result_of(room, "end", body, found)
    assert (result.stopped_reason, result.blocked_slot) == ("pool_exhausted", None)


def test_with_no_market_a_pick_is_named_as_the_board_names_him():
    pool = MockPool(candidates=[], primary={}, coarse={}, fallback=True, facts=facts())
    room = plan(scoring=resolve_scoring(league()), pool=pool, drafted=frozenset({WING}))
    body = mock.request_of(room, "my_turn")
    result = mock.result_of(room, "my_turn", body, picked((1, WEMBY), (2, GUARD)))

    assert [(p.candidate.player_id, p.candidate.name, p.candidate.espn_id) for p in result.picks] == [
        (WEMBY, "Victor Wembanyama", 501), (GUARD, "Made-up Guard", 502)]
    # a player already drafted is not one the seats can take
    with pytest.raises(ValueError):
        mock.result_of(room, "my_turn", body, picked((1, WEMBY), (2, WING)))


def stopped(at, reason="cap_blocked", seat=1, *pairs) -> dict:
    found = picked(*pairs)
    found["stopped"] = {"at": at, "reason": reason, "seat": seat}
    return found


@pytest.mark.parametrize("unusable", [
    picked((1, 2), (3, 1)),                         # a pick number that was not the next turn
    picked((2, 2), (1, 1)),                         # out of order
    picked((1, 2), (2, 1), (3, 3)),                 # more picks than turns sent
    picked((1, 2)),                                 # a turn left unplayed and no word why
    stopped(1, "cap_blocked", 1, (1, 2), (2, 1)),   # every turn played, and a stop as well
    stopped(3, "cap_blocked", 1, (1, 2)),           # a stop that is not at the first turn left
    stopped(2, "bored", 1, (1, 2)),                 # a reason the room has no words for
    stopped(2, "cap_blocked", 1, (1, 2)),           # a cap stop for a seat that is not on the clock
    stopped(2, "cap_blocked", None, (1, 2)),        # a cap stop for nobody
    stopped(2, "pool_exhausted", 2, (1, 2)),        # an empty pool pinned on one seat
    picked((1, 2), (2, 2)),                         # one player twice
    picked((1, 2), (2, 99)),                        # a player who is not in the queue
    picked((1, 2), (2, True)),                      # an id that is no number
    picked((1, 2), (2, 1.0)),
    {"picks": None, "stopped": None},
    {"stopped": None},
])
def test_an_answer_that_is_not_a_run_of_the_turns_sent_is_refused(unusable):
    room = plan()
    body = mock.request_of(room, "my_turn")
    with pytest.raises((ValueError, KeyError, TypeError)):
        mock.result_of(room, "my_turn", body, unusable)


# ---- deciding ---------------------------------------------------------------------------------


@pytest.fixture
def service(monkeypatch):
    """The service set up, an empty dashboard queue, and the database stood in for."""
    monkeypatch.setattr(settings, "features_token", SecretStr("t0ken"))
    monkeypatch.setattr(oc, "FEATURES_SERVER_ENDPOINT", "http://features.test:8080")
    monkeypatch.setattr(optimizer_shadows, "_rows", deque())

    async def run_db(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(db_base, "run_db", run_db)
    return monkeypatch


def shadow_rows():
    return [(r["endpoint"], r["outcome"]) for r in optimizer_shadows._take(10)]


def unavailable(coro):
    """Run `coro`, which must end in the error the page shows when the seats can't be drafted."""
    with pytest.raises(ServiceUnavailableError) as raised:
        run(coro)
    assert (raised.value.error_code, raised.value.status_code) == ("PRICING_UNAVAILABLE", 503)


def test_the_picks_are_the_services(service):
    asked = []

    def post(path, payload, timeout):
        asked.append((path, payload, timeout))
        return picked((1, 4), (2, 3))

    service.setattr(oc, "post", post)
    with capture_logs() as logs:
        decision = run(DraftMockService._decide(plan(), "my_turn"))

    [(path, payload, timeout)] = asked
    assert path == "/v1/draft/mock" and timeout.read == 3.0
    assert payload == mock.request_of(plan(), "my_turn")
    # not the head of the queue: the answer is the service's own
    assert [(p.overall_pick, p.candidate.player_id) for p in decision.result.picks] == [(1, 4), (2, 3)]
    assert (decision.fallback, decision.market_as_of) == (False, date(2026, 9, 1))
    assert "optimizer_answered" in [entry["event"] for entry in logs]
    assert shadow_rows() == []


def test_with_no_market_the_service_ranks_the_board_and_the_advance_says_so(service):
    asked = []

    def post(path, payload, timeout):
        asked.append(payload)
        return {**picked((1, WEMBY), (2, GUARD)), "by_value": True}

    service.setattr(oc, "post", post)
    waiting = MockPool(candidates=[], primary={}, coarse={}, fallback=True, facts=facts())
    room = plan(scoring=resolve_scoring(league()), pool=waiting, drafted=frozenset({WING}))
    decision = run(DraftMockService._decide(room, "my_turn"))

    [payload] = asked
    assert payload["candidates"] is None and payload["drafted"] == [WING]
    assert {p["player_id"] for p in payload["board"]["players"]} >= {WEMBY, WING, GUARD}
    assert [(p.overall_pick, p.candidate.name) for p in decision.result.picks] == [
        (1, "Victor Wembanyama"), (2, "Made-up Guard")]
    # drafted by our own ranking, which the room says beside the picks
    assert (decision.fallback, decision.market_as_of) == (True, None)


@pytest.mark.parametrize("failure", [
    httpx.ConnectError("no route"),
    httpx.ReadTimeout("slow"),
    httpx.HTTPStatusError("503", request=httpx.Request("POST", "http://features.test/v1/draft/mock"),
                          response=httpx.Response(503, json={"error": "an in-season board needs the engine's state"})),
    httpx.HTTPStatusError("400", request=httpx.Request("POST", "http://features.test/v1/draft/mock"),
                          response=httpx.Response(400, json={"error": "no", "code": "DRAFT_BAD_REQUEST"})),
])
def test_an_advance_the_service_cant_decide_is_an_error(service, failure):
    """Nobody else plays the seats."""
    def post(*args, **kwargs):
        raise failure

    service.setattr(oc, "post", post)
    with capture_logs() as logs:
        unavailable(DraftMockService._decide(plan(), "end"))

    [failed] = [entry for entry in logs if entry["event"] == "optimizer_answer_failed"]
    assert (failed["endpoint"], failed["session_id"]) == ("draft_mock", 7)
    assert shadow_rows() == [("draft_mock", "failed")]


@pytest.mark.parametrize("unusable", [
    picked((1, 2), (2, 99)),                        # a player who is not in the queue
    picked((1, 2)),                                 # a turn left unplayed and no word why
    {"picks": None, "stopped": None},
])
def test_an_answer_that_is_not_a_run_of_the_turns_is_an_error(service, unusable):
    service.setattr(oc, "post", lambda *a, **k: unusable)
    with capture_logs() as logs:
        unavailable(DraftMockService._decide(plan(), "my_turn"))

    assert "optimizer_answer_failed" in [entry["event"] for entry in logs]
    assert shadow_rows() == [("draft_mock", "failed")]


def test_with_no_market_a_board_the_service_cant_rank_is_an_error(service):
    def post(*args, **kwargs):
        raise httpx.ConnectError("no route")

    service.setattr(oc, "post", post)
    waiting = MockPool(candidates=[], primary={}, coarse={}, fallback=True, facts=facts())
    unavailable(DraftMockService._decide(plan(scoring=resolve_scoring(league()), pool=waiting), "my_turn"))


def test_without_the_service_set_up_an_advance_is_an_error_and_nobody_is_asked(service):
    service.setattr(settings, "features_token", None)
    service.setattr(oc, "post", lambda *a, **k: pytest.fail("asked"))

    unavailable(DraftMockService._decide(plan(), "my_turn"))
    assert shadow_rows() == [("draft_mock", "failed")]      # counted on the dashboard like any failed call


# ---- a room that moves under an advance ---------------------------------------------------------


def advance_with(monkeypatch, writes: list) -> tuple[list, list]:
    """`advance` with the room's read and write stood in for: each write answers the next of
    `writes` (None: the room changed since the read). Returns what was read and written."""
    read, written = [], []

    async def run_db(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(db_base, "run_db", run_db)
    features_standin.serve(monkeypatch, {features_standin.DRAFT_MOCK: features_standin.draft_mock})

    def do_read(session_id, until):
        read.append((session_id, until))
        return plan()

    def do_write(session_id, until, room, decision):
        written.append([(p.overall_pick, p.candidate.player_id) for p in decision.result.picks])
        return writes.pop(0)

    monkeypatch.setattr(DraftMockService, "_read", staticmethod(do_read))
    monkeypatch.setattr(DraftMockService, "_write", staticmethod(do_write))
    return read, written


def test_a_room_that_changed_since_it_was_read_is_read_and_decided_again(monkeypatch):
    done = object()
    read, written = advance_with(monkeypatch, [None, done])

    assert run(DraftMockService.advance(7, MockAdvanceRequest(until="my_turn"))) is done
    assert read == [(7, "my_turn")] * 2 and len(written) == 2


def test_a_room_that_keeps_changing_is_given_up_on(monkeypatch):
    read, written = advance_with(monkeypatch, [None] * 10)

    with pytest.raises(ConflictError) as refused:
        run(DraftMockService.advance(7, MockAdvanceRequest(until="end")))

    assert refused.value.error_code == "DRAFT_MOCK_ROOM_MOVED"
    assert len(read) == len(written) == mock.ATTEMPTS == 3


def test_an_advance_that_cant_be_decided_writes_nothing(monkeypatch):
    read, written = advance_with(monkeypatch, [object()])

    def no_route(payload):
        raise httpx.ConnectError("no route")

    features_standin.serve(monkeypatch, {features_standin.DRAFT_MOCK: no_route})
    unavailable(DraftMockService.advance(7, MockAdvanceRequest(until="end")))

    assert read == [(7, "end")] and written == []


def test_the_stand_in_s_seats_take_the_queue_in_order_and_stop_at_a_cap():
    """The stand-in the room tests draft with (`tests.features_standin.draft_mock`), by hand: one
    centre a seat, positions cycling PG..C, so seat 4 takes the first centre at pick 5 and the
    fourth seat to need one finds none it may hold."""
    room = plan()
    body = mock.request_of(room, "end")
    answer = features_standin.draft_mock(body)
    assert [(p["overall_pick"], p["player_id"]) for p in answer["picks"]] == [(k, k) for k in range(1, 13)]
    assert answer["stopped"] is None and answer["by_value"] is False

    # only centres left in the queue, six of them: each seat takes one, and the fifth turn's seat is capped
    centres = MockPool(candidates=[c for c in candidates(30) if c.player_id % 5 == 0],
                       primary=market_pool(30).primary, coarse=market_pool(30).coarse, market_as_of=date(2026, 9, 1))
    body = mock.request_of(plan(pool=centres), "end")
    answer = features_standin.draft_mock(body)
    assert [(p["overall_pick"], p["player_id"]) for p in answer["picks"]] == [(1, 5), (2, 10), (3, 15), (4, 20)]
    assert answer["stopped"] == {"at": 5, "reason": "cap_blocked", "seat": 4}
    result = mock.result_of(plan(pool=centres), "end", body, answer)
    assert (result.stopped_at, result.stopped_reason, result.blocked_slot) == (5, "cap_blocked", 4)
