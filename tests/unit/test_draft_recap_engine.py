"""
services.drafts.draft_recap_engine: the draft recap worked out by the features service (Rust plan steps
5b and 5d), with the reads stubbed (no database) and the service stood in for.

The backend sends a drafted room as the service takes it (`request_of`: the board's own request
with each ranked player's auction value, the picks, whose board grades the seats), lays the answer
out as the recap's rows (`response_of`: the picks' own columns, names, the meta), and
`DraftRecapService.get_recap` is that trip. When the service isn't set up, can't answer, or answers
something that can't be laid out, the recap is an error (503), never one worked out in Python. The
numbers themselves are the service's, checked in the features repo (`fantasy/tests/recap.rs`).
"""

import json
from datetime import date

import httpx
import pytest
from pydantic import SecretStr
from structlog.testing import capture_logs
from typestry import features

from api.deps import OwnedDraftSessionContext
from cv_core.errors import ServiceUnavailableError
from core.settings import settings
from db import base as db_base
from services.drafts import draft_board_engine as board_engine
from services.drafts import draft_recap_engine as engine
from services.numbers import optimizer_client as oc
from services.drafts.draft_board_service import BoardSession
from services.drafts.draft_recap import RecapPick
from services.drafts.draft_recap_service import DraftRecapService
from services.scoring.resolver import resolve_scoring

from tests import features_standin
from tests.features_standin import unanswered
from tests.unit.test_draft_board_engine import (
    GUARD,
    ROOKIE,
    TODAY,
    WEMBY,
    WING,
    facts,
    league,
    nine_cat,
    run,
    stored_ranks,
)

pytestmark = pytest.mark.unit


def room(**fields) -> OwnedDraftSessionContext:
    """A finished four-seat room, seat 1 mine."""
    base = dict(session_id=7, user_id=1, team_id=None, league_id=3, league=None, kind="manual", status="completed",
                draft_type="snake", pick_order=(1, 2, 3, 4), my_slot=1, rounds=1, punts=(), scoring_format=None,
                espn_league_id=None)
    base.update(fields)
    return OwnedDraftSessionContext(**base)


def picks() -> list[RecapPick]:
    """Four picks as the room recorded them, out of order: Wemby mine, the wing typed in by another
    name, a rookie only ESPN ranks, and a pick whose player never resolved and nobody's seat."""
    return [
        RecapPick(overall_pick=2, round=1, slot=2, player_id=WING, player_name="Wing As Typed", espn_team_id=9),
        RecapPick(overall_pick=1, round=1, slot=1, by_me=True, player_id=WEMBY, player_name="Wemby",
                  espn_player_id=None),
        RecapPick(overall_pick=4, round=1, slot=None, source="espn_sync", player_id=None, espn_player_id=4242,
                  player_name="Somebody Unresolved", bid=3.0),
        RecapPick(overall_pick=3, round=1, slot=3, player_id=ROOKIE, player_name="Rookie As Typed",
                  espn_player_id=777),
    ]


def priced(overall, pid, **fields) -> dict:
    """One pick as the service answers it."""
    base = {"overall_pick": overall, "player_id": pid, "team": None, "value": None, "cv_rank": None,
            "market_rank": None, "adp": None, "surplus_cv": None, "surplus_market": None, "value_over_slot": None,
            "market_value": None, "surplus_espn": None, "market_value_over_slot": None, "market_value_over_bid": None}
    base.update(fields)
    return base


def seat(slot, **fields) -> dict:
    base = {"slot": slot, "espn_team_id": None, "is_me": False, "picks": 1, "unscored": 0, "total_value": 0.0,
            "value_over_slot": 0.0, "grade": "C", "position": 2.0, "best_pick": None, "worst_pick": None,
            "market_value_over_slot": 0.0, "market_value_over_bid": None, "unpriced": 0}
    base.update(fields)
    return base


def standing(slot, value, rank) -> dict:
    return {"slot": slot, "categories": [], "roto_points": None, "roto_rank": None, "season_value": value,
            "value_rank": rank, "expected_wins": None, "h2h": []}


