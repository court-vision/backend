"""
services.dime.fantasy: the agent's what-if projection and stream planner tools over
stubbed reads. The figures are the features service's (the what-if and the stream
planner run there, and its own suites test them); here the service is a stand-in
(`on_averages`, `fake_plan`), and what matters is how the tools build their inputs
(games per day off the calendar, the first open day, the drop the rule picks, the
value function), what they report (NBA ids only), and that a question the service
can't answer is an error, never a figure worked out in Python.
"""

import asyncio
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
from typestry import features

from cv_core.errors import AppError, ServiceUnavailableError
from schemas.common import ApiStatus, FantasyProvider, LeagueInfo
from schemas.lineup_editor import AcquisitionState, LineupPlayer, LineupState
from schemas.matchup import (
    CategoryComparison,
    CategoryScoreItem,
    CategoryTeamScore,
    MatchupData,
    MatchupPlayerResp,
    MatchupResp,
    MatchupTeamResp,
)
from services.numbers import fantasy_client, matchup_projection, matchup_whatif, optimizer_client
from services.dime import fantasy
from services.moves import daily_actions_service as svc
from services.moves.daily_actions_service import DropEvidence
from services.leagues.espn_service import PoolEntry
from services.scoring.player_value_service import PlayerValueService
from services.scoring.resolver import resolve_scoring
from services.moves.steering import LaneSteer
from services.moves.stream_lane_service import LaneDay, PendingPickup, PoolPlayer, StreamLaneService, pool_night
from services.sports import BASKETBALL
from tests import features_standin
from tests.unit.test_stream_lane_service import fake_plan

ESPN = LeagueInfo(provider=FantasyProvider.ESPN, league_id=555, team_name="T", year=2027, espn_s2="s2", swid="{swid}")
POINTS = resolve_scoring(None)
CATEGORY = resolve_scoring(None, preview="categories")
NOW = datetime(2026, 10, 21, 20, 0, tzinfo=timezone.utc)


def team(slots=4):
    return SimpleNamespace(team_id=7, league=SimpleNamespace(roster_slots={"PG": 1, "UT": 1, "BE": slots - 3, "IR": 1}))


def run(coro):
    return asyncio.run(coro)


# ---- project_matchup ----------------------------------------------------------------------


WEEK = {
    "matchup_number": 1, "start_date": date(2026, 10, 20), "end_date": date(2026, 10, 26), "game_span": 7,
    "games": {"DEN": {"0": True, "2": True, "4": True, "6": True}, "LAL": {"1": True, "3": True, "5": True},
              "BOS": {"2": True, "3": True, "5": True, "6": True}},
    "current_day_index": 1,                                       # today is day 1 (Oct 21)
}


def roster_player(espn_id, nba_id, name, nba_team, value, slot, *, injured=False, source="provider"):
    p = MatchupPlayerResp(player_id=espn_id, nba_player_id=nba_id, name=name, team=nba_team, position="PG",
                          lineup_slot=slot, avg_points=value, projected_points=0.0, games_remaining=0, injured=injured)
    p._value_source = source
    return p


def matchup(roster, *, scoring_format="points", current=100.0, projected=250.0, opp_projected=240.0,
            categories=None, projected_categories=None):
    you = MatchupTeamResp(team_name="Me", team_id=1, current_score=current, projected_score=projected, roster=roster,
                          categories=categories)
    opp = MatchupTeamResp(team_name="Them", team_id=2, current_score=90.0, projected_score=opp_projected, roster=[])
    data = MatchupData(matchup_period=1, matchup_period_start="2026-10-20", matchup_period_end="2026-10-26",
                       your_team=you, opponent_team=opp, projected_winner="Me", projected_margin=projected - opp_projected,
                       scoring_format=scoring_format, projected_category_comparison=projected_categories)
    return MatchupResp(status=ApiStatus.SUCCESS, message="ok", data=data)


A = (101, 1001, "A", "DEN", 30.0, "PG")
B = (102, 1002, "B", "LAL", 20.0, "UT")
HURT = (103, 1003, "Hurt", "BOS", 40.0, "IR")
X = (104, 1004, "X", "BOS", 10.0, "BE")


def applied(*move) -> features.WhatifMove:
    """A move as the service applied it: its day, then each player with his games and points."""
    keys = ("day", "add", "add_games", "add_points", "drop", "drop_games", "drop_points")
    return features_standin.whole(features.WhatifMove, dict(zip(keys, move, strict=True)))


def on_averages(kw) -> matchup_whatif.WhatIf:
    """The service's what-if when the engine prices nobody: each game left at the player's stored
    average (its rule for a player it doesn't price), so the figures in these tests are worked by
    hand. A player who doesn't count (IR, injured, a Yahoo bench) adds nothing."""
    last = kw["last_day"]
    after = matchup_projection.apply_moves(kw["you"], kw["moves"], last_day=last)

    def final(current, counted):
        return round(current + sum(p.value * g for p, g in counted if p.counts), 2)

    def points(p, games):
        return round(p.value * games, 2) if p is not None and p.counts else 0.0

    you, opponent = kw["current"]
    return matchup_whatif.WhatIf(
        before=final(you, matchup_projection.apply_moves(kw["you"], [], last_day=last).counted),
        after=final(you, after.counted),
        opponent=final(opponent, matchup_projection.apply_moves(kw["opponent"], [], last_day=last).counted),
        chance_before=0.6, chance_after=0.65,
        moves=[applied(m.day, m.add.player_id if m.add else None, m.add_games, points(m.add, m.add_games),
                       m.drop.player_id if m.drop else None, m.drop_games, points(m.drop, m.drop_games))
               for m in after.moves],
        priced=0, players=len(kw["you"]) + len(kw["opponent"]), as_of=date(2026, 10, 21))


