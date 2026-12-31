"""Moves tested against the league (services/numbers/league_moves.py and its service): what the move
tester and the trade finder ask the features service, and the reads, refusals and notes around its
answers (the move made on the rosters, the league projected with and without it and the trade
search are the service's own since Rust plan step 7c)."""

import asyncio
from datetime import date, timedelta

import httpx
import pytest
from typestry import features

from cv_core.errors import BadRequestError
from schemas.common import FantasyProvider, LeagueInfo
from schemas.league_moves import LeagueMoveTestData, LeagueTradesData
from services.numbers import league_moves as lm
from services.numbers import league_moves_service as lms
from services.numbers import league_projection as lp
from services.numbers import league_projection_service as lps
from tests.features_standin import serve, whole

pytestmark = pytest.mark.unit

MON = date(2026, 11, 23)
WEEK1 = MON - timedelta(7)
ALL = frozenset({"ATL", "BOS", "CHI", "DEN"})
WEEKS = [lp.DatedWeek(n, WEEK1 + timedelta(7 * (n - 1)), (ALL,) * 7) for n in range(1, 5)]


PER_GAME = {}                                    # each player's points a game, by ESPN id


def player(espn_id, name, team, value, slots=("UT",), slot="BE"):
    PER_GAME[espn_id] = value
    return lp.ProjPlayer(name=name, team=team, slots=frozenset(slots), espn_id=espn_id, slot=slot,
                         player_id=1000 + espn_id)


def league(rosters, slots, **over):
    """Four teams, three regular-season matchups (the second under way on Monday of week 2),
    two make the one-week final."""
    ids = [r.league_team_id for r in rosters]
    standings = tuple(lp.Standing(t, r.team_name, i + 1, 1, 0, 0, 100.0, 90.0)
                      for i, (t, r) in enumerate(zip(ids, rosters)))
    schedule = (
        lp.Pairing(1, ids[0], ids[1], 100.0, 90.0, "home"), lp.Pairing(1, ids[2], ids[3], 100.0, 90.0, "home"),
        lp.Pairing(2, ids[0], ids[2], 0.0, 0.0), lp.Pairing(2, ids[1], ids[3], 0.0, 0.0),
        lp.Pairing(3, ids[0], ids[3]), lp.Pairing(3, ids[1], ids[2]),
    )
    data = dict(rosters=tuple(rosters), standings=standings, schedule=schedule, periods={},
                current_matchup=2, regular_season_matchups=3, playoff_teams=2, roster_slots=slots, mine=ids[0])
    data.update(over)
    return lp.League(**data)


# a C seat and a PG seat: Atlas has a centre too many, Bricks a point guard
FIT_SLOTS = {"PG": 1, "C": 1, "BE": 1}
C1 = player(11, "Centre One", "ATL", 30, ("C",), "C")
C2 = player(12, "Centre Two", "BOS", 25, ("C",))
PG1 = player(13, "Guard One", "CHI", 10, ("PG",), "PG")
PG2 = player(21, "Guard Two", "DEN", 28, ("PG",), "PG")
PG3 = player(22, "Guard Three", "ATL", 22, ("PG",))
C3 = player(23, "Centre Three", "BOS", 12, ("C",), "C")
FIT = [
    lp.Roster(1, "Atlas", (C1, C2, PG1)),
    lp.Roster(2, "Bricks", (PG2, PG3, C3)),
    lp.Roster(3, "Cookers", (player(31, "Cook A", "ATL", 15, ("C",), "C"), player(32, "Cook B", "BOS", 15, ("PG",), "PG"),
                             player(33, "Cook C", "CHI", 2, ("PG",)))),
    lp.Roster(4, "Dunkers", (player(41, "Dunk A", "DEN", 14, ("C",), "C"), player(42, "Dunk B", "ATL", 14, ("PG",), "PG"),
                             player(43, "Dunk C", "BOS", 1, ("C",)))),
]
FAS = [player(91, "Free Big", "CHI", 9, ("C",), None), player(92, "Free Small", "DEN", 4, ("PG",), None)]


def fit_league(**over):
    return league(FIT, FIT_SLOTS, **over)


# ------------------------------- the service ------------------------------- #


def _league_info(provider=FantasyProvider.ESPN):
    return LeagueInfo(provider=provider, league_id=1, team_name="Atlas", year=2026)


def _read(lg, snapshot=None):
    return lps.LeagueRead(payload={"settings": {"name": "Test League"}}, league=lg, weeks=list(WEEKS),
                          snapshot=snapshot, entries=[], seed=7, today=MON, tiebreaker=None, divisions=1)