def answer(**fields) -> dict:
    """The service's answer for `picks()` over `facts()`."""
    base = {
        "picks": [
            priced(1, WEMBY, team="SAS", value=55.2, cv_rank=1, market_rank=2, adp=1.8, surplus_cv=0,
                   surplus_market=0.8, value_over_slot=0.0, market_value=62.0, surplus_espn=1,
                   market_value_over_slot=62.0),
            priced(2, WING, team="T03", value=40.1, cv_rank=2, market_rank=3, adp=3.4, surplus_cv=0,
                   surplus_market=1.4, value_over_slot=0.0, market_value=40.0, surplus_espn=1,
                   market_value_over_slot=-22.0),
            priced(3, ROOKIE, market_rank=1, surplus_espn=-2),
            priced(4, None),
        ],
        "seats": [
            seat(1, is_me=True, total_value=55.2, grade="A", position=1.0, best_pick=1, worst_pick=1,
                 market_value_over_slot=62.0),
            seat(2, espn_team_id=9, total_value=40.1, grade="D", position=3.0, best_pick=2, worst_pick=2,
                 market_value_over_slot=-22.0),
            seat(3, unscored=1, unpriced=1),
        ],
        "standings": [standing(1, 3588.0, 1.0), standing(2, 2606.5, 2.0), standing(3, 0.0, 3.0)],
        "graded_by": "market_value_over_slot",
        "unscored": 2,
        "unattributed": 1,
        "live_as_of": None,
        "engine": None,
        "ms": 2.4,
    }
    base.update(fields)
    return base


# ---- the request -------------------------------------------------------------------------------


def test_a_drafted_room_goes_as_the_service_takes_it():
    scoring = resolve_scoring(league())
    body = engine.request_of(scoring, room(), facts(), picks())

    json.dumps(body, allow_nan=False)       # nothing in it the wire can't carry
    # the board's own request for the room as the recap always valued it: nobody taken off by the
    # caller, the default playoff weight
    assert body["board"] == board_engine.request_of(
        scoring, frozenset(), frozenset(), facts(), BoardSession.of(room()), auction=True)
    assert body["board"]["league"]["league_size"] == 4 and body["board"]["league"]["playoff_weight"] == 2.0
    # each player ESPN ranks carries what its snapshot prices him at; nobody else carries a price
    people = {p["player_id"]: p for p in body["board"]["people"]}
    assert people[WEMBY]["auction"] == 62.0 and people[WING]["auction"] == 40.0
    assert people[ROOKIE]["auction"] is None and "auction" not in people[GUARD]
    # the picks in pick order, with what the arithmetic reads and nothing else
    assert body["picks"] == [
        {"overall_pick": 1, "slot": 1, "by_me": True, "player_id": WEMBY, "espn_team_id": None, "bid": None},
        {"overall_pick": 2, "slot": 2, "by_me": False, "player_id": WING, "espn_team_id": 9, "bid": None},
        {"overall_pick": 3, "slot": 3, "by_me": False, "player_id": ROOKIE, "espn_team_id": None, "bid": None},
        {"overall_pick": 4, "slot": None, "by_me": False, "player_id": None, "espn_team_id": None, "bid": 3.0},
    ]
    # an ESPN league whose snapshot prices players grades on ESPN's board
    assert (body["draft_type"], body["grade_basis"]) == ("snake", "espn")


def test_the_board_only_carries_auction_values_when_the_recap_asks():
    body = board_engine.request_of(resolve_scoring(league()), frozenset(), frozenset(), facts(),
                                   BoardSession.of(room()))
    assert all("auction" not in person for person in body["people"])


def test_a_draft_held_in_season_is_priced_on_espns_list_of_that_day():
    scoring = resolve_scoring(league())
    found = facts(ranks=stored_ranks())         # read later on: the board itself is another day's
    body = engine.request_of(scoring, room(), found, picks())

    people = {p["player_id"]: p for p in body["board"]["people"]}
    # the day's rank and its price, together; the October snapshot's 2 and 62.0 are gone
    assert (people[WEMBY]["rank"], people[WEMBY]["auction"]) == (1, 65.0)
    # ranked that day and never in October
    assert (people[GUARD]["rank"], people[GUARD]["auction"]) == (4, None)
    # ranked in October and no longer that day
    assert (people[ROOKIE]["rank"], people[ROOKIE]["auction"]) == (None, None)
    assert body["grade_basis"] == "espn"

    meta = engine.response_of(scoring, room(), found, picks(), answer()).meta
    assert meta.espn_ranks_as_of == TODAY and meta.market_as_of == date(2026, 10, 31)
    assert (meta.grade_basis, meta.grade_basis_reason) == ("espn", "espn_league")


