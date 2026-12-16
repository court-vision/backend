"""
services.matchup_whatif: the matchup's what-if and win chance priced by the features service on the
engine's prices (Rust plan step 4c). Since step 7c a what-if the service can't answer is an error
(PRICING_UNAVAILABLE); the matchup with no moves still leaves the guess from the read's own numbers.

The matchup goes as the service takes it: the scores so far, both rosters with each player's game
days left off our calendar, his stored average and whether he counts, the moves' adds once each and
the moves in day order. The answer comes back as both finals, each move's games and points, and the
win chance before and after. An answer that doesn't read back or no service at all is an error, a
refusal (422 with the league's code) a bad request. A category league (step 7b) also sends its categories, each side's totals so far
and each player's stored line, and reads back each category's totals and the records.
"""

import asyncio
from collections import deque
from datetime import date
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr
from structlog.testing import capture_logs

from core.settings import settings
from schemas.common import FantasyProvider
from services import fantasy_client as fc
from services import matchup_whatif as mw
from services import optimizer_client as oc
from services import optimizer_shadows
from cv_core.errors import BadRequestError, ServiceUnavailableError
from services.matchup_projection import Move, SidePlayer
from services.scoring.models import StatLine

pytestmark = pytest.mark.unit

START = date(2026, 12, 14)          # a Monday
TODAY = date(2026, 12, 15)          # day 1
ENGINE = {"version": 1765267200000, "as_of": "2026-12-15", "built_at": "2026-12-15T08:00:20", "stored_run": "abc"}
WEEK = {"matchup_number": 9, "start_date": START, "end_date": date(2026, 12, 20), "current_day_index": 1,
        "games": {"SAS": {"1": True, "3": True, "5": True}, "DEN": {"2": True, "4": True}, "BOS": {"1": True, "4": True}}}