def _patch(monkeypatch, lg, fas, loaded=True, protected=frozenset(), answer=None):
    """`protected` an exception: the protections read fails with it. `answer`: the features
    service's (a function of the body, or an exception the call raises); every ask lands in the list
    returned."""
    from services.numbers import fantasy_client
    from services.moves import roster_protection

    async def read(info, today, league_now):
        return _read(lg), list(fas), loaded

    async def ids(team_id):
        if isinstance(protected, Exception):
            raise protected
        return protected

    async def direct(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def service(body):
        if isinstance(answer, Exception):
            raise answer
        return answer(body)

    monkeypatch.setattr(lms, "_read", read)
    monkeypatch.setattr(lps, "run_db", direct)
    monkeypatch.setattr(fantasy_client, "league_weights", lambda info: {"pts": 1.0, "reb": 1.2})
    monkeypatch.setattr(roster_protection, "ids", ids)
    return serve(monkeypatch, {features.LEAGUE_MOVE: service, features.LEAGUE_TRADES: service})


def refused(code, message):
    """The service's 422: a move the league can't take, with the league's own code."""
    response = httpx.Response(422, json={"code": code, "error": message},
                              request=httpx.Request("POST", "http://features.test:8080/v1/league/move"))
    return httpx.HTTPStatusError("422", request=response.request, response=response)


ENGINE = {"version": 1765267200000, "as_of": "2026-11-23", "built_at": "2026-11-23T10:00:21"}


def _player(p):
    return {"name": p.name, "espn_id": p.espn_id, "player_id": p.player_id, "nba_team": p.team,
            "per_game": PER_GAME[p.espn_id], "season_value": 20 * PER_GAME[p.espn_id]}


def _side(tid, name):
    numbers = {"regular_season_week": 100.0, "regular_season_rank": 2, "projected_wins": 2.0, "playoff_odds": 0.5}
    return {"league_team_id": tid, "team_name": name, "before": numbers, "after": numbers,
            "change": {"regular_season_week": 0.0}}


def tested(body):
    """The service's tested trade: Atlas gives Centre Two and Guard One for Guard Two; Bricks, a
    player over, drops Centre Three; Atlas is left a spot open."""
    return whole(features.MoveTest, {
        "from_day": "2026-11-24", "simulations": 500,
        "move": {"partner_league_team_id": 2, "partner_name": "Bricks", "give": [_player(C2), _player(PG1)],
                 "get": [_player(PG2)], "partner_drops": [_player(C3)], "open_spots": 1},
        "you": _side(1, "Atlas"), "partner": _side(2, "Bricks"), "engine": ENGINE, "ms": 2.0})


def searched(body, *, trades=None, moves=()):
    return whole(features.FoundTrades, {
        "from_day": "2026-11-24", "start": "2026-11-24", "end": "2026-12-13", "days": 20,
        "trades": trades if trades is not None else [
            {"kind": "1-for-1", "partner_league_team_id": 2, "partner_name": "Bricks", "give": [_player(C2)],
             "get": [_player(PG3)], "you_gain": 30.0, "them_gain": 12.0, "you_gain_week": 10.0,
             "them_gain_week": 4.0}],
        "free_agent_moves": list(moves), "tried": 9, "valued": 9, "both_gain": 1, "complete": True,
        "lineups_valued": 40, "engine": ENGINE, "ms": 3.0})


def test_the_service_tests_a_move_and_says_what_the_partner_was_made_to_do(monkeypatch):
    asked = _patch(monkeypatch, fit_league(), FAS, answer=tested)
    out = asyncio.run(lms.move_test(_league_info(), lm.Move(give=(12, 13), get=(21,), partner=2), today=MON,
                                    runs=500))
    data = LeagueMoveTestData.model_validate(out)
    assert data.league_name == "Test League" and data.partner.team_name == "Bricks"
    assert data.projection_as_of == "2026-11-23"
    assert data.move.partner_drops[0].name == "Centre Three" and data.move.open_spots == 1
    joined = " ".join(data.notes)
    assert "counts from Tue Nov 24" in joined and "drops Centre Three" in joined and "1 open roster spot" in joined
    [(route, body)] = asked
    assert (route, body["league"]["seed"], body["league"]["runs"]) == (features.LEAGUE_MOVE, 7, 500)
    assert body["move"] == {"give": [12, 13], "get": [21], "add": [], "drop": [], "partner": 2}
    assert [p["name"] for p in body["league"]["free_agents"]] == ["Free Big", "Free Small"]


def test_the_service_refuses_a_bad_move_with_the_league_s_code(monkeypatch):
    # The service refuses a move the league can't take with its own code (fantasy_client: a 422)
    _patch(monkeypatch, fit_league(), FAS,
           answer=refused("LEAGUE_MOVE_ROSTER_FULL", "Atlas has no open roster spot"))
    with pytest.raises(BadRequestError) as e:
        asyncio.run(lms.move_test(_league_info(), lm.Move(add=(91,)), today=MON, runs=100))
    assert e.value.error_code == "LEAGUE_MOVE_ROSTER_FULL"


def test_a_move_the_engine_can_t_price_is_an_error(monkeypatch):
    from cv_core.errors import ServiceUnavailableError

    _patch(monkeypatch, fit_league(), FAS, answer=httpx.ConnectError("refused"))
    with pytest.raises(ServiceUnavailableError):
        asyncio.run(lms.move_test(_league_info(), lm.Move(drop=(13,)), today=MON, runs=100))
    with pytest.raises(ServiceUnavailableError):
        asyncio.run(lms.find_trades(7, _league_info(), today=MON))


def test_the_service_finds_trades_over_the_rest_of_the_season_by_default(monkeypatch):
    asked = _patch(monkeypatch, fit_league(), FAS, protected=frozenset({11}), answer=searched)
    out = asyncio.run(lms.find_trades(7, _league_info(), today=MON))
    data = LeagueTradesData.model_validate(out)
    assert (data.window.key, data.window.first_matchup, data.window.last_matchup) == ("rest_of_season", 2, 4)
    assert data.window.playoffs and data.protected == ["Centre One"]
    assert [t.get[0].name for t in data.trades] == ["Guard Three"]
    assert any("protected players aren't offered: Centre One" in n for n in data.notes)
    [(route, body)] = asked
    assert route is features.LEAGUE_TRADES and body["window"] == {"first": 2, "last": 4}
    assert body["search"] == {"protected": [11], "partner": None, "valued": lms.TRADES_VALUED}


def test_protections_that_can_t_be_read_are_said_not_passed_off_as_none(monkeypatch):
    asked = _patch(monkeypatch, fit_league(), FAS, protected=RuntimeError("database down"), answer=searched)
    data = LeagueTradesData.model_validate(asyncio.run(lms.find_trades(7, _league_info(), today=MON)))
    assert data.protections_read is False and data.protected == []
    assert any("protected players couldn't be read" in n for n in data.notes)
    assert asked[0][1]["search"]["protected"] == []
    _patch(monkeypatch, fit_league(), FAS, answer=searched)
    data = LeagueTradesData.model_validate(asyncio.run(lms.find_trades(7, _league_info(), today=MON)))
    assert data.protections_read is True and not any("couldn't be read" in n for n in data.notes)


def test_the_service_says_your_free_agent_move_comes_before_any_trade(monkeypatch):
    fill = {"add": _player(player(95, "Fill", "CHI", 12)), "drop": _player(player(55, "Spare", "CHI", 2)),
            "gain": 189.0, "gain_week": 63.0}
    _patch(monkeypatch, fit_league(), FAS,
           answer=lambda body: searched(body, trades=[], moves=[fill]))
    data = LeagueTradesData.model_validate(asyncio.run(lms.find_trades(7, _league_info(), today=MON)))
    assert data.free_agent_moves[0].add.name == "Fill" and data.free_agent_moves[0].drop.name == "Spare"
    assert any(n.startswith("Before any trade, your best free-agent move: add Fill for Spare, worth +63.0 a week")
               for n in data.notes)


def test_notes_put_weeks_in_order_and_end_on_one_full_stop():
    notes = lms._common_notes(_read(fit_league()), "2026-11-24", [8, 7, 12])
    assert "weeks 7, 8 and 12 that" in notes[1]
    assert lms._sentence("Not offered: Sam Hale Jr.") == "Not offered: Sam Hale Jr."
    assert lms._sentence("Not offered: Sam Hale") == "Not offered: Sam Hale."


def test_the_service_refuses_a_window_or_a_partner_outside_the_league_with_its_code(monkeypatch):
    asked = _patch(monkeypatch, fit_league(), FAS, answer=searched)
    with pytest.raises(BadRequestError) as e:
        asyncio.run(lms.find_trades(7, _league_info(), first_matchup=1, last_matchup=1, today=MON))
    assert e.value.error_code == "LEAGUE_VALUES_WINDOW_OVER"
    with pytest.raises(BadRequestError) as e:
        asyncio.run(lms.find_trades(7, _league_info(), partner=9, today=MON))
    assert e.value.error_code.startswith("LEAGUE_MOVE_") and asked == []


def test_a_yahoo_team_is_told_moves_are_espn_only():
    with pytest.raises(BadRequestError):
        asyncio.run(lms.move_test(_league_info(FantasyProvider.YAHOO), lm.Move(drop=(1,))))