def test_a_day_whose_ranks_for_the_format_were_never_stored_keeps_the_snapshot():
    scoring = resolve_scoring(league(scoring_type="categories", category_win_mode="each_category",
                                     categories=nine_cat()))
    found = facts(ranks=stored_ranks())         # points ranks only
    espn, day = engine.espn_list(scoring, found)
    assert espn is found.market and day is None
    people = {p["player_id"]: p for p in engine.request_of(scoring, room(), found, picks())["board"]["people"]}
    assert people[WEMBY]["auction"] == 70.0


def test_a_category_room_is_priced_on_espns_roto_board():
    scoring = resolve_scoring(league(scoring_type="categories", category_win_mode="each_category",
                                     categories=nine_cat()))
    body = engine.request_of(scoring, room(), facts(), picks())

    people = {p["player_id"]: p for p in body["board"]["people"]}
    # roto's own value, the standard one where the snapshot stored no roto value
    assert people[WEMBY]["auction"] == 70.0 and people[WING]["auction"] == 40.0


def test_whose_board_grades_is_the_backends_rule():
    # a league that lives elsewhere keeps our board, unless the room follows an ESPN draft
    yahoo = resolve_scoring(league(provider="yahoo"))
    assert engine.request_of(yahoo, room(), facts(), picks())["grade_basis"] == "cv"
    assert engine.request_of(yahoo, room(espn_league_id=4242), facts(), picks())["grade_basis"] == "espn"
    # an auction the snapshot prices nobody in has nothing of ESPN's to grade on
    found = facts()
    for row in found.market.values():
        row["auction_value"] = row["roto_auction_value"] = None
    body = engine.request_of(resolve_scoring(league()), room(draft_type="auction"), found, picks())
    assert (body["draft_type"], body["grade_basis"]) == ("auction", "cv")


# ---- the answer --------------------------------------------------------------------------------


def test_the_answer_is_laid_out_as_the_recap():
    scoring = resolve_scoring(league())
    resp = engine.response_of(scoring, room(), facts(), picks(), answer())

    assert [r.overall_pick for r in resp.data] == [1, 2, 3, 4]
    wemby, wing, rookie, unresolved = resp.data
    # a player the pool values is named as the board names him, with the board's ESPN id
    assert (wemby.player_name, wemby.espn_player_id, wemby.team) == ("Victor Wembanyama", 501, "SAS")
    assert (wemby.round, wemby.slot, wemby.by_me, wemby.source) == (1, 1, True, "manual")
    assert (wemby.value, wemby.cv_rank, wemby.market_rank, wemby.adp) == (55.2, 1, 2, 1.8)
    assert (wemby.surplus_cv, wemby.surplus_market, wemby.surplus_espn) == (0, 0.8, 1)
    assert (wemby.market_value, wemby.market_value_over_slot, wemby.market_value_over_bid) == (62.0, 62.0, None)
    assert (wing.player_name, wing.espn_player_id, wing.value_over_slot) == ("Made-up Wing", 503, 0.0)
    # anyone else by the pick itself: a rookie nothing values keeps the name and id he was entered with
    assert (rookie.player_name, rookie.espn_player_id, rookie.value, rookie.team) == (
        "Rookie As Typed", 777, None, None)
    assert (rookie.market_rank, rookie.surplus_espn) == (1, -2)
    assert (unresolved.player_id, unresolved.player_name, unresolved.espn_player_id, unresolved.bid) == (
        None, "Somebody Unresolved", 4242, 3.0)
    assert unresolved.source == "espn_sync" and unresolved.slot is None

    assert [(s.slot, s.is_me, s.grade, s.position) for s in resp.seats] == [
        (1, True, "A", 1.0), (2, False, "D", 3.0), (3, False, "C", 2.0)]
    assert (resp.seats[1].espn_team_id, resp.seats[2].unscored, resp.seats[2].unpriced) == (9, 1, 1)
    assert [(s.slot, s.season_value, s.value_rank) for s in resp.standings] == [
        (1, 3588.0, 1.0), (2, 2606.5, 2.0), (3, 0.0, 3.0)]

    meta = resp.meta
    assert (meta.graded_by, meta.grade_basis, meta.grade_basis_reason) == (
        "market_value_over_slot", "espn", "espn_league")
    assert (meta.format, meta.value_kind, meta.market_rank_type, meta.standings_basis) == (
        "points", "fpts", "standard", "season_value")
    assert (meta.session_id, meta.status, meta.complete, meta.picks_made, meta.total_picks) == (
        7, "completed", True, 4, 4)
    assert (meta.unscored, meta.unattributed, meta.league_size, meta.rounds, meta.my_slot) == (2, 1, 4, 1, 1)
    assert (meta.draft_type, meta.projections_as_of, meta.market_as_of) == (
        "snake", date(2026, 10, 15), date(2026, 10, 31))
    assert resp.message == "4 picks graded across 3 seats; you drafted a A"