@pytest.fixture
def what_if(monkeypatch):
    """Stubbed reads: the matchup, the calendar, the first open day, the adds' identities and values;
    the service prices on averages (`on_averages`) unless a test sets `service` (an answer or an error)."""
    st = SimpleNamespace(
        resp=matchup([roster_player(*A), roster_player(*B), roster_player(*HURT, injured=True)]),
        first_open=1, scoring=POINTS, evidence=None, entries={}, asked=None, service=on_averages, priced=[],
        players={2001: fantasy._Identity(2001, "FA", 201, "LAL"), 2002: fantasy._Identity(2002, "Nobody", None, None)},
        values={2001: 25.0},                                      # the adds' per-game prices off the engine
    )

    async def priced(league_info, team_id, **kw):
        st.priced.append(dict(kw, team_id=team_id))
        if isinstance(st.service, Exception):
            raise st.service
        return st.service(kw)

    async def direct(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    async def get_matchup(user_id, team_id, window="season", league_now=None):
        st.matchup_call = (user_id, team_id, window)
        st.league_now = league_now
        return st.resp

    async def evidence_for(league_info, espn_ids):
        return st.evidence

    async def availability(league_info, espn_ids):
        st.asked = espn_ids
        return st.entries

    monkeypatch.setattr(fantasy, "run_db", direct)
    monkeypatch.setattr(fantasy.MatchupService, "get_matchup_by_team_id", staticmethod(get_matchup))
    monkeypatch.setattr(fantasy.schedule_service, "get_nba_today", lambda: date(2026, 10, 21))
    monkeypatch.setattr(fantasy.schedule_service, "get_current_matchup", lambda today=None: dict(WEEK))
    monkeypatch.setattr(fantasy, "_first_open_day", lambda today, idx, now: st.first_open)
    monkeypatch.setattr(PlayerValueService, "scoring_for", staticmethod(lambda li, team_id=None: st.scoring))
    monkeypatch.setattr(fantasy, "_identities", lambda ids: {i: st.players[i] for i in ids if i in st.players})
    async def add_prices(league_info, team_id, adds):
        return {a.nba_id: st.values[a.nba_id] for a in adds if st.values.get(a.nba_id) is not None}

    monkeypatch.setattr(fantasy, "_add_prices", add_prices)
    monkeypatch.setattr(fantasy, "_evidence_for", evidence_for)
    monkeypatch.setattr(fantasy, "_availability", availability)
    monkeypatch.setattr(fantasy.matchup_whatif, "what_if", priced)
    return st


def project(moves, *, league=ESPN, team_=None, window="season", now=NOW, league_now=None):
    args = fantasy.ProjectMatchupInput(team_id=7, moves=moves, window=window)
    return run(fantasy.project_matchup(42, team_ or team(), league, args, now=now, league_now=league_now))


@pytest.mark.unit
def test_the_matchup_a_what_if_starts_from_is_drawn_from_our_copy_of_the_league(what_if):
    ours = object()
    project([{"add": 2001, "drop": 1002, "day": 3}], league_now=ours)
    assert what_if.league_now is ours


@pytest.mark.unit
def test_a_swap_on_a_day_moves_the_games_and_the_figures_are_the_service_s(what_if):
    out = project([{"add": 2001, "drop": 1002, "day": 3}])
    assert what_if.matchup_call == (42, 7, "season")
    # Before: 100 + A 30 x 3 (days 2, 4, 6) + B 20 x 3 (days 1, 3, 5); Hurt is on IR. The opponent's
    # roster is empty here: 90 so far.
    assert out["before"] == {"you": 250.0, "opponent": 90.0, "margin": 160.0}
    # After: B keeps day 1, FA (LAL) counts days 3 and 5 at 25.
    assert out["after"]["you"] == 100 + 90 + 20 + 50 and out["change"] == 10.0
    assert out["win_chance"] == {"before": 0.6, "after": 0.65}
    (move,) = out["moves"]
    assert (move["day"], move["date"], move["add"], move["add_player_id"], move["add_games"]) == (3, date(2026, 10, 23), "FA", 2001, 2)
    assert (move["drop"], move["drop_player_id"], move["drop_games"], move["drop_chosen"]) == ("B", 1002, 2, None)
    assert (out["today"], out["first_open_day"], out["last_day"], out["scoring"]) == (1, 1, 6, "points")
    assert "labels" in out and any("starts every game" in a for a in out["assumes"])


@pytest.mark.unit
def test_a_move_s_points_are_the_service_s(what_if):
    (move,) = project([{"add": 2001, "drop": 1002, "day": 3}])["moves"]
    assert (move["add_points"], move["drop_points"]) == (50.0, 40.0)       # 25 x 2 and 20 x 2
    # dropping Hurt (injured, so off the projection already) takes no points, though his games change hands
    (move,) = project([{"add": 2001, "drop": 1003, "day": 3}])["moves"]
    assert (move["drop_games"], move["drop_points"]) == (3, 0.0)                 # days 3, 5, 6


@pytest.mark.unit
def test_without_the_service_the_what_if_is_an_error(what_if):
    """Nothing works the figures out in Python: Dime is told the what-if couldn't be priced."""
    what_if.service = fantasy_client.unavailable()
    with pytest.raises(ServiceUnavailableError) as err:
        project([{"add": 2001, "drop": 1002, "day": 3}])
    assert err.value.error_code == "PRICING_UNAVAILABLE"


@pytest.mark.unit
def test_the_service_prices_the_what_if_on_the_engine_both_sides_alike(what_if, monkeypatch):
    """Rust plan step 4c: in a points league the service's figures are the what-if, the moves Python
    applied; the moves' rows carry its points."""
    priced = matchup_whatif.WhatIf(before=231.5, after=238.25, opponent=262.0, chance_before=0.21, chance_after=0.27,
                                   moves=[applied(3, 2001, 2, 44.5, 1002, 2, 37.75)], priced=4,
                                   players=4, as_of=date(2026, 10, 21))

    what_if.service = lambda kw: priced
    out = project([{"add": 2001, "drop": 1002, "day": 3}])
    asked = what_if.priced[0]
    assert asked["team_id"] == 7 and asked["caller"] == "project_matchup"
    assert (asked["start"], asked["today"], asked["last_day"], asked["current"]) == (date(2026, 10, 20), date(2026, 10, 21), 6, (100.0, 90.0))
    assert [p.player_id for p in asked["you"]] == [1001, 1002, 1003] and asked["opponent"] == []
    assert [(m.day, m.add.player_id, m.drop_id) for m in asked["moves"]] == [(3, 2001, 1002)]
    assert asked["scoring"] == fantasy_client.scoring_body(POINTS) and asked["base"] is None
    assert out["before"] == {"you": 231.5, "opponent": 262.0, "margin": -30.5}
    assert out["after"] == {"you": 238.25, "opponent": 262.0, "margin": -23.75} and out["change"] == 6.75
    assert out["win_chance"] == {"before": 0.21, "after": 0.27}
    (move,) = out["moves"]
    assert (move["add_games"], move["add_points"], move["drop_games"], move["drop_points"]) == (2, 44.5, 2, 37.75)
    assert any("pricing engine" in a for a in out["assumes"])


def category_read():
    resp = matchup([roster_player(*A), roster_player(*B)],
                   scoring_format="categories", categories=CategoryTeamScore(totals={"pts": 100.0}))
    resp.data.opponent_team.categories = CategoryTeamScore(totals={"pts": 90.0})
    return resp


@pytest.mark.unit
def test_a_categories_what_if_sends_both_sides_totals_so_far_and_each_player_s_line(what_if):
    """And an answer without the categories (priced under other scoring) is an error, not a record."""
    what_if.scoring = CATEGORY
    what_if.resp = category_read()
    with pytest.raises(ServiceUnavailableError):
        project([{"add": 2001, "drop": 1002, "day": 3}])           # on_averages answers no categories
    (asked,) = what_if.priced
    assert asked["base"] == [{"totals": {"pts": 100.0}, "raw": None}, {"totals": {"pts": 90.0}, "raw": None}]
    assert asked["scoring"] == fantasy_client.scoring_body(CATEGORY)  # the categories compared below
    # no stored line since Rust plan step 7e: the engine prices each night's line itself
    assert [p.line for p in asked["you"]][:2] == [None, None]


@pytest.mark.unit
def test_the_service_prices_a_categories_what_if_both_sides_alike(what_if, monkeypatch):
    """Rust plan step 7b: in a categories league the service's totals are the what-if, each
    category's leader named by the league's own rule, with the races' win chance."""
    keys = [c.key for c in CATEGORY.categories.categories]
    you = {"fg_pct": 0.47, "ft_pct": 0.80, "fg3m": 30.0, "pts": 300.0, "reb": 120.0, "ast": 60.0, "stl": 20.0,
           "blk": 12.0, "tov": 40.0}
    opp = {"fg_pct": 0.46, "ft_pct": 0.82, "fg3m": 31.0, "pts": 305.0, "reb": 110.0, "ast": 60.0, "stl": 19.0,
           "blk": 15.0, "tov": 35.0}
    after = {**you, "pts": 320.0, "blk": 16.0}
    rows = [{"key": k, "you_before": you[k], "you_after": after[k], "opponent": opp[k]} for k in keys]
    figures = features_standin.whole(features.CategoryFigures, {
        "rows": rows, "before": {"wins": 3, "losses": 5, "ties": 1}, "after": {"wins": 5, "losses": 3, "ties": 1}})

    def priced(kw):
        assert kw["base"] is not None
        return matchup_whatif.WhatIf(
            before=7.5, after=9.0, opponent=8.0, chance_before=0.38, chance_after=0.66,
            moves=[applied(3, 2001, 2, 15.0, 1002, 2, 12.0)], priced=4, players=4,
            as_of=date(2026, 10, 21), categories=figures)

    what_if.service = priced
    what_if.scoring = CATEGORY
    what_if.resp = category_read()
    out = project([{"add": 2001, "drop": 1002, "day": 3}])
    assert out["before"] == {"you": 3, "opponent": 5, "ties": 1} and out["after"] == {"you": 5, "opponent": 3, "ties": 1}
    assert out["change"] == 2 and out["win_chance"] == {"before": 0.38, "after": 0.66}
    by_key = {r["category"]: r for r in out["categories"]}
    assert [r["category"] for r in out["categories"]] == keys
    assert (by_key["pts"]["projected_you"], by_key["pts"]["projected_you_after"], by_key["pts"]["projected_opponent"]) \
        == (300.0, 320.0, 305.0)
    assert (by_key["pts"]["leader"], by_key["pts"]["leader_after"], by_key["pts"]["flips"]) == ("opp", "you", True)
    assert (by_key["tov"]["leader"], by_key["ast"]["leader"]) == ("opp", "tie")       # fewer turnovers win
    assert "add_points" not in out["moves"][0] and any("pricing engine" in a for a in out["assumes"])


@pytest.mark.unit
def test_the_default_day_is_the_first_open_one_and_an_earlier_day_moves_to_it(what_if):
    what_if.first_open = 2                                       # after today's first tip-off
    out = project([{"add": 2001, "drop": 1002}])
    assert out["moves"][0]["day"] == 2 and out["moves"][0]["drop_games"] == 2
    out = project([{"add": 2001, "drop": 1002, "day": 0}])
    assert out["moves"][0]["day"] == 2 and any("counts from day 2" in a for a in out["assumes"])
    with pytest.raises(AppError, match="after the matchup's last day"):
        project([{"add": 2001, "drop": 1002, "day": 9}])


@pytest.mark.unit
def test_an_add_without_a_drop_on_a_full_roster_gets_the_rules_drop(what_if):
    out = project([{"add": 2001, "day": 1}], team_=team(slots=3))
    (move,) = out["moves"]
    # From day 1: A 30 x 3 = 90, B 20 x 3 = 60; Hurt is on IR, so dropping him frees nothing: B goes.
    assert move["drop"] == "B" and move["drop_chosen"].startswith("the rule's drop: 3 game(s) left at 20.0")
    assert out["after"]["you"] == 100 + 90 + 25 * 3
    # With a seat open nobody is dropped.
    out = project([{"add": 2001, "day": 1}], team_=team(slots=4))
    assert out["moves"][0]["drop"] is None and any("open roster spot" in a for a in out["assumes"])


@pytest.mark.unit
def test_the_rules_drop_is_the_lowest_rest_of_season_price_once_the_roster_is_priced(what_if):
    """A drop is priced on the season: B's three games left here cost less than A's, but A is the
    lesser player over the season, so A is the one given up."""
    what_if.evidence = DropEvidence(season={101: 12.5, 102: 31.0})
    out = project([{"add": 2001, "day": 1}], team_=team(slots=3))
    (move,) = out["moves"]
    assert move["drop"] == "A"
    assert move["drop_chosen"] == ("the rule's drop: the roster's lowest rest-of-season price, 12.5 a game "
                                   "(3 game(s) left this matchup)")


@pytest.mark.unit
def test_the_rules_drop_passes_over_a_protected_player_and_says_so(what_if, protect):
    """The roster lock: B would be the rule's drop; protected, A goes, and the answer says why."""
    protect({7: [102]})
    out = project([{"add": 2001, "day": 1}], team_=team(slots=3))
    assert out["moves"][0]["drop"] == "A"
    assert "The rule's drop passed over B: protected by the user, never a drop." in out["assumes"]


@pytest.mark.unit
def test_a_what_if_naming_a_protected_drop_is_refused_in_words_that_say_what_to_do(what_if, protect):
    protect({7: [102]})
    with pytest.raises(AppError) as exc:
        project([{"add": 2001, "drop": 1002, "day": 3}])
    assert exc.value.message.startswith("B is protected by the user, so he is never a drop: choose another player")


@pytest.mark.unit
def test_an_ir_player_is_never_the_rules_drop_and_dropping_him_frees_no_spot(what_if):
    cheap_ir = (103, 1003, "Hurt", "BOS", 1.0, "IR")
    what_if.resp = matchup([roster_player(*A), roster_player(*B), roster_player(*cheap_ir, injured=True)])
    out = project([{"add": 2001, "day": 1}], team_=team(slots=3))
    assert out["moves"][0]["drop"] == "B"                                    # Hurt's 4 games at 1.0 would be cheapest
    with pytest.raises(AppError, match="frees no active spot"):
        project([{"add": 2001, "drop": 1003, "day": 1}], team_=team(slots=3))
    # Dropping him on his own opens nothing either: the add the next day still needs the rule's drop.
    out = project([{"drop": 1003, "day": 1}, {"add": 2001, "day": 2}], team_=team(slots=3))
    assert [(m["drop"], m["add"]) for m in out["moves"]] == [("Hurt", None), ("B", "FA")]
    # With an active spot open, the add takes it and the IR drop is just a drop.
    out = project([{"add": 2001, "drop": 1003, "day": 1}], team_=team(slots=4))
    assert out["moves"][0]["drop"] == "Hurt" and any("frees none" in a for a in out["assumes"])


@pytest.mark.unit
def test_a_chain_is_read_as_a_whole_before_the_rule_drops_anyone(what_if):
    """A drop listed later the same day opens the spot for an add listed first (with or without an IR
    drop of its own), and a player a later move drops is spoken for: the rule picks someone else."""
    out = project([{"add": 2001, "day": 1}, {"drop": 1001, "day": 1}], team_=team(slots=3))
    assert [(m["add"], m["drop"]) for m in out["moves"]] == [("FA", None), (None, "A")]
    assert any("a drop later on day 1 opens" in a for a in out["assumes"])
    out = project([{"add": 2001, "drop": 1003, "day": 1}, {"drop": 1001, "day": 1}], team_=team(slots=3))
    assert [(m["add"], m["drop"]) for m in out["moves"]] == [("FA", "Hurt"), (None, "A")]
    out = project([{"add": 2001, "day": 1}, {"drop": 1002, "day": 3}], team_=team(slots=3))
    assert [(m["day"], m["add"], m["drop"]) for m in out["moves"]] == [(1, "FA", "A"), (3, None, "B")]
    # A spot opened by one drop is taken once: the second add that day still needs the rule.
    what_if.players[2003] = fantasy._Identity(2003, "Second", 203, "BOS")
    what_if.values[2003] = 10.0
    out = project([{"add": 2001, "day": 1}, {"add": 2003, "day": 1}, {"drop": 1001, "day": 1}], team_=team(slots=3))
    assert [(m["add"], m["drop"]) for m in out["moves"]] == [("FA", None), ("Second", "B"), (None, "A")]


@pytest.mark.unit
def test_a_player_dropped_and_brought_back_is_the_rules_to_drop_first(what_if):
    """A drop and return: X in for A today, A back for X on day 4, A out on day 6. The day-6 drop is of
    the re-added A, so it reserves nothing, and the rule drops A (the cheapest) on day 1 as before."""
    what_if.resp = matchup([roster_player(101, 1001, "A", "DEN", 10.0, "PG"), roster_player(*B),
                            roster_player(*HURT, injured=True)])
    what_if.players[1001] = fantasy._Identity(1001, "A", 101, "DEN")
    what_if.values[1001] = 10.0
    out = project([{"add": 2001, "day": 1}, {"add": 1001, "drop": 2001, "day": 4}, {"drop": 1001, "day": 6}],
                  team_=team(slots=3))
    assert [(m["day"], m["add"], m["drop"]) for m in out["moves"]] == [(1, "FA", "A"), (4, "A", "FA"), (6, None, "A")]


@pytest.mark.unit
def test_an_empty_ir_slot_is_not_an_open_spot(what_if):
    """Three active players fill the three active slots; the empty IR slot is no room for a healthy add,
    so the rule drops someone. A player on IR takes no active seat either."""
    what_if.resp = matchup([roster_player(*A), roster_player(*B), roster_player(*X)])
    out = project([{"add": 2001, "day": 1}], team_=team(slots=4))
    # From day 1: A 30 x 3 = 90, B 20 x 3 = 60, X 10 x 4 (BOS days 2, 3, 5, 6) = 40: X goes.
    assert out["moves"][0]["drop"] == "X"
    assert fantasy._roster_room(team(slots=4), what_if.resp.data.your_team.roster) == 0
    assert fantasy._roster_room(team(slots=4), [roster_player(*A), roster_player(*B), roster_player(*HURT)]) == 1
    assert fantasy._roster_room(SimpleNamespace(league=SimpleNamespace(roster_slots={})), []) == 0


@pytest.mark.unit
def test_an_adds_availability_is_reported_not_refused(what_if):
    what_if.players[2003] = fantasy._Identity(2003, "Claim", 203, "BOS")
    what_if.values[2003] = 10.0
    what_if.players[2004] = fantasy._Identity(2004, "Free", 204, "BOS")
    what_if.values[2004] = 10.0
    what_if.entries = {
        201: PoolEntry(201, "ONTEAM", 2, False, "FA", "LAL"),
        203: PoolEntry(203, "WAIVERS", 0, False, "Claim", "BOS", waivers_until=date(2026, 10, 22)),
        204: PoolEntry(204, "FREEAGENT", 0, False, "Free", "BOS"),
    }
    out = project([{"add": 2001, "drop": 1002, "day": 1}, {"add": 2003, "drop": 1001, "day": 2},
                   {"add": 2004, "day": 3}, {"add": 2002, "day": 4}], team_=team(slots=9))
    assert sorted(what_if.asked) == [201, 203, 204]                           # Nobody has no ESPN id
    assert [m["availability"] for m in out["moves"]] == [
        "on another team's roster", "on waivers until 2026-10-22", "free agent", None]
    assert any(a.startswith("FA is on another team's roster") for a in out["assumes"])
    assert any(a.startswith("Claim is on waivers until 2026-10-22") for a in out["assumes"])
    assert not any(a.startswith("Free is") for a in out["assumes"])
    assert fantasy.LABELS["availability"] == "Available"
    assert fantasy._availability_of(PoolEntry(201, "ONTEAM", 1, False, "FA", "LAL"), 1) == "on your roster"
    assert fantasy._availability_of(PoolEntry(201, None, 0, False, "FA", "LAL"), 1) is None


@pytest.mark.unit
def test_availability_is_espn_only_and_never_a_failure(monkeypatch):
    yahoo = LeagueInfo(provider=FantasyProvider.YAHOO, league_id=1, team_name="T", year=2027)
    assert run(fantasy._availability(yahoo, [201])) == {} and run(fantasy._availability(ESPN, [])) == {}

    async def boom(league_info, player_ids, *, scoring_period_id=None):
        raise RuntimeError("espn down")
    monkeypatch.setattr(fantasy.EspnService, "get_player_pool_entries", staticmethod(boom))
    assert run(fantasy._availability(ESPN, [201])) == {}


@pytest.mark.unit
def test_a_player_whose_value_is_unknown_is_never_the_rules_drop(what_if):
    what_if.resp = matchup([roster_player(*A), roster_player(*B, source=None), roster_player(*HURT, injured=True)])
    out = project([{"add": 2001, "day": 1}], team_=team(slots=3))
    assert out["moves"][0]["drop"] == "A"
    what_if.resp = matchup([roster_player(*B, source=None)])
    with pytest.raises(AppError, match="nobody on it can be dropped"):
        project([{"add": 2001, "day": 1}], team_=team(slots=1))
    # With the roster priced on the season, one the engine doesn't price is never the drop either
    # (no stored average stands in since Rust plan step 7e)
    what_if.resp = matchup([roster_player(*A), roster_player(*B), roster_player(*HURT, injured=True)])
    what_if.evidence = DropEvidence(season={102: 31.0})
    assert project([{"add": 2001, "day": 1}], team_=team(slots=3))["moves"][0]["drop"] == "B"


@pytest.mark.unit
def test_moves_chain_and_bad_ones_are_refused(what_if):
    what_if.players[2003] = fantasy._Identity(2003, "Second", 203, "BOS")
    what_if.values[2003] = 10.0
    out = project([{"add": 2003, "drop": 2001, "day": 5}, {"add": 2001, "drop": 1002, "day": 1}])
    assert [(m["day"], m["add"], m["drop"]) for m in out["moves"]] == [(1, "FA", "B"), (5, "Second", "FA")]
    # 100 + A 90 + B 0 + FA days 1 and 3 (50) + Second days 5 and 6 (20)
    assert out["after"]["you"] == 260.0
    with pytest.raises(AppError, match="No NBA player with id 9999"):
        project([{"add": 9999}])
    with pytest.raises(AppError, match="not on the roster"):
        project([{"drop": 2001}])
    with pytest.raises(AppError, match="already on the roster"):
        project([{"add": 2001}, {"add": 2001}], team_=team(slots=9))


@pytest.mark.unit
def test_adding_the_opponents_player_is_refused_he_would_count_for_both_sides(what_if):
    what_if.resp.data.opponent_team.roster = [roster_player(201, 2001, "FA", "LAL", 25.0, "PG")]
    with pytest.raises(AppError, match="FA is on your opponent's roster"):
        project([{"add": 2001, "drop": 1002, "day": 3}])


@pytest.mark.unit
def test_an_add_the_data_cannot_place_is_said_so(what_if):
    out = project([{"add": 2002, "drop": 1002, "day": 1}])
    assert out["moves"][0]["add_games"] == 0
    assert any("NBA team is unknown" in a for a in out["assumes"])
    assert any(a.startswith("The pricing engine doesn't price Nobody") for a in out["assumes"])


@pytest.mark.unit
def test_a_yahoo_bench_does_not_count_and_no_day_left_is_a_note(what_if):
    yahoo = LeagueInfo(provider=FantasyProvider.YAHOO, league_id=1, team_name="T", year=2027)
    what_if.resp = matchup([roster_player(*A), roster_player(102, 1002, "B", "LAL", 20.0, "BE")], projected=190.0)
    out = project([{"add": 2001, "drop": 1002, "day": 3}], league=yahoo)
    assert out["before"]["you"] == 190.0 and out["after"]["you"] == 100 + 90 + 50
    what_if.first_open = 7
    assert project([{"add": 2001}])["projection"] is None


def cats(you: dict, opp: dict):
    items = [CategoryScoreItem(key=c.key, label=c.label, you=you[c.key], opp=opp[c.key], winner="tie",
                               higher_is_better=c.higher_is_better, is_rate=c.is_rate) for c in CATEGORY.categories.categories]
    return CategoryComparison(items=items, wins=0, losses=0, ties=0)


# ---- plan_streams -------------------------------------------------------------------------


PG, C, UT, BE, IR = 0, 4, 11, 12, 13
D0 = date(2026, 11, 16)
TIP = datetime(2026, 11, 17, 0, 0, tzinfo=timezone.utc)
LANE_NOW = datetime(2026, 11, 16, 20, 0, tzinfo=timezone.utc)


def lane_day(i, *teams):
    return LaneDay(28 + i, date(2026, 11, 16 + i), frozenset(teams), TIP if teams else None)


def board_player(pid, name, slot, nba_team, *, eligible, avg, pos, injury=None, source="rolling"):
    return LineupPlayer(player_id=pid, name=name, team=nba_team, lineup_slot_id=slot, lineup_slot=str(slot),
                        eligible_slot_ids=list(eligible), eligible_slots=[str(s) for s in eligible], avg_points=avg,
                        injury_status=injury, default_position_id=pos, value_source=source)


HOLDER, GUARD, BIG, OUT = 1, 2, 3, 4
BOARD = LineupState(
    provider=FantasyProvider.ESPN, team_name="T", espn_team_id=1, nba_date="2026-11-16", scoring_period_id=28,
    slot_counts={"0": 1, "4": 1, "11": 1, "12": 3, "13": 1}, roster_version="v", fetched_at="now", can_write=True,
    players=[
        board_player(HOLDER, "Holder", UT, "MIA", eligible=(PG, UT, BE), avg=15, pos=1),
        board_player(GUARD, "Guard", PG, "DEN", eligible=(PG, UT, BE), avg=30, pos=1),
        board_player(BIG, "Big", C, "BOS", eligible=(C, UT, BE), avg=25, pos=5),
        board_player(OUT, "Out", IR, "BOS", eligible=(C, UT, BE, IR), avg=40, pos=5, injury="OUT"),
    ],
    acquisitions=AcquisitionState(per="matchup", limit=4, matchup_period_id=5, matchup_start=D0,
                                  matchup_end=date(2026, 11, 18), matchup_used=1, waiver_hours=24),
)
DAYS = {28: lane_day(0, "MIA", "DEN"), 29: lane_day(1, "LAL"), 30: lane_day(2, "MIA", "LAL")}


def fa(pid, nba_team, *, value, positions=("PG", "G"), pos=1):
    return PoolPlayer(pid, f"FA {pid}", nba_team, BASKETBALL.start_slots([*positions, "UT1"]), value, pos, None)


@pytest.fixture
def lanes(monkeypatch):
    st = SimpleNamespace(board=BOARD, pool=[fa(10, "LAL", value=22), fa(11, "LAL", value=35)], transactions=True,
                         scoring=POINTS, category_values={}, matchup=None, pending=[], named_pool=[], named_asked=None,
                         scheduled_pool=([], set()), scheduled_asked=None, season={}, day_values={},
                         day_values_asked=None)

    async def direct(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    async def read_lineup(team_id, league_info, *, fallback_slot_counts=None, league_now=None):
        st.board_from = league_now
        return st.board

    async def pool(league_info, adapter, team_id):
        return st.pool

    async def evidence_for(league_info, espn_ids):
        # the board's figures stand unless a test prices the roster on the season
        return DropEvidence(season={i: v for i, v in st.season.items() if i in espn_ids}) if st.season else None

    async def day_values(league_info, espn_ids, days, *, context=None):
        st.day_values_asked = (list(espn_ids), list(days))
        return st.day_values

    async def get_matchup(user_id, team_id, window="season", league_now=None):
        st.matchup_from = league_now
        return st.matchup

    async def named_pool(league_info, espn_ids):
        st.named_asked = espn_ids
        return st.named_pool

    async def scheduled_pool(league_info, espn_ids):
        st.scheduled_asked = espn_ids
        return st.scheduled_pool

    monkeypatch.setattr(fantasy, "run_db", direct)
    monkeypatch.setattr(fantasy, "run_cpu", direct)
    monkeypatch.setattr(fantasy, "_named_pool", named_pool)
    monkeypatch.setattr(fantasy, "_scheduled_pool", scheduled_pool)
    monkeypatch.setattr(fantasy, "_identities", lambda ids: {i: fantasy._Identity(i, f"P{i}", i - 1000, "LAL") for i in ids})
    monkeypatch.setattr(fantasy, "get_provider_adapter", lambda provider: SimpleNamespace(
        capabilities=lambda li: SimpleNamespace(transactions=st.transactions), read_lineup=read_lineup))
    monkeypatch.setattr(fantasy, "_days", lambda start, end, base, base_date: [DAYS[p] for p in range(start, end + 1)])
    monkeypatch.setattr(fantasy, "_pending_pickups", lambda team_id: st.pending)
    monkeypatch.setattr(StreamLaneService, "_pool", staticmethod(pool))
    monkeypatch.setattr(fantasy, "nba_ids_by_espn_id", lambda ids: {e: 1000 + e for e in ids})
    monkeypatch.setattr(PlayerValueService, "scoring_for", staticmethod(lambda li, team_id=None: st.scoring))
    monkeypatch.setattr(fantasy, "_evidence_for", evidence_for)
    monkeypatch.setattr(fantasy, "lane_day_values", day_values)
    monkeypatch.setattr(fantasy, "_category_values",
                        lambda key, ids: fantasy._Valued({e: st.category_values.get(e, 0.0) for e in ids}, key, [], []))
    monkeypatch.setattr(fantasy.MatchupService, "get_matchup_by_team_id", staticmethod(get_matchup))
    monkeypatch.setattr(optimizer_client, "answer_plan", fake_plan)
    return st


def plan(league_now=None, **kw):
    args = fantasy.PlanStreamsInput(team_id=7, **kw)
    return run(fantasy.plan_streams(42, team(), ESPN, args, now=LANE_NOW, league_now=league_now))


@pytest.mark.unit
def test_the_default_holder_is_the_rules_drop_and_the_plan_names_nba_ids(lanes):
    out = plan()
    # Holder 15 x 2 games (MIA days 0, 2), Guard 30 x 1, Big 25 x 0: the big's spot is streamed.
    (holder,) = out["holders"]
    assert (holder["player_id"], holder["name"], holder["games_left"]) == (1003, "Big", 0)
    assert holder["chosen_by"].startswith("the drop rule: 0 game(s) left at 25.0")
    assert out["value_kind"] == "league" and out["value_label"] == "value per game"
    assert (out["start"], out["end"], out["days_left"]) == (D0, date(2026, 11, 18), 3)
    # FA 11 (35, LAL days 1 and 2) takes the spot; the holder's day 0 is worth nothing to it anyway.
    assert [(r["day"], r["spot"], r["player_id"], r["value"], r["switch"]) for r in out["plan"]] == [
        (0, 1, 1003, 0.0, False), (1, 1, 1011, 35.0, True), (2, 1, 1011, 35.0, False)]
    (switch,) = out["switches"]
    assert (switch["day"], switch["drop_player_id"], switch["add_player_id"], switch["add_name"]) == (1, 1003, 1011, "FA 11")
    assert (out["projected_value"], out["hold_value"], out["gain"], out["adds"], out["optimal"]) == (70.0, 0.0, 70.0, 1, True)
    assert out["candidates_considered"] == 2 and out["weights"] is None and out["notes"] == []
    assert "espn" not in str(out) and 11 not in {r["player_id"] for r in out["plan"]}


@pytest.mark.unit
def test_the_default_holder_is_the_lowest_rest_of_season_price_once_the_roster_is_priced(lanes):
    """A lane drops its holder. The big has no game left this matchup, so the rule it was streams
    his spot; priced on the season he is the roster's best, and the holder's spot is the one."""
    lanes.season = {HOLDER: 13.5, GUARD: 30.0, BIG: 36.0}
    out = plan()
    (holder,) = out["holders"]
    assert (holder["name"], holder["games_left"]) == ("Holder", 2)
    assert holder["chosen_by"] == ("the drop rule: the roster's lowest rest-of-season price, 13.5 a game "
                                   "(2 game(s) left this matchup)")
    two = plan(spots=2)
    assert [h["name"] for h in two["holders"]] == ["Holder", "Guard"]


@pytest.mark.unit
def test_the_league_value_prices_each_night_off_the_live_projection_and_a_category_does_not(lanes):
    """FA 10 averages less than FA 11, but tomorrow he starts: the plan takes him for that night,
    and FA 11 for the night after."""
    lanes.day_values = {10: (None, 41.0, 20.0), 11: (None, 30.0, 30.0), BIG: (None, None, None)}
    out = plan()
    # The roster and the whole pool as read: the prices come before any cut of it.
    assert lanes.day_values_asked == ([HOLDER, GUARD, BIG, OUT, 10, 11], [D0, date(2026, 11, 17), date(2026, 11, 18)])
    assert [(r["day"], r["player_id"], r["value"]) for r in out["plan"]] == [
        (0, 1003, 0.0), (1, 1010, 41.0), (2, 1011, 30.0)]
    # A category answers for itself: the points prices are not asked for.
    lanes.day_values_asked = None
    lanes.scoring = CATEGORY
    lanes.category_values = {HOLDER: 20.0, GUARD: 30.0, BIG: 5.0, 10: 28.0, 11: 12.0}
    plan(value="blk")
    assert lanes.day_values_asked is None


@pytest.mark.unit
def test_a_protected_player_never_holds_a_planned_spot(lanes, protect):
    """A lane drops its spot's player: the rule passes over him with a note, and naming him is refused."""
    protect({7: [BIG]})
    out = plan()
    assert [h["name"] for h in out["holders"]] != ["Big"]
    assert "The drop rule passes over Big: protected by the user, never a drop." in out["notes"]
    with pytest.raises(AppError) as exc:
        plan(holders=[1003])
    assert exc.value.error_code == "AI_PLAYER_PROTECTED"
    assert exc.value.message.startswith("Big is protected by the user, so he is never a drop and a stream lane")


@pytest.mark.unit
def test_named_holders_and_candidates(lanes):
    out = plan(holders=[1001, 1002], candidates=[1010, 1099])
    assert [(h["player_id"], h["chosen_by"]) for h in out["holders"]] == [(1001, "named"), (1002, "named")]
    assert len(out["plan"]) == 6 and any("1099 is not a free agent" in n for n in out["notes"])
    with pytest.raises(AppError, match="not on this roster"):
        plan(holders=[1099])
    with pytest.raises(AppError, match="on IR"):
        plan(holders=[1004])


@pytest.mark.unit
def test_a_candidate_named_outside_the_market_read_is_read_by_id(lanes):
    """The pool read is ESPN's most-owned free agents; a little-owned specialist the user names is
    read by his id and joins the pool. One the read does not return stays unavailable."""
    lanes.named_pool = [fa(50, "LAL", value=40)]
    out = plan(candidates=[1050, 1060])
    assert lanes.named_asked == [50, 60]
    assert (out["switches"][0]["add_player_id"], out["switches"][0]["add_name"]) == (1050, "FA 50")
    assert [n for n in out["notes"] if "not a free agent" in n] == [
        "Player 1060 is not a free agent the plan can take (rostered, out, or unknown)."]
    assert out["candidates_considered"] == 3 and out["projected_value"] == 80.0


@pytest.mark.unit
def test_a_holder_listed_out_keeps_his_games_in_the_rule(lanes):
    """Guard is out today with his one game left: the rule still weighs that game (30), so the big's
    empty spot goes first, as in the projection's drop rule; named, the plan counts him for nothing."""
    lanes.board = BOARD.model_copy(update={"players": [
        board_player(HOLDER, "Holder", UT, "MIA", eligible=(PG, UT, BE), avg=15, pos=1),
        board_player(GUARD, "Guard", PG, "DEN", eligible=(PG, UT, BE), avg=30, pos=1, injury="OUT"),
        board_player(BIG, "Big", C, "BOS", eligible=(C, UT, BE), avg=25, pos=5),
    ]})
    out = plan()
    assert out["holders"][0]["player_id"] == 1003 and out["notes"] == []
    out = plan(holders=[1002])
    assert out["holders"][0]["games_left"] == 1 and any("listed OUT today" in n for n in out["notes"])
    assert out["plan"][0]["value"] == 0.0                                    # his game today counts for nothing


@pytest.mark.unit
def test_a_player_a_scheduled_pickup_drops_is_not_a_holder(lanes):
    """A pickup already scheduled drops the big on day 1: his spot is that pickup's, so the rule skips him
    (Holder 15 x 2 and Guard 30 x 1 tie at 30; the fewer games left go first) and naming him is refused."""
    lanes.pending = [PendingPickup(1, 29, date(2026, 11, 17), 10, BIG)]
    out = plan()
    (holder,) = out["holders"]
    assert (holder["player_id"], holder["name"]) == (1002, "Guard")
    assert out["switches"][0]["add_player_id"] == 1011                        # FA 10 is the pickup's, not the plan's
    with pytest.raises(AppError, match="scheduled to be dropped on 2026-11-17"):
        plan(holders=[1003])


@pytest.mark.unit
def test_a_player_a_scheduled_pickup_brings_in_is_read_by_id_when_outside_the_market(lanes):
    """The pickup scheduled for day 1 drops the big for FA 50, a center outside the most-owned read.
    He is read by his id, so the plan's roster-to-be has his position: with centers capped at two
    (Out on IR and FA 50 from day 1), the guard's spot cannot take FA 12 (a center, the best value)
    and streams FA 11 instead."""
    lanes.board = BOARD.model_copy(update={"position_limits": {"5": 2}})
    lanes.pool = [*lanes.pool, fa(12, "LAL", value=40, positions=("C",), pos=5)]
    lanes.pending = [PendingPickup(1, 29, date(2026, 11, 17), 50, BIG)]
    lanes.scheduled_pool = ([fa(50, "LAL", value=22, positions=("C",), pos=5)], set())
    out = plan(holders=[1002])
    assert lanes.scheduled_asked == [50]
    assert [(s["day"], s["drop_player_id"], s["add_player_id"]) for s in out["switches"]] == [(1, 1002, 1011)]
    assert out["notes"] == [] and "espn" not in str(out)
    # Without the read, nothing would count his position and the plan would take the center.
    lanes.scheduled_pool = ([], set())
    out = plan(holders=[1002])
    assert [s["add_player_id"] for s in out["switches"]] == [1012]
    assert out["notes"] == ["Player 1050, scheduled to be added on 2026-11-17, is no longer a free agent the plan "
                            "can read; the plan does not count him on the roster."]


@pytest.mark.unit
def test_a_scheduled_pickups_player_listed_out_is_worth_nothing_under_any_value(lanes, monkeypatch):
    """The planner seats him and counts his position from his day, at nothing while out: the board's
    value (the read gives 0) and a category's alike."""
    lanes.pending = [PendingPickup(1, 29, date(2026, 11, 17), 50, BIG)]
    lanes.scheduled_pool = ([fa(50, "LAL", value=0.0, positions=("C",), pos=5)], {50})
    lanes.category_values = {HOLDER: 0.5, GUARD: 0.1, BIG: 2.0, 10: 3.0, 11: 0.0, 50: 9.0}
    seen, original = {}, fantasy.lane_problem

    def lane_problem(board, holder_ids, pool, days, pending, budget, rehold, values=None, steer=None, day_values=None):
        seen["pool"] = {f.player_id: f.value for f in pool}
        seen["values"] = values
        seen["day_values"] = day_values
        return original(board, holder_ids, pool, days, pending, budget, rehold, values, steer, day_values)
    monkeypatch.setattr(fantasy, "lane_problem", lane_problem)
    plan(value="blk")
    assert seen["pool"][50] == 0.0 and seen["values"][50] == 0.0 and seen["values"][10] == 3.0
    plan()
    assert seen["pool"][50] == 0.0 and seen["values"] is None
    # The projection still prices his nights (it expects him back): the plan does not read them
    lanes.day_values = {50: (None, 33.0, 33.0), 10: (None, 41.0, 20.0)}
    plan()
    assert seen["day_values"] == {10: (None, 41.0, 20.0)}
    # Not listed out, he is priced each night like anyone else
    lanes.scheduled_pool = ([fa(50, "LAL", value=22.0, positions=("C",), pos=5)], set())
    plan()
    assert seen["day_values"][50] == (None, 33.0, 33.0)


@pytest.mark.unit
def test_a_category_value_drives_the_plan_and_the_drop_rule_picks_the_holder(lanes):
    lanes.category_values = {HOLDER: 0.5, GUARD: 0.1, BIG: 2.0, 10: 3.0, 11: 0.0}
    out = plan(value="blk")
    # Unpriced on the season, the board's figure x games left: Big's 25 x 0 is the least. FA 10 (3 blocks) takes it.
    assert out["holders"][0]["player_id"] == 1003 and out["holders"][0]["value_per_game"] == 2.0
    assert out["holders"][0]["chosen_by"].startswith("the drop rule: 0 game(s) left at 25.0")
    assert out["switches"][0]["add_player_id"] == 1010 and out["value_label"] == "blocks per game"
    assert out["projected_value"] == 6.0


@pytest.mark.unit
def test_streaming_for_a_category_drops_the_lowest_rest_of_season_price_not_the_weakest_in_it(lanes):
    """Under blocks the guard is the roster's weakest (0.1 a game), but priced on the season he is
    worth more than the holder: the holder's spot is streamed, as under the league's own value."""
    lanes.season = {HOLDER: 13.5, GUARD: 30.0, BIG: 36.0}
    lanes.category_values = {HOLDER: 0.5, GUARD: 0.1, BIG: 2.0, 10: 3.0, 11: 0.0}
    for value in ("blk", "league"):
        (holder,) = plan(value=value)["holders"]
        assert holder["name"] == "Holder"
        assert holder["chosen_by"] == ("the drop rule: the roster's lowest rest-of-season price, 13.5 a game "
                                       "(2 game(s) left this matchup)")
    out = plan(value="blk")
    # The holder's own blocks are what the plan weighs his days at, and FA 10's three take his spot.
    assert out["holders"][0]["value_per_game"] == 0.5
    assert out["switches"][0]["add_player_id"] == 1010
    assert [h["name"] for h in plan(value="blk", spots=2)["holders"]] == ["Holder", "Guard"]
    # A player the season prices don't reach is never the drop, whatever his blocks.
    lanes.season = {GUARD: 30.0, BIG: 36.0}
    assert [h["name"] for h in plan(value="blk")["holders"]] == ["Guard"]


@pytest.mark.unit
def test_the_plan_s_board_and_matchup_are_drawn_from_our_copy_of_the_league(lanes, monkeypatch):
    lanes.scoring = CATEGORY
    totals = {k: 10.0 for k in CATEGORY.categories.keys}
    lanes.matchup = matchup([], scoring_format="categories", projected_categories=cats(totals, totals))

    async def matchup_values(scoring, margins, games):
        return fantasy._Valued({HOLDER: 1.0, GUARD: 1.0, BIG: 1.0, 10: 9.0, 11: 2.0}, "matchup", [], [])
    monkeypatch.setattr(fantasy, "_matchup_values", matchup_values)
    ours = object()
    plan(ours, value="matchup")
    assert lanes.board_from is ours and lanes.matchup_from is ours


@pytest.mark.unit
def test_the_matchup_value_needs_a_categories_league(lanes):
    out = plan(value="matchup")
    assert out["value_kind"] == "league" and any("points league" in n for n in out["notes"])


@pytest.mark.unit
def test_the_matchup_value_weighs_the_close_categories(lanes, monkeypatch):
    lanes.scoring = CATEGORY
    totals = {k: 10.0 for k in CATEGORY.categories.keys}
    opp = dict(totals, pts=10.5, blk=200.0)                          # points a dead heat, blocks long gone
    lanes.matchup = matchup([], scoring_format="categories", projected_categories=cats(totals, opp))
    seen = {}

    async def matchup_values(scoring, margins, games):
        seen.update(margins=margins, games=games)
        return fantasy._Valued({HOLDER: 1.0, GUARD: 1.0, BIG: 1.0, 10: 9.0, 11: 2.0}, "matchup",
                               [{"category": "pts", "label": "PTS", "margin": -0.5, "weight": 1.0}], [])
    monkeypatch.setattr(fantasy, "_matchup_values", matchup_values)
    out = plan(value="matchup")
    assert seen["margins"]["pts"] == (10.0, 10.5, True) and seen["games"] == 5 / 30
    assert out["weights"][0]["category"] == "pts" and out["switches"][0]["add_player_id"] == 1010


@pytest.mark.unit
def test_a_matchup_the_service_cant_weigh_is_an_error_never_a_plan(lanes, monkeypatch):
    """Rust plan step 5d: the matchup's weights and values are the features service's alone. When it
    can't answer, the tool ends in the service's error (the runner hands Dime that as the tool's
    result) and no plan is asked for on values worked out here."""
    lanes.scoring = CATEGORY
    totals = {k: 10.0 for k in CATEGORY.categories.keys}
    lanes.matchup = matchup([], scoring_format="categories", projected_categories=cats(totals, dict(totals, pts=10.5)))

    async def matchup_values(scoring, margins, games):
        raise optimizer_client.unavailable()
    monkeypatch.setattr(fantasy, "_matchup_values", matchup_values)
    monkeypatch.setattr(optimizer_client, "answer_plan", lambda *a, **k: pytest.fail("planned"))

    with pytest.raises(ServiceUnavailableError):
        plan(value="matchup")


@pytest.mark.unit
def test_a_provider_without_transactions_is_refused(lanes):
    lanes.transactions = False
    with pytest.raises(AppError, match="ESPN league"):
        plan()


@pytest.mark.unit
def test_the_pool_is_capped_to_the_best_under_the_value_plus_the_named(lanes, monkeypatch):
    lanes.pool = [fa(100 + i, "LAL", value=float(200 - i)) for i in range(100)]
    seen, original = {}, fantasy.lane_problem

    def lane_problem(board, holder_ids, pool, *rest):
        seen["pool"] = [f.player_id for f in pool]
        return original(board, holder_ids, pool[:3], *rest)
    monkeypatch.setattr(fantasy, "lane_problem", lane_problem)
    plan(candidates=[1199])
    assert len(seen["pool"]) == fantasy.POOL_CAP + 1 and seen["pool"][-1] == 199 and seen["pool"][0] == 100
    # A player a scheduled pickup brings in stays in the pool too: the plan's roster-to-be needs his games.
    lanes.pending = [PendingPickup(1, 29, date(2026, 11, 17), 198, None)]
    plan(candidates=[1199])
    assert len(seen["pool"]) == fantasy.POOL_CAP + 2 and seen["pool"][-2:] == [198, 199]


@pytest.mark.unit
def test_a_priced_pool_is_cut_on_the_best_night_ahead_not_on_the_average(lanes, monkeypatch):
    """A backup who starts tomorrow has a low average and a high price that night. Cut on the
    average he never reaches the prices; cut on the nights he is the first the planner sees."""
    slots = BASKETBALL.start_slots(["PG", "G", "UT1"])
    starter = fa(300, "LAL", value=5.0)                                              # 5 a game, 250 tomorrow
    idle = fa(301, "NYK", value=500.0)                                               # no game left to play
    waived = PoolPlayer(302, "FA 302", "LAL", slots, 5.0, 1, date(2026, 11, 18))     # his big night is before his waivers clear
    lanes.pool = [fa(100 + i, "LAL", value=float(200 - i)) for i in range(100)] + [starter, idle, waived]
    seen, original = {}, fantasy.lane_problem

    def lane_problem(board, holder_ids, pool, *rest):
        seen["pool"] = [f.player_id for f in pool]
        return original(board, holder_ids, pool[:3], *rest)
    monkeypatch.setattr(fantasy, "lane_problem", lane_problem)

    lanes.day_values = {300: (None, 250.0, 4.0), 302: (None, 240.0, 3.0)}
    out = plan()
    assert seen["pool"] == [300, *range(100, 179)]
    assert (1, 1300, 250.0) in [(r["day"], r["player_id"], r["value"]) for r in out["plan"]]

    # No nightly prices (a category league, no fresh projection): the cut is the average's, as it was.
    lanes.day_values = {}
    plan()
    assert seen["pool"] == [301, *range(100, 179)]


@pytest.mark.unit
def test_a_free_agents_night_is_his_price_that_night_else_his_average_and_nothing_on_a_day_off():
    days = [lane_day(0, "MIA"), lane_day(1, "LAL"), lane_day(2, "LAL")]
    f = fa(10, "LAL", value=22.0)
    assert pool_night(f, 0, days, None, {10: (9.0, 41.0, None)}) == 0.0       # his team is off, whatever the price
    assert pool_night(f, 1, days, None, {10: (9.0, 41.0, None)}) == 41.0
    assert pool_night(f, 2, days, None, {10: (9.0, 41.0, None)}) == 22.0      # no price that night: his average
    assert pool_night(f, 1, days) == 22.0
    # A value function answers for itself, and a hold scales the night it is on.
    assert pool_night(f, 1, days, {10: 3.0}, {10: (9.0, 41.0, None)}) == 3.0
    assert pool_night(f, 1, days, None, {10: (9.0, 41.0, None)}, LaneSteer({10: (1.0, 0.5, 1.0)}, {}, {})) == 20.5


@pytest.mark.unit
def test_dime_s_drop_evidence_is_the_engine_s_season_prices(monkeypatch):
    """The roster's rest-of-season prices off the pricing engine (`daily_actions_service.season_prices`,
    soft: {} when the service can't answer); no samples or projections since Rust plan step 7e."""
    asked = {}

    async def season_prices(league_info, espn_ids, *, context=None):
        asked.update(ids=list(espn_ids), context=context)
        return {11: 31.2}

    monkeypatch.setattr(fantasy, "season_prices", season_prices)

    found = asyncio.run(fantasy._evidence_for(ESPN, [11, 12]))

    assert found == DropEvidence(season={11: 31.2})
    assert asked == {"ids": [11, 12], "context": {"caller": "dime"}}
    yahoo = ESPN.model_copy(update={"provider": FantasyProvider.YAHOO})
    assert asyncio.run(fantasy._evidence_for(yahoo, [11])) is None           # a Yahoo roster has none


@pytest.mark.unit
def test_with_no_season_prices_dime_s_drop_falls_back_on_the_board_s_figures(monkeypatch):
    """A read that failed ({}) is no evidence, so no drop is weighed on it (evidence with no price
    would make every player "not the drop"): the board's figures stand, the engine's own when the
    board was priced."""
    async def season_prices(league_info, espn_ids, *, context=None):
        return {}

    monkeypatch.setattr(fantasy, "season_prices", season_prices)

    assert asyncio.run(fantasy._evidence_for(ESPN, [11, 12])) is None
    assert svc.weigh_drop(11, 6.0, "engine", None) == svc.DropValue(6.0, True)
    assert svc.weigh_drop(11, 6.0, "engine", DropEvidence(season={})) is None