WEMBY = SidePlayer(1641705, "Victor Wembanyama", "SAS", 52.0, (1, 3, 5))
GUARD = SidePlayer(202, "Guard", "DEN", 20.0, (2, 4))
HURT = SidePlayer(203, "Hurt", "BOS", 30.0, (1, 4), counts=False)
RIVAL = SidePlayer(301, "Rival", "BOS", 35.0, (1, 4))
ADD = SidePlayer(401, "Streamer", "BOS", 18.0, (1, 4))


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def service(monkeypatch):
    """The service set up, an empty dashboard queue, and the league's scoring read without a database."""
    monkeypatch.setattr(settings, "features_token", SecretStr("t0ken"))
    monkeypatch.setattr(oc, "FEATURES_SERVER_ENDPOINT", "http://features.test:8080")
    monkeypatch.setattr(optimizer_shadows, "_rows", deque())
    monkeypatch.setattr(fc, "board_scoring", lambda info, team_id=None: {"weights": {"pts": 1.0, "reb": 1.2}})

    async def run_db(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(mw, "run_db", run_db)
    monkeypatch.setattr(mw, "_paused_until", 0.0)
    return monkeypatch


MOVES = [Move(2, ADD, 202)]


def ask(moves=MOVES):
    return run(mw.what_if(SimpleNamespace(), 23, start=START, today=TODAY, last_day=6, current=(100.0, 90.0),
                          you=[WEMBY, GUARD, HURT], opponent=[RIVAL], moves=moves, caller="test"))


def unavailable():
    return pytest.raises(ServiceUnavailableError, match="pricing engine couldn't answer")


class Sent(Exception):
    """The fake service heard the ask (`hearing`)."""


def hearing(sent):
    def answer(kind, body, context, check=None, on_failure=None):
        sent.update(kind=kind, body=body, context=context)
        raise Sent
    return answer


def rust_answer(*, moves=None, chance=(0.97, 0.98), players=5, priced=4, engine=ENGINE, you=(281.4, 297.9)):
    moves = moves if moves is not None else [
        {"day": 2, "add": 401, "add_games": 1, "add_points": 17.2, "drop": 202, "drop_games": 2, "drop_points": 37.5}]
    return {"you": {"before": you[0], "after": you[1]}, "opponent": 158.3,
            "win_chance": {"before": chance[0], "after": chance[1]}, "moves": moves, "priced": priced,
            "players": players, "engine": engine, "ms": 0.2}


def _status(code, error_code="MATCHUP_BAD_REQUEST"):
    request = httpx.Request("POST", "http://features.test:8080/v1/matchup/whatif")
    return httpx.HTTPStatusError(str(code), request=request,
                                 response=httpx.Response(code, json={"error": "no", "code": error_code},
                                                         request=request))


# ---- the what-if --------------------------------------------------------------------------------


def test_without_the_service_the_what_if_is_an_error(monkeypatch):
    monkeypatch.setattr(settings, "features_token", None)
    monkeypatch.setattr(fc, "board_scoring", lambda info, team_id=None: {"weights": {"pts": 1.0}})

    async def run_db(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(mw, "run_db", run_db)
    monkeypatch.setattr(mw, "_paused_until", 0.0)
    with capture_logs() as logs, unavailable():
        ask()
    assert [e["endpoint"] for e in logs if e["event"] == "optimizer_answer_failed"] == ["matchup_whatif"]


def test_the_what_if_goes_as_the_service_takes_it(service):
    sent = {}
    service.setattr(fc, "answer", hearing(sent))
    # a stream: the add comes in on day 2 for the guard and goes out again on day 4 for Wemby's spot
    with pytest.raises(Sent):
        ask([Move(2, ADD, 202), Move(4, None, 401)])
    assert sent["kind"] == "matchup_whatif"
    assert sent["context"] == {"team_id": 23, "caller": "test", "moves": 2}
    body = sent["body"]
    assert (body["start"], body["today"], body["last_day"], body["current"]) == ("2026-12-14", "2026-12-15", 6, [100.0, 90.0])
    assert body["weights"] == {"pts": 1.0, "reb": 1.2}
    assert body["you"][0] == {"player_id": 1641705, "name": "Victor Wembanyama", "value": 52.0, "game_days": [1, 3, 5],
                              "counts": True}
    assert body["you"][2]["counts"] is False and [p["player_id"] for p in body["opponent"]] == [301]
    assert [p["player_id"] for p in body["adds"]] == [401]          # once, though two moves name him
    assert body["moves"] == [{"day": 2, "add": 401, "drop": 202}, {"day": 4, "add": None, "drop": 401}]


def test_the_service_s_figures_are_the_what_if(service):
    service.setattr(oc, "post", lambda path, payload, timeout: rust_answer())
    found = ask()
    assert (found.before, found.after, found.opponent) == (281.4, 297.9, 158.3)
    assert (found.chance_before, found.chance_after) == (0.97, 0.98)
    assert found.moves == (mw.Applied(2, 401, 1, 17.2, 202, 2, 37.5),)
    assert (found.priced, found.players, found.as_of) == (4, 5, date(2026, 12, 15))


CATS = {"weights": {}, "categories": [
    {"key": "pts", "higher_is_better": True, "numerator": None, "denominator": None},
    {"key": "fg_pct", "higher_is_better": True, "numerator": "fgm", "denominator": "fga"},
    {"key": "tov", "higher_is_better": False, "numerator": None, "denominator": None}]}
BASE = [{"totals": {"pts": 210.0, "fg_pct": 0.48, "tov": 22.0}, "raw": {"fgm": 80.0, "fga": 166.0}},
        {"totals": {"pts": 190.0, "fg_pct": 0.45, "tov": 18.0}, "raw": {"fgm": 70.0, "fga": 155.0}}]
WEMBY_LINE = StatLine(pts=24.5, reb=11.0, blk=3.5, fgm=9.0, fga=18.0, tov=3.0, dd=0.6, gp=20.0)


def ask_categories(base=BASE, **kw):
    you = [SidePlayer(1641705, "Victor Wembanyama", "SAS", 7.5, (1, 3, 5), line=WEMBY_LINE), GUARD, HURT]
    return run(mw.what_if(SimpleNamespace(), 23, start=START, today=TODAY, last_day=6, current=(1.0, 2.0),
                          you=you, opponent=[RIVAL], moves=MOVES, caller="test", base=base, **kw))


def test_the_caller_s_scoring_is_the_one_asked_with(service):
    # The caller's own words are under this scoring: the team's isn't read again
    service.setattr(fc, "board_scoring", lambda info, team_id=None: pytest.fail("read again"))
    sent = {}
    service.setattr(fc, "answer", hearing(sent))
    with pytest.raises(Sent):
        ask_categories(scoring=CATS)
    assert sent["body"]["categories"] == CATS["categories"]


def category_figures(rows=None, before=(1, 2, 0), after=(2, 1, 0)):
    rows = rows if rows is not None else [
        {"key": "pts", "you_before": 330.5, "you_after": 351.0, "opponent": 340.0},
        {"key": "fg_pct", "you_before": 0.4811, "you_after": 0.4852, "opponent": 0.4602},
        {"key": "tov", "you_before": 40.0, "you_after": 42.5, "opponent": 31.0}]
    record = lambda r: {"wins": r[0], "losses": r[1], "ties": r[2]}  # noqa: E731
    return {"rows": rows, "before": record(before), "after": record(after)}


def test_a_category_what_if_goes_with_its_totals_and_lines(service):
    service.setattr(fc, "board_scoring", lambda info, team_id=None: CATS)
    sent = {}
    service.setattr(fc, "answer", hearing(sent))
    with pytest.raises(Sent):
        ask_categories()
    body = sent["body"]
    assert body["weights"] == {} and body["categories"] == CATS["categories"] and body["base"] == BASE
    # each player's stored line a game, every stat it carries but the games played
    assert body["you"][0]["line"] == {"pts": 24.5, "reb": 11.0, "blk": 3.5, "fgm": 9.0, "fga": 18.0, "tov": 3.0,
                                      "dd": 0.6}
    assert body["you"][1]["line"] is None and body["adds"][0]["line"] is None


def test_the_service_s_category_figures_are_the_what_if(service):
    service.setattr(fc, "board_scoring", lambda info, team_id=None: CATS)
    service.setattr(oc, "post", lambda path, payload, timeout: {
        **rust_answer(chance=(0.41, 0.63)), "categories": category_figures()})
    found = ask_categories()
    assert found.categories.rows[1] == mw.CategoryRow("fg_pct", 0.4811, 0.4852, 0.4602)
    assert (found.categories.before, found.categories.after) == (mw.Record(1, 2, 0), mw.Record(2, 1, 0))
    assert (found.chance_before, found.chance_after) == (0.41, 0.63)


def test_a_category_what_if_without_its_totals_so_far_is_an_error(service):
    service.setattr(fc, "board_scoring", lambda info, team_id=None: CATS)
    service.setattr(fc, "answer", lambda *a, **k: pytest.fail("asked"))
    with unavailable():
        ask_categories(base=None)
    assert [(r["endpoint"], r["outcome"]) for r in optimizer_shadows._take(10)] == [("matchup_whatif", "failed")]


@pytest.mark.parametrize("figures", [
    None,                                                                         # no category figures
    category_figures(rows=category_figures()["rows"][::-1]),                      # out of order
    category_figures(rows=category_figures()["rows"][:2]),                        # one missing
    category_figures(before=(1, 1, 0)),                                           # a record short
    category_figures(rows=[{"key": "pts", "you_before": float("nan"), "you_after": 1.0, "opponent": 1.0},
                           *category_figures()["rows"][1:]]),                     # not a number
])
def test_category_figures_the_backend_can_t_use_are_an_error(service, figures):
    service.setattr(fc, "board_scoring", lambda info, team_id=None: CATS)
    service.setattr(oc, "post", lambda path, payload, timeout: {**rust_answer(), "categories": figures})
    with capture_logs() as logs, unavailable():
        ask_categories()
    assert [e["endpoint"] for e in logs if e["event"] == "optimizer_answer_failed"] == ["matchup_whatif"]


@pytest.mark.parametrize("failure", [
    _status(400),
    httpx.ConnectError("refused"),
    rust_answer(engine=None),                                                     # no engine state
    rust_answer(moves=[]),                                                        # a move missing
    rust_answer(moves=[{"day": 3, "add": 401, "add_games": 1, "add_points": 17.2, "drop": 202, "drop_games": 2,
                        "drop_points": 37.5}]),                                   # on another day
    rust_answer(moves=[{"day": 2, "add": 401, "add_games": -1, "add_points": 17.2, "drop": 202, "drop_games": 2,
                        "drop_points": 37.5}]),                                   # games below none
    rust_answer(chance=(1.2, 0.9)),                                               # not a chance
    rust_answer(you=(float("nan"), 297.9)),                                       # not a number
    rust_answer(players=4),                                                       # other players than sent
    rust_answer(priced=6),                                                        # more priced than sent
])
def test_a_what_if_the_backend_can_t_use_is_an_error(service, failure):
    def post(path, payload, timeout):
        assert path == "/v1/matchup/whatif"
        if isinstance(failure, Exception):
            raise failure
        return failure

    service.setattr(oc, "post", post)
    with capture_logs() as logs, unavailable():
        ask()
    assert [e["endpoint"] for e in logs if e["event"] == "optimizer_answer_failed"] == ["matchup_whatif"]
    assert [(r["endpoint"], r["outcome"]) for r in optimizer_shadows._take(10)] == [("matchup_whatif", "failed")]


def test_a_coded_refusal_is_a_bad_request_with_the_league_s_code(service):
    service.setattr(oc, "post", lambda path, payload, timeout: (_ for _ in ()).throw(_status(422, "MATCHUP_REFUSED")))
    with capture_logs() as logs, pytest.raises(BadRequestError) as refused:
        ask()
    assert refused.value.error_code == "MATCHUP_REFUSED"
    assert not [e for e in logs if e["event"] == "optimizer_answer_failed"]


def test_a_timeout_pauses_the_asks_for_a_minute(service):
    calls = []

    def post(path, payload, timeout):
        calls.append(path)
        raise httpx.ReadTimeout("slow")

    service.setattr(oc, "post", post)
    with capture_logs() as logs:
        for _ in range(2):
            with unavailable():
                ask()
    assert calls == ["/v1/matchup/whatif"]
    assert mw._paused_until > 0
    # the one turned away unasked is recorded like the timeout
    assert [e["error"] for e in logs if e["event"] == "optimizer_answer_failed"] == ["ReadTimeout", "Paused"]
    failed = [(r["endpoint"], r["outcome"], r["error"]) for r in optimizer_shadows._take(10)]
    assert failed == [("matchup_whatif", "failed", "ReadTimeout"), ("matchup_whatif", "failed", "Paused")]


# ---- the matchup with no moves (get_matchup, Home) ----------------------------------------------


def _player(nba_id, team, value, slot="PG", *, injured=False, live=None, name=None):
    return SimpleNamespace(nba_player_id=nba_id, name=name or f"P{nba_id}", team=team, avg_points=value,
                           lineup_slot=slot, injured=injured, live=live)


def _read(*, fmt="points", start="2026-12-14", end="2026-12-20", game_date=None, live_rows=False, theirs_status=1):
    tonight = SimpleNamespace(game_status=3) if live_rows else None
    yours = [_player(1641705, "SAS", 52.0, live=tonight, name="Victor Wembanyama"), _player(202, "DEN", 20.0),
             _player(203, "BOS", 30.0, "IR")]
    theirs = [_player(301, "BOS", 35.0, live=SimpleNamespace(game_status=theirs_status) if live_rows else None)]
    side = lambda score, proj, roster: SimpleNamespace(current_score=score, projected_score=proj,  # noqa: E731
                                                       roster=roster)
    return SimpleNamespace(scoring_format=fmt, matchup_period_start=start, matchup_period_end=end,
                           your_team=side(140.0, 336.0, yours), opponent_team=side(90.0, 160.0, theirs),
                           game_date=game_date)


ESPN = SimpleNamespace(provider=FantasyProvider.ESPN)


def projection(md, **kw):
    return run(mw.projection(md, ESPN, 23, caller="test", week=WEEK, today=TODAY, **kw))


def test_a_matchup_with_no_moves_is_priced_both_sides(service):
    sent = {}

    def post(path, payload, timeout):
        sent.update(payload)
        return rust_answer(moves=[], players=4, priced=3, chance=(0.93, 0.93), you=(320.5, 320.5))

    service.setattr(oc, "post", post)
    with capture_logs() as logs:
        found = projection(_read())
    assert (found.chance_before, found.before, found.opponent) == (0.93, 320.5, 158.3)
    assert sent["moves"] == [] and sent["adds"] == [] and sent["current"] == [140.0, 90.0]
    assert [p["game_days"] for p in sent["you"]] == [[1, 3, 5], [2, 4], [1, 4]]
    assert [p["counts"] for p in sent["you"]] == [True, True, False]          # IR doesn't count
    (read,) = [e for e in logs if e["event"] == "matchup_chance"]
    assert read["chance"] == 0.93 and read["live"] is False and read["underway"] == 0
    assert all("tonight_left" not in p for p in (*sent["you"], *sent["opponent"]))


def test_a_live_score_counts_tonight_once(service):
    """The live score already has tonight's box scores in it: a player whose game is final doesn't
    count tonight's game again; one whose game hasn't started does."""
    sent = {}
    service.setattr(oc, "post", lambda path, payload, timeout: sent.update(payload) or rust_answer(
        moves=[], players=4, priced=3))
    projection(_read(game_date="2026-12-15", live_rows=True), live=True)
    assert sent["you"][0]["game_days"] == [3, 5] and sent["opponent"][0]["game_days"] == [1, 4]
    # box scores of another day than today: nothing to take out
    projection(_read(game_date="2026-12-14", live_rows=True), live=True)
    assert sent["you"][0]["game_days"] == [1, 3, 5]


def test_a_live_score_with_a_game_in_progress_counts_what_is_left_of_it(service):
    """Part of a game in progress is in the live score: tonight counts for the share of it still to
    play, off the box score's period and clock."""
    sent = {}
    service.setattr(oc, "post", lambda path, payload, timeout: sent.update(payload) or rust_answer(
        moves=[], players=4, priced=3, chance=(0.61, 0.61)))
    md = _read(game_date="2026-12-15", live_rows=True, theirs_status=2)
    md.opponent_team.roster[0].live.period, md.opponent_team.roster[0].live.game_clock = 3, "PT06M00.00S"
    with capture_logs() as logs:
        found = projection(md, live=True)
    assert found.chance_before == 0.61
    # a quarter and a half left of 48 minutes: 18 of 48
    assert sent["opponent"][0]["game_days"] == [1, 4] and sent["opponent"][0]["tonight_left"] == 0.375
    assert "tonight_left" not in sent["you"][0]                     # his game is final: not tonight again
    (read,) = [e for e in logs if e["event"] == "matchup_chance"]
    assert read["underway"] == 1 and read["live"] is True
    # the same read off the live score counts tonight whole: nothing of it is in the score
    projection(md)
    assert "tonight_left" not in sent["opponent"][0]


def test_the_share_left_of_a_game_in_progress_is_read_off_its_clock():
    box = lambda period, clock: SimpleNamespace(period=period, game_clock=clock)  # noqa: E731
    assert mw.share_left(box(1, "PT12M00.00S")) == 1.0
    assert mw.share_left(box(4, "PT00M00.00S")) == 0.0
    assert mw.share_left(box(2, "PT00M00.00S")) == 0.5
    assert mw.share_left(box(5, "PT03M00.00S")) == 0.0625           # overtime: only the minutes on its clock
    assert mw.share_left(box(None, None)) == 0.5                    # an unreadable clock: half
    # what goes out is clamped and rounded
    player = mw.SidePlayer(1, "Victor Wembanyama", "SAS", 52.0, (2,), True, None, 1 / 3)
    assert mw._side(player)["tonight_left"] == 0.3333


def test_a_live_score_missing_a_day_keeps_the_guess(service):
    """A stale live baseline is knowably short: those games are in neither the score nor the request."""
    service.setattr(fc, "answer", lambda *a, **k: pytest.fail("asked"))
    md = _read(game_date="2026-12-15", live_rows=True)
    md.baseline_stale_days = 1
    assert projection(md, live=True) is None


def test_a_matchup_the_calendar_doesn_t_hold_or_scored_another_way_asks_nothing(service):
    service.setattr(fc, "answer", lambda *a, **k: pytest.fail("asked"))
    assert projection(_read(start="2026-12-07", end="2026-12-13")) is None
    assert projection(_read(fmt="categories")) is None            # a category read, the team on points
    service.setattr(fc, "board_scoring", lambda info, team_id=None: CATS)
    assert projection(_read()) is None                             # a points read, the team on categories
    assert projection(_read(fmt="categories")) is None             # a category read without its totals
    assert projection(None) is None


def _category_read():
    md = _read(fmt="categories")
    for side, base in zip((md.your_team, md.opponent_team), BASE):
        side.categories = SimpleNamespace(totals=base["totals"], raw=base["raw"])
    md.projected_category_comparison = None
    md.category_comparison = None
    return md


def test_a_category_matchup_with_no_moves_is_priced_both_sides(service):
    service.setattr(fc, "board_scoring", lambda info, team_id=None: CATS)
    sent = {}

    def post(path, payload, timeout):
        sent.update(payload)
        return {**rust_answer(moves=[], players=4, priced=3, chance=(0.58, 0.58)),
                "categories": category_figures(after=(1, 2, 0))}

    service.setattr(oc, "post", post)
    with capture_logs() as logs:
        found = projection(_category_read())
    assert found.chance_before == 0.58 and found.categories.before == mw.Record(1, 2, 0)
    assert sent["categories"] == CATS["categories"] and sent["base"] == BASE and sent["moves"] == []
    (read,) = [e for e in logs if e["event"] == "matchup_chance"]
    assert read["chance"] == 0.58


def test_a_matchup_with_nothing_to_guess_from_or_a_failure_is_none(service):
    service.setattr(oc, "post", lambda path, payload, timeout: rust_answer(moves=[], players=4, chance=(None, None)))
    assert projection(_read()) is None
    service.setattr(fc, "board_scoring", lambda info, team_id=None: 1 / 0)
    assert projection(_read()) is None                                       # a failed read never raises