def test_a_category_recap_carries_its_categories_and_head_to_head():
    scoring = resolve_scoring(league(scoring_type="categories", category_win_mode="each_category",
                                     categories=nine_cat()))
    line = {"key": "blk", "label": "BLK", "z_sum": 2.1, "rank": 1.0, "roto_points": 3.0}
    found = answer(standings=[{
        "slot": slot, "categories": [line], "roto_points": 21.5, "roto_rank": 1.5, "season_value": None,
        "value_rank": None, "expected_wins": 5.25,
        "h2h": [{"opponent_slot": 2, "won": 6, "lost": 2, "tied": 1}],
    } for slot in (1, 2, 3)])
    resp = engine.response_of(scoring, room(status="active", rounds=13), facts(), picks(), found)

    only = resp.standings[0]
    assert [s.slot for s in resp.standings] == [1, 2, 3]
    assert (only.roto_points, only.roto_rank, only.expected_wins) == (21.5, 1.5, 5.25)
    assert (only.categories[0].key, only.categories[0].z_sum, only.categories[0].roto_points) == ("blk", 2.1, 3.0)
    assert (only.h2h[0].opponent_slot, only.h2h[0].won, only.h2h[0].lost, only.h2h[0].tied) == (2, 6, 2, 1)
    assert resp.meta.standings_basis == "z_sum" and resp.meta.market_rank_type == "roto"
    assert [c.key for c in resp.meta.categories][:2] == ["fg_pct", "ft_pct"]
    # four picks of fifty-two in a room still drafting
    assert (resp.meta.complete, resp.meta.total_picks) == (False, 52)


def _seats(*changed) -> list[dict]:
    """The answer's seats with some rewritten: (slot, fields) pairs; fields None drops the seat."""
    rewritten = dict(changed)
    return [dict(row, **(rewritten.get(row["slot"]) or {})) for row in answer()["seats"]
            if rewritten.get(row["slot"], {}) is not None]


@pytest.mark.parametrize("wrong", [
    {"seats": _seats((3, None))},                                         # a seat that picked left out
    {"seats": _seats() + [seat(4)]},                                      # a seat nobody picked from
    {"seats": _seats() + [seat(2)]},                                      # one seat twice
    {"seats": _seats((1, {"is_me": False}))},                             # my seat taken for somebody else's
    {"seats": _seats((2, {"is_me": True}))},                              # somebody else's taken for mine
    {"standings": [standing(1, 3588.0, 1.0), standing(2, 2606.5, 2.0)]},  # a seat with no standing
    {"standings": [standing(1, 3588.0, 1.0), standing(2, 2606.5, 2.0), standing(4, 0.0, 3.0)]},
])
def test_an_answer_that_seats_the_room_wrongly_is_never_laid_out(wrong):
    with pytest.raises(ValueError):
        engine.check(room(), picks(), answer(**wrong))


def test_with_no_slot_of_mine_my_seat_is_the_one_whose_picks_are_mine():
    # a room that never learned which seat is the user's: the picks say (pick 1, seat 1, is by me)
    resp = engine.response_of(resolve_scoring(league()), room(my_slot=None), facts(), picks(), answer())
    assert [s.slot for s in resp.seats if s.is_me] == [1]

    engine.check(room(my_slot=None), picks(), answer())
    with pytest.raises(ValueError):
        engine.check(room(my_slot=None), picks(), answer(seats=_seats((1, {"is_me": False}))))


def test_a_room_with_no_pick_says_so():
    found = answer(picks=[], seats=[], standings=[], unscored=0, unattributed=0)
    resp = engine.response_of(resolve_scoring(league()), room(status="active"), facts(), [], found)

    assert resp.data == [] and resp.message == "No picks recorded yet"
    assert resp.meta.complete is False


@pytest.mark.parametrize("wrong", [
    priced(9, WEMBY, value=55.2),       # another pick number
    priced(1, GUARD, value=31.5),       # another player
])
def test_an_answer_about_another_pick_is_never_laid_out(wrong):
    found = answer()
    found["picks"][0] = wrong
    with pytest.raises(ValueError):
        engine.check(room(), picks(), found)


# ---- the whole trip, and the Python behind it ---------------------------------------------------


@pytest.fixture
def service(monkeypatch):
    """The service set up, and the room's reads stubbed."""
    monkeypatch.setattr(settings, "features_token", SecretStr("t0ken"))
    monkeypatch.setattr(oc, "FEATURES_SERVER_ENDPOINT", "http://features.test:8080")

    async def run_db(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(db_base, "run_db", run_db)
    monkeypatch.setattr(engine, "fetch", lambda session_id, sport: (facts(), picks()))
    return monkeypatch


def recap(**fields):
    return run(DraftRecapService.get_recap(resolve_scoring(league()), room(**fields)))


def unavailable() -> None:
    """The recap ends in the error the app answers 503 with."""
    with pytest.raises(ServiceUnavailableError) as raised:
        recap()
    assert raised.value.error_code == "PRICING_UNAVAILABLE" and raised.value.status_code == 503


def test_the_recap_is_the_services_answer(service, measured):
    asked = features_standin.stand_in(service, {features.DRAFT_RECAP: answer()})
    with capture_logs() as logs:
        resp = recap()

    [(route, payload)] = asked
    assert route is features.DRAFT_RECAP
    assert [p["overall_pick"] for p in payload["picks"]] == [1, 2, 3, 4]
    assert [r.value for r in resp.data] == [55.2, 40.1, None, None]
    assert resp.meta.graded_by == "market_value_over_slot"
    events = [entry["event"] for entry in logs]
    assert "optimizer_answered" in events and "optimizer_answer_failed" not in events
    assert unanswered(measured) == []


@pytest.mark.parametrize("failure", [
    httpx.ConnectError("no route"),
    httpx.ReadTimeout("slow"),
    httpx.HTTPStatusError("503", request=httpx.Request("POST", "http://features.test/v1/draft/recap"),
                          response=httpx.Response(503, json={"error": "an in-season board needs the engine's state"})),
    httpx.HTTPStatusError("400", request=httpx.Request("POST", "http://features.test/v1/draft/recap"),
                          response=httpx.Response(400, json={"error": "no", "code": "DRAFT_BAD_REQUEST"})),
])
def test_a_recap_the_service_cant_work_out_is_an_error(service, failure, measured):
    """No route, a slow answer, an in-season board with no engine state, a request it refuses: none
    is worked out here."""
    features_standin.stand_in(service, {features.DRAFT_RECAP: failure})
    with capture_logs() as logs:
        unavailable()

    [failed] = [entry for entry in logs if entry["event"] == "optimizer_answer_failed"]
    assert failed["endpoint"] == "draft_recap" and failed["session_id"] == 7
    assert unanswered(measured) == [("draft_recap", "failed")]


@pytest.mark.parametrize("broken", [
    {"picks": None},                                        # not a recap at all
    {"picks": answer()["picks"][:3]},                       # a pick short
    {"picks": [priced(1, GUARD)] + answer()["picks"][1:]},   # a pick that is not the one sent
    {"seats": [{"slot": 1}]},                               # a seat without its fields
    {"standings": [{"slot": 1}]},                           # a standing without its parts
    {"graded_by": None},
    {"unscored": None},
])
def test_an_answer_that_cant_be_laid_out_is_an_error(service, broken, measured):
    features_standin.says(service, answer(**broken))
    with capture_logs() as logs:
        unavailable()

    assert "optimizer_answer_failed" in [entry["event"] for entry in logs]
    assert [(point["subject"], point["outcome"]) for point in measured] == [("draft_recap", "failed")]  # and no success before it


def test_a_slip_of_ours_in_the_layout_is_an_error_and_no_failure_of_the_service(service, measured):
    def slip(*args):
        raise KeyError("names")

    features_standin.stand_in(service, {features.DRAFT_RECAP: answer()})
    service.setattr(engine, "response_of", slip)
    with capture_logs() as logs:
        unavailable()

    assert [entry["error"] for entry in logs if entry["event"] == "optimizer_answer_failed"] == ["KeyError"]
    assert [(point["subject"], point["outcome"]) for point in measured] == [("draft_recap", "ok")]


def test_without_the_service_set_up_the_recap_is_an_error_and_nobody_is_asked(service):
    service.setattr(settings, "features_token", None)
    features_standin.stand_in(service, {})

    with capture_logs() as logs:
        unavailable()

    [failed] = [entry for entry in logs if entry["event"] == "optimizer_answer_failed"]
    assert failed["endpoint"] == "draft_recap" and "isn't set up" in failed["detail"]
