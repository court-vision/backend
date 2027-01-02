"""
services.drafts.draft_board_engine: the Draft lab's board worked out by the features service (Rust plan
steps 5a and 5d), with the reads stubbed (no database) and the service stood in for.

The backend sends one room's facts as the service takes them (`request_of`), lays the answer out in
rows (`response_of`: names, ESPN's ranks, the stored boards' moves, the order the room asked for),
and `DraftBoardService.get_board` is that trip. No Python works a board out: when the service isn't
set up, can't answer, or answers something that can't be laid out, the board is a 503
(`PRICING_UNAVAILABLE`). The numbers themselves are checked in the features repo
(`fantasy/tests/draft.rs`).
"""

import asyncio
import json
from datetime import date, datetime
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr
from structlog.testing import capture_logs
from typestry import features

from cv_core.errors import ServiceUnavailableError
from core.settings import settings
from db import base as db_base
from cv_core.db.models.nba.daily_rankings import BOARD_CATEGORIES, BOARD_POINTS
from services.drafts import draft_board_engine as engine
from services.drafts import draft_live
from services.numbers import optimizer_client as oc
from services.drafts.draft_board_service import BoardSession, DraftBoardService, _Picks, _Priors, _SeasonReads
from services.drafts.draft_in_season import DatedWeek, LiveInjury
from services.scoring.fantasy_weeks import SampleWeek
from services.scoring.category_rank import PoolRow
from services.scoring.models import StatLine
from services.scoring.resolver import resolve_scoring

from tests import features_standin
from tests.features_standin import unanswered

pytestmark = pytest.mark.unit

SEASON = "2026-27"
TODAY = date(2026, 12, 11)
WEMBY, GUARD, WING, ROOKIE, STRANGER, NEWCOMER = 1, 2, 3, 7, 8, 9
ENGINE = {"version": 1765267200000, "as_of": "2026-12-11", "built_at": "2026-12-11T08:00:20", "stored_run": "abc"}


def run(coro):
    return asyncio.run(coro)


def league(**overrides):
    base = dict(
        id=3, provider="espn", provider_league_id="1", season=2027, name="Made-up League",
        scoring_type="points", category_win_mode=None, categories=[],
        point_weights={"pts": 1.0, "reb": 1.2, "ejections": -3.0},
        matchup_periods={"period_count": 19, "playoff_team_count": 4},
        roster_slots={"PG": 1, "C": 1, "UT": 1, "BE": 2, "IR": 1}, position_limits={"C": 2},
        draft_settings={"pick_order": [1, 2, 3, 4]}, raw_settings={},
        settings_synced_at=datetime(2026, 8, 24, 12, 0, 0),
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def nine_cat():
    return [{"key": k, "label": k.upper(), "higher_is_better": k != "tov", "is_rate": k.endswith("_pct")}
            for k in ("fg_pct", "ft_pct", "fg3m", "pts", "reb", "ast", "stl", "blk", "tov")]


def row(pid, name, fpts, team, **stats) -> PoolRow:
    return PoolRow(id=pid, name=name, team=team, gp=60, line=StatLine.from_dict({**stats, "gp": 1.0}),
                   fpts_avg=fpts, fpts_total=round(fpts * 60, 1), espn_id=pid + 500, name_normalized=name.lower())


def facts(reads=None, ranks=None) -> engine.BoardFacts:
    """Wemby and a wing on a projection, a guard on his 2024-25 line, a rookie only ESPN ranks, and
    a player I drafted whom neither the pool nor ESPN carries. The wing is drafted by seat 2."""
    pool = {
        GUARD: row(GUARD, "Made-up Guard", 31.5, "T01", pts=18.0, reb=4.0, ast=7.0),
        WEMBY: row(WEMBY, "Victor Wembanyama", 55.2, None, pts=26.0, reb=11.0, blk=3.5),
        WING: row(WING, "Made-up Wing", 40.1, "T02", pts=22.0, reb=6.0),
    }
    return engine.BoardFacts(
        season=SEASON,
        picks=_Picks(session_picked=frozenset({WING, STRANGER}), session_mine=frozenset({STRANGER}),
                     session_unlisted=(7,), used_picks=(1, 2), keeper_picks=(),
                     seat_players={1: frozenset({STRANGER}), 2: frozenset({WING})}),
        priors=_Priors(
            pool=pool, source={GUARD: "baseline", WEMBY: "projection", WING: "projection"},
            value_season={GUARD: "2024-25"}, last_season_gp={GUARD: 61},
            projected_gp={WEMBY: 72, WING: None}, game_rates={WEMBY: (0.6, 0.05)},
            projections_as_of=date(2026, 10, 15), projection_source="espn",
        ),
        market={
            WEMBY: {"overall_rank": 2, "roto_rank": 1, "adp": 1.8, "auction_value": 62.0, "roto_auction_value": 70.0,
                    "default_position_id": 5, "eligible_slot_ids": [4, 9, 10, 11, 12, 13], "injury_status": "ACTIVE"},
            ROOKIE: {"overall_rank": 1, "roto_rank": None, "adp": None, "auction_value": None,
                     "roto_auction_value": None, "default_position_id": 1, "eligible_slot_ids": [0, 5, 11],
                     "injury_status": "OUT"},
            WING: {"overall_rank": 3, "roto_rank": 2, "adp": 3.4, "auction_value": 40.0, "roto_auction_value": None,
                   "default_position_id": None, "eligible_slot_ids": None, "injury_status": None},
        },
        market_as_of=date(2026, 10, 31),
        positions={WEMBY: "C", GUARD: "G", WING: "F", ROOKIE: "G", STRANGER: None},
        names={WEMBY: ("Victor Wembanyama", 501), GUARD: ("Made-up Guard", 502), WING: ("Made-up Wing", 503),
               ROOKIE: ("Made-up Rookie", 507), STRANGER: ("Made-up Stranger", None)},
        current_team={WEMBY: "SAS", WING: "T03", ROOKIE: "T04", STRANGER: "T05"},
        calendar=(
            DatedWeek(start=date(2026, 12, 7),
                      week=SampleWeek(number=8, days=(frozenset({"SAS", "T01"}), frozenset(), frozenset({"T02"})))),
        ),
        reads=reads, ranks=ranks,
    )


def stored_ranks() -> draft_live.StoredRanks:
    """The daily boards stored the morning of Dec 11, ESPN's points ranks among them."""
    espn = {WEMBY: draft_live.EspnNow(rank=1, value=65.0, since=date(2026, 12, 9), since_first_stored=False),
            GUARD: draft_live.EspnNow(rank=4, value=None, since=date(2026, 11, 20), since_first_stored=True)}
    boards = {BOARD_POINTS: draft_live.BoardRanks(moves={WEMBY: (1, 6), GUARD: (None, None)}, espn_as_of=TODAY,
                                                  espn=espn),
              BOARD_CATEGORIES: draft_live.BoardRanks()}
    return draft_live.StoredRanks(as_of=TODAY, day=date(2026, 12, 10), week=date(2026, 12, 4), boards=boards)


def in_season() -> engine.BoardFacts:
    """Dec 11: Wemby four games in, today's injury report, and this morning's stored boards."""
    return facts(_SeasonReads(
        first_day=TODAY, rows=[row(WEMBY, "Victor Wembanyama", 58.0, "SAS", pts=28.0, reb=12.0)],
        as_of=date(2026, 12, 10), injuries={GUARD: LiveInjury("DAY_TO_DAY", "Ankle"), WEMBY: LiveInjury("OUT", "Knee", date(2026, 12, 20))},
        calendar=facts().calendar,
    ), stored_ranks())


def session(**fields) -> BoardSession:
    base = dict(session_id=7, my_slot=1, rounds=5, league_size=4, draft_type="snake", draft_front=3,
                my_next_pick=4)
    base.update(fields)
    return BoardSession(**base)


# The caller's one known player and the seventh pick, whom nba.players doesn't have yet
LINEUP = {
    "seats": [{"slot": "PG", "holder": None}, {"slot": "C", "holder": {"player_id": STRANGER, "pick": None}},
              {"slot": "UT", "holder": {"player_id": None, "pick": 7}}],
    "overflow": [], "open": [{"slot": "PG", "count": 1}], "caps": [{"position": "C", "count": 1, "limit": 2}],
}


def valued(pid, cv_rank, value, source="projection", **fields) -> dict:
    """One valued player as the service answers him."""
    base = {
        "player_id": pid, "cv_rank": cv_rank, "available": True, "value": value, "season_value": value * 65,
        "value_source": source, "team": "SAS", "season_games": 65.0, "fpts_avg": value, "season_gp": None,
        "season_fpts_avg": None, "playoff": {"games": 13, "light": 4, "per_week": [3, 4, 3, 3]},
        "market_delta": None, "fit_value": None, "fit_rank": None, "availability": "likely", "cap_blocked": False,
        "room_rank": cv_rank, "room_score": 100.0 - cv_rank, "injury_status": None, "categories": None,
        "category_z": None, "score": None,
    }
    base.update(fields)
    return base


def answer(**fields) -> dict:
    """The service's answer for `facts()`: Wemby first, the drafted wing, then the guard."""
    base = {
        "players": [
            valued(WEMBY, 1, 55.2, market_delta=1, room_rank=1, room_score=1234.5),
            valued(WING, 2, 40.1, available=False, team="T03", room_rank=None, room_score=None, playoff=None),
            valued(GUARD, 3, 31.5, source="baseline", team="T01", room_rank=2, room_score=-12.0,
                   availability=None, injury_status="DAY_TO_DAY"),
        ],
        "market_only": [{"player_id": ROOKIE, "team": "T04", "playoff": None, "availability": "tossup",
                         "cap_blocked": False, "injury_status": "OUT"}],
        "recommendations": [{
            "player_id": WEMBY, "primary_position": "C", "value": 55.2, "season_value": 3588.0, "vorp": 1300.0,
            "score": 1234.5, "source": "cv", "market_rank": 2, "cv_rank": 1,
            "components": [
                {"key": "season_value", "label": "Season value", "value": 3588.0, "in_score": False,
                 "detail": "55.2 per game over a projected season"},
                {"key": "vorp", "label": "Value over replacement", "value": 1300.0, "in_score": True,
                 "detail": "replacement is 2288.0, the last starter in a 4-team league"},
            ],
            "reason": "+1300.0 over replacement; ESPN has him #2",
        }],
        "rank_source": "cv",
        "fit": None,
        "lineup": LINEUP,
        "congestion": {"benched_per_week": 0.0, "benched_season": 0.0, "sample_weeks": [8], "season_weeks": 1,
                       "slots": 3, "stacks": [{"team": "SAS", "count": 2, "player_ids": [1, 8]}], "no_team": [],
                       "evaluated": 2},
        "playoffs": {"weeks": [20, 21, 22, 23], "rounds": [[20, 21], [22, 23]], "label": "weeks 20-23",
                     "source": "espn_default", "weight": 2.0, "weights": [1.0, 2.0, 3.0, 4.0], "games_min": 11,
                     "games_max": 15, "games_mean": 13.2},
        "playoff_weight": 2.0,
        "in_season": None,
        "counts": {"pool": 3, "projection": 2, "baseline": 1},
        "engine": None,
        "ms": 4.2,
    }
    base.update(fields)
    return base


# ---- the request -------------------------------------------------------------------------------


def test_a_room_goes_as_the_service_takes_it():
    scoring = resolve_scoring(league())
    body = engine.request_of(scoring, frozenset({GUARD}), frozenset(), facts(), session(punts=("tov",)))

    features_standin.heard(features.DRAFT_BOARD, body)       # nothing in it the service doesn't take
    assert body["season"] == SEASON and body["first_day"] is None and body["live_injury"] is None
    assert body["calendar"] == [{"number": 8, "start": "2026-12-07", "days": [["SAS", "T01"], [], ["T02"]]}]
    assert body["league"] == {
        "format": "points",
        # the league's own weights in its order, less the one no stat line carries
        "weights": [("pts", 1.0), ("reb", 1.2)],
        "default_weights": [(k, float(w)) for k, w in scoring_defaults().items()],
        "categories": [],
        "league_size": 4, "rounds": 5,
        "roster_slots": [("PG", 1), ("C", 1), ("UT", 1), ("BE", 2), ("IR", 1)],
        "position_limits": {"C": 2},
        "provider": "espn",
        "matchup_periods": {"period_count": 19, "playoff_team_count": 4},
        "playoff_weight": 2.0,
    }
    # the pool in its own order; a baseline row carries its stored points per game, a projection's
    # is the service's to work out
    players = {p["player_id"]: p for p in body["players"]}
    assert [p["player_id"] for p in body["players"]] == [GUARD, WEMBY, WING]
    assert players[GUARD]["source"] == "baseline" and players[GUARD]["fpts_avg"] == 31.5
    assert players[WEMBY]["source"] == "projection" and players[WEMBY]["fpts_avg"] is None
    assert (players[WEMBY]["projected_gp"], players[WEMBY]["dd_rate"], players[WEMBY]["td_rate"]) == (72, 0.6, 0.05)
    assert players[WING]["projected_gp"] is None and players[WING]["dd_rate"] is None
    assert players[WEMBY]["line"]["blk"] == 3.5 and players[WEMBY]["line"]["gp"] == 1.0
    assert players[GUARD]["team"] == "T01" and players[WEMBY]["team"] is None
    assert body["season_rows"] == []
    # ESPN's players first, in its order, then everyone else known
    people = {p["player_id"]: p for p in body["people"]}
    assert [p["player_id"] for p in body["people"]] == [WEMBY, ROOKIE, WING, GUARD, STRANGER]
    assert people[WEMBY] == {
        "player_id": WEMBY, "current_team": "SAS", "coarse": "C", "in_market": True, "rank": 2,
        "adp": 1.8, "primary": "C", "slots": ["C", "PF/C", "F/C", "UT"], "injury": None,
    }
    assert people[ROOKIE]["injury"] == "OUT" and people[ROOKIE]["primary"] == "PG"
    assert people[GUARD] == {
        "player_id": GUARD, "current_team": None, "coarse": "G", "in_market": False, "rank": None,
        "adp": None, "primary": None, "slots": None, "injury": None,
    }
    # the caller's picks joined with the room's own
    assert body["room"] == {
        "my_slot": 1, "punts": ["tov"], "rank_source": "cv", "has_market": True, "front": 3, "my_next_pick": 4,
        "picked": [GUARD, WING, STRANGER], "mine": [STRANGER], "unlisted": [7],
        "seats": {"1": [STRANGER], "2": [WING]},
    }


def scoring_defaults():
    from services.scoring.points import DEFAULT_POINTS
    return DEFAULT_POINTS.weights


def test_a_category_room_sends_its_categories_and_no_weights():
    scoring = resolve_scoring(league(scoring_type="categories", category_win_mode="each_category",
                                     categories=nine_cat(), provider="yahoo"))
    body = engine.request_of(scoring, frozenset(), frozenset(), facts(), session())

    assert body["league"]["format"] == "categories" and body["league"]["weights"] == []
    assert body["league"]["provider"] == "yahoo"
    cats = {c["key"]: c for c in body["league"]["categories"]}
    assert list(cats) == ["fg_pct", "ft_pct", "fg3m", "pts", "reb", "ast", "stl", "blk", "tov"]
    assert cats["fg_pct"] == {"key": "fg_pct", "label": "FG_PCT", "higher_is_better": True, "numerator": "fgm",
                              "denominator": "fga"}
    assert cats["tov"] == {"key": "tov", "label": "TOV", "higher_is_better": False, "numerator": None,
                           "denominator": None}
    # a category league drafts off ESPN's roto board, the standard one where it ranks nobody
    people = {p["player_id"]: p for p in body["people"]}
    assert people[WEMBY]["rank"] == 1 and people[ROOKIE]["rank"] == 1 and people[WING]["rank"] == 2

    roto = resolve_scoring(league(scoring_type="roto", categories=nine_cat()), roto=True)
    assert engine.request_of(roto, frozenset(), frozenset(), facts(), session())["league"]["format"] == "roto"


def test_in_season_the_request_carries_this_season_and_today():
    body = engine.request_of(resolve_scoring(league()), frozenset(), frozenset(), in_season(), session())

    json.dumps(body, allow_nan=False)
    assert body["first_day"] == "2026-12-11"
    assert body["live_injury"] == {str(GUARD): "DAY_TO_DAY", str(WEMBY): "OUT"}
    [season] = body["season_rows"]
    assert (season["player_id"], season["gp"], season["fpts_avg"], season["team"]) == (WEMBY, 60, 58.0, "SAS")
    assert season["line"]["pts"] == 28.0
    # ESPN's rank is this morning's, not the snapshot's: 1 for Wemby's 2, one for the guard it never
    # carried, none for the rookie it had first
    people = {p["player_id"]: p for p in body["people"]}
    assert [people[pid]["rank"] for pid in (WEMBY, GUARD, ROOKIE)] == [1, 4, None]


# ---- the answer --------------------------------------------------------------------------------


def test_the_answer_is_laid_out_in_rows():
    scoring = resolve_scoring(league())
    resp = engine.response_of(scoring, frozenset(), frozenset(), facts(), session(), answer())

    # an ESPN league: the rows on ESPN's board, the rookie nothing values at his ESPN rank, the
    # guard ESPN doesn't rank after everyone it does. The drafted wing is off it.
    assert [(r.player_id, r.board_rank) for r in resp.data] == [(ROOKIE, 1), (WEMBY, 2), (GUARD, None)]
    by_id = {r.player_id: r for r in resp.data}
    wemby = by_id[WEMBY]
    assert (wemby.name, wemby.espn_id, wemby.team, wemby.position) == ("Victor Wembanyama", 501, "SAS", "C")
    assert (wemby.primary_position, wemby.positions) == ("C", ["C", "PF/C", "F/C", "UT"])
    assert (wemby.cv_rank, wemby.value, wemby.value_source, wemby.season_games) == (1, 55.2, "projection", 65.0)
    assert (wemby.season_value, wemby.over) == (None, None)     # a game is worth the same to everybody
    assert (wemby.market_rank, wemby.adp, wemby.auction_value, wemby.market_delta) == (2, 1.8, 62.0, 1)
    assert (wemby.playoff_games, wemby.playoff_light_games, wemby.playoff_games_by_week) == (13, 4, [3, 4, 3, 3])
    assert (wemby.projected_gp, wemby.last_season_gp, wemby.value_season) == (72, None, None)
    assert (wemby.room_rank, wemby.room_score, wemby.availability) == (1, 1234.5, "likely")
    assert wemby.rank_reason is None and wemby.move_1d is None
    guard = by_id[GUARD]
    assert (guard.value_source, guard.value_season, guard.last_season_gp) == ("baseline", "2024-25", 61)
    assert (guard.market_rank, guard.adp, guard.injury_status) == (None, None, "DAY_TO_DAY")
    rookie = by_id[ROOKIE]
    assert (rookie.value, rookie.value_source, rookie.cv_rank, rookie.market_rank) == (None, "market", None, 1)
    assert (rookie.team, rookie.injury_status, rookie.availability) == ("T04", "OUT", "tossup")

    # the card names him in front of the sentence the service wrote
    [card] = resp.recommendations
    assert card.name == "Victor Wembanyama"
    assert card.reason == "Victor Wembanyama: +1300.0 over replacement; ESPN has him #2"
    assert [c.key for c in card.components] == ["season_value", "vorp"]

    # my roster: a drafted player neither the pool nor ESPN carries is still on it
    assert [(e.player_id, e.value, e.value_source, e.team) for e in resp.roster] == [
        (STRANGER, None, "baseline", "T05")]

    meta = resp.meta
    assert (meta.pool_size, meta.available, meta.market_only_count) == (3, 3, 1)
    assert (meta.projection_count, meta.baseline_count) == (2, 1)
    assert (meta.rank_basis, meta.rank_basis_reason, meta.rank_source) == ("espn", "espn_league", "cv")
    assert (meta.format, meta.value_kind, meta.market_rank_type) == ("points", "fpts", "standard")
    assert (meta.league_size, meta.position_limits, meta.position_source) == (4, {"C": 2}, "espn")
    assert (meta.projections_as_of, meta.market_as_of, meta.projection_source) == (
        date(2026, 10, 15), date(2026, 10, 31), "espn")
    assert meta.congestion.stacks[0].player_ids == [1, 8] and meta.congestion.evaluated == 2
    assert meta.lineup.model_dump() == LINEUP
    assert meta.playoffs.label == "weeks 20-23" and meta.playoffs.games_mean == 13.2
    assert meta.in_season is None and meta.live_ranks is None and meta.category_need == []
    assert "3 available of 4" in resp.message


def test_the_callers_own_picks_come_off_the_board_and_onto_the_roster():
    # the stateless board names its picks itself: Wemby mine, the rookie mine too
    resp = engine.response_of(resolve_scoring(league()), frozenset({WEMBY}), frozenset({WEMBY, ROOKIE}), facts(),
                              session(), answer())

    assert [r.player_id for r in resp.data] == [GUARD]
    assert [(e.player_id, e.value, e.value_source) for e in resp.roster] == [
        (WEMBY, 55.2, "projection"), (ROOKIE, None, "market"), (STRANGER, None, "baseline")]


def test_my_roster_says_what_a_board_row_says():
    """His games and, in a category league, his line: he is off the board, so nothing else has them."""
    scoring = resolve_scoring(league(scoring_type="categories", category_win_mode="each_category",
                                     categories=nine_cat()))
    line = {"pts": 26.0, "blk": 3.5}
    resp = engine.response_of(scoring, frozenset({WEMBY}), frozenset({WEMBY}), facts(), session(),
                              answer(players=[valued(WEMBY, 1, 11.4, categories=line)], market_only=[], recommendations=[]))
    wemby = next(e for e in resp.roster if e.player_id == WEMBY)
    assert (wemby.projected_gp, wemby.categories) == (72, line)


def test_the_room_asks_for_its_own_order():
    scoring = resolve_scoring(league())
    cv = engine.response_of(scoring, frozenset(), frozenset(), facts(), session(board_source="cv"), answer())
    assert [(r.player_id, r.board_rank) for r in cv.data] == [(WEMBY, 1), (GUARD, 3), (ROOKIE, None)]

    mine = engine.response_of(scoring, frozenset(), frozenset(), facts(), session(board_source="my_team"), answer())
    assert [(r.player_id, r.board_rank) for r in mine.data] == [(WEMBY, 1), (GUARD, 2), (ROOKIE, None)]
    assert mine.meta.rank_basis == "my_team"


def test_in_season_the_rows_carry_the_stored_boards_and_a_reason():
    found = answer(
        players=[
            valued(WEMBY, 1, 57.0, source="live", season_gp=4, season_fpts_avg=58.0, market_delta=0,
                   live_parts={"season_minutes": 33.0, "recent_minutes": 34.0,
                               "known": {"out_next": True, "out_for_season": False, "return_date": "2026-12-20"}}),
            valued(WING, 2, 40.1, available=False),
            valued(GUARD, 3, 30.0, source="live", injury_status="DAY_TO_DAY"),
        ],
        in_season={"games_from": "2026-12-11", "model": "three-part-1", "live_as_of": "2026-12-11",
                   "live_version": "c9", "live": 2, "prior_games": 10, "blended": 1, "season_only": 0,
                   "injured_since_projection": 0},
        engine=ENGINE,
    )
    resp = engine.response_of(resolve_scoring(league()), frozenset(), frozenset(), in_season(),
                              session(), found)

    by_id = {r.player_id: r for r in resp.data}
    wemby = by_id[WEMBY]
    # ESPN's rank and auction value this morning, with the day the rank became it
    assert (wemby.market_rank, wemby.auction_value, wemby.espn_rank_since) == (1, 65.0, date(2026, 12, 9))
    assert (wemby.move_1d, wemby.move_7d) == (1, 6)
    assert wemby.rank_reason == "Out until about Dec 20 (ESPN's estimate): Knee"
    assert (wemby.value_source, wemby.season_gp, wemby.season_fpts_avg) == ("live", 4, 58.0)
    # the live projection's line is this season's, whatever season the baseline was
    assert by_id[GUARD].value_season is None and by_id[GUARD].espn_rank_since_first_stored is True
    # the rookie has no rank this morning: he trails the board
    assert [r.player_id for r in resp.data] == [WEMBY, GUARD, ROOKIE]
    season = resp.meta.in_season
    assert (season.games_from, season.model, season.live_as_of, season.live) == (TODAY, "three-part-1", TODAY, 2)
    assert (season.season_as_of, season.injured, season.blended) == (date(2026, 12, 10), 2, 1)
    assert resp.meta.live_ranks.board == "points" and resp.meta.live_ranks.espn_as_of == TODAY


def test_a_category_board_carries_its_needs_and_punts():
    fit = {"needs": [{"key": "blk", "label": "BLK", "mine": 1.5, "pace": 0.4, "need": -1.1, "weight": 0.725,
                      "punted": False, "my_rank": 1, "seats": 4},
                     {"key": "tov", "label": "TOV", "mine": 0.0, "pace": 0.1, "need": 0.0, "weight": 0.0,
                      "punted": True, "my_rank": None, "seats": None}],
           "punts": ["tov"], "pace_source": "seats", "seats_drafted": 4}
    scoring = resolve_scoring(league(scoring_type="categories", category_win_mode="each_category",
                                     categories=nine_cat()))
    resp = engine.response_of(scoring, frozenset(), frozenset(), facts(), session(punts=("tov", "nope")),
                              answer(fit=fit))

    assert resp.meta.punts == ["tov"] and resp.meta.pace_source == "seats" and resp.meta.seats_drafted == 4
    assert [(n.key, n.punted, n.my_rank) for n in resp.meta.category_need] == [("blk", False, 1), ("tov", True, None)]
    assert [c.key for c in resp.meta.categories][:2] == ["fg_pct", "ft_pct"]
    assert resp.meta.market_rank_type == "roto" and resp.meta.value_kind == "cat_value"


# ---- the whole trip ----------------------------------------------------------------------------


@pytest.fixture
def service(monkeypatch):
    """The service set up, and the reads stubbed."""
    monkeypatch.setattr(settings, "features_token", SecretStr("t0ken"))
    monkeypatch.setattr(oc, "FEATURES_SERVER_ENDPOINT", "http://features.test:8080")

    async def run_db(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(db_base, "run_db", run_db)
    monkeypatch.setattr(engine, "fetch_facts", lambda my_ids, session_id=None, *, sport: facts())
    return monkeypatch


def board(**kwargs):
    return run(DraftBoardService.get_board(resolve_scoring(league()), session=BoardSession(session_id=7, my_slot=1,
                                                                                         league_size=4, rounds=5),
                                           **kwargs))


def test_the_board_is_the_services_answer(service, measured):
    asked = features_standin.stand_in(service, {features.DRAFT_BOARD: answer()})
    resp = board()

    [(route, payload)] = asked
    assert route is features.DRAFT_BOARD
    # where the draft has got to is worked out from the room's picks before the service is asked
    assert (payload["room"]["front"], payload["room"]["my_next_pick"]) == (3, 8)
    assert [r.player_id for r in resp.data] == [ROOKIE, WEMBY, GUARD]
    assert resp.meta.session_id == 7 and unanswered(measured) == []


def test_a_player_only_the_engine_carries_is_read_and_asked_about_again(service):
    found = answer()
    found["players"].append(valued(NEWCOMER, 4, 12.0, source="live", team="T09", room_rank=3, room_score=-40.0))
    asked = features_standin.stand_in(service, {features.DRAFT_BOARD: found})
    read = []

    def read_people(wanted):
        read.append(set(wanted))
        return {NEWCOMER: "F"}, {NEWCOMER: ("Made-up Newcomer", 509)}, {NEWCOMER: "T09"}

    service.setattr(DraftBoardService, "_read_people", staticmethod(read_people))
    resp = board()

    assert read == [{NEWCOMER}]
    # the first ask didn't know him; the second carries his position and team, so the service
    # can hold him to a position cap and seat him
    first, second = ({person["player_id"]: person for person in payload["people"]} for _, payload in asked)
    assert NEWCOMER not in first
    assert (second[NEWCOMER]["coarse"], second[NEWCOMER]["current_team"]) == ("F", "T09")
    newcomer = {r.player_id: r for r in resp.data}[NEWCOMER]
    assert (newcomer.name, newcomer.espn_id, newcomer.position, newcomer.team) == ("Made-up Newcomer", 509, "F", "T09")


def test_a_player_nobody_can_name_is_left_off_without_a_second_ask(service):
    found = answer()
    found["players"].append(valued(NEWCOMER, 4, 12.0, source="live", team="T09", room_rank=3, room_score=-40.0))
    asked = features_standin.stand_in(service, {features.DRAFT_BOARD: found})
    service.setattr(DraftBoardService, "_read_people", staticmethod(lambda wanted: ({}, {}, {})))
    resp = board()

    assert len(asked) == 1
    assert NEWCOMER not in {r.player_id for r in resp.data}


def no_board(logs, measured):
    """What a board nobody could work out leaves behind: one logged failure, with the room it was
    for, and one failed question for the dashboard."""
    [failure] = [entry for entry in logs if entry["event"] == "optimizer_answer_failed"]
    assert (failure["endpoint"], failure["session_id"]) == ("draft_board", 7)
    assert unanswered(measured) == [("draft_board", "failed")]
    return failure


@pytest.mark.parametrize("bad_id", ["9", None, True, 9.5])
def test_a_second_answer_is_checked_like_the_first(service, bad_id, measured):
    """The second ask's answer is held to the contract like the first: a row whose id is no whole
    number fails the board, where a name lookup would have dropped the row without a word."""
    first = answer()
    first["players"].append(valued(NEWCOMER, 4, 12.0, source="live", team="T09", room_rank=3, room_score=-40.0))
    second = answer()
    second["players"].append(valued(NEWCOMER, 4, 12.0, source="live", team="T09", room_rank=3, room_score=-40.0))
    second["market_only"].append({"player_id": bad_id, "team": None, "playoff": None, "availability": None,
                                  "cap_blocked": False, "injury_status": None})
    answers = [first, second]
    features_standin.says(service, lambda body: answers.pop(0))
    service.setattr(DraftBoardService, "_read_people", staticmethod(
        lambda wanted: ({NEWCOMER: "F"}, {NEWCOMER: ("Made-up Newcomer", 509)}, {NEWCOMER: "T09"})))
    with capture_logs() as logs, pytest.raises(ServiceUnavailableError) as raised:
        board()

    assert answers == []
    assert (raised.value.error_code, raised.value.status_code) == ("PRICING_UNAVAILABLE", 503)
    no_board(logs, measured)


@pytest.mark.parametrize("failure", [
    httpx.ConnectError("no route"),
    httpx.ReadTimeout("slow"),
    httpx.HTTPStatusError("503", request=httpx.Request("POST", "http://features.test/v1/draft/board"),
                          response=httpx.Response(503, json={"error": "an in-season board needs the engine's state"})),
    # a question the service refuses as malformed is the backend's own mistake, not the user's
    httpx.HTTPStatusError("400", request=httpx.Request("POST", "http://features.test/v1/draft/board"),
                          response=httpx.Response(400, json={"error": "no", "code": "DRAFT_BAD_REQUEST"})),
])
def test_a_board_the_service_cant_answer_is_an_error(service, failure, measured):
    features_standin.stand_in(service, {features.DRAFT_BOARD: failure})
    with capture_logs() as logs, pytest.raises(ServiceUnavailableError) as raised:
        board()

    assert (raised.value.error_code, raised.value.status_code) == ("PRICING_UNAVAILABLE", 503)
    no_board(logs, measured)


@pytest.mark.parametrize("broken", [
    {"players": None},                                  # not a board at all
    {"recommendations": [{"player_id": WEMBY}]},        # a card without its terms
    {"congestion": {"benched_per_week": 0.0}},          # a part without its fields
    {"lineup": None},                                   # a part missing
    {"market_only": [{"player_id": "1"}]},              # an id that is no number
    {"players": [{"cv_rank": 1, "value": 55.2}]},       # a row that names nobody
    {"players": ["Victor Wembanyama"]},                 # a row that is no row
])
def test_an_answer_that_cant_be_laid_out_is_an_error(service, broken, measured):
    features_standin.says(service, answer(**broken))
    with capture_logs() as logs, pytest.raises(ServiceUnavailableError) as raised:
        board()

    assert (raised.value.error_code, raised.value.status_code) == ("PRICING_UNAVAILABLE", 503)
    no_board(logs, measured)


def test_without_the_service_the_board_is_an_error_and_nothing_is_asked(service, measured):
    service.setattr(oc, "FEATURES_SERVER_ENDPOINT", "")
    features_standin.stand_in(service, {})

    with capture_logs() as logs, pytest.raises(ServiceUnavailableError) as raised:
        board()

    assert (raised.value.error_code, raised.value.status_code) == ("PRICING_UNAVAILABLE", 503)
    assert "isn't set up" in no_board(logs, measured)["detail"]


# ---- the stand-in the room tests read a board from, by hand -------------------------------------


def standin_board(scoring=None, room=None, picked=frozenset(), mine=frozenset()):
    scoring = scoring or resolve_scoring(league())
    body = features_standin.heard(features.DRAFT_BOARD,
                                  engine.request_of(scoring, picked, mine, facts(), room or session()))
    return body, features_standin.answered(features.DRAFT_BOARD, features_standin.draft_board(body))


def test_the_stand_in_values_a_pool_by_the_points_its_rows_carry():
    """`tests.features_standin.draft_board`: the guard's stored 31.5 a game, then the two
    projections on their lines' points (26.0 and 22.0), which the real service scores itself."""
    _, found = standin_board()

    assert [(p["player_id"], p["cv_rank"], p["value"], p["value_source"]) for p in found["players"]] == [
        (GUARD, 1, 31.5, "baseline"), (WEMBY, 2, 26.0, "projection"), (WING, 3, 22.0, "projection")]
    by_id = {p["player_id"]: p for p in found["players"]}
    # the wing is drafted (seat 2): off the room's ladder, still on the big board
    assert by_id[WING]["available"] is False and by_id[WING]["room_rank"] is None
    assert (by_id[GUARD]["room_rank"], by_id[WEMBY]["room_rank"]) == (1, 2)
    # a season is his projected games, 70 with none
    assert (by_id[WEMBY]["season_games"], by_id[WEMBY]["season_value"]) == (72.0, 1872.0)
    assert (by_id[GUARD]["season_games"], by_id[GUARD]["season_value"]) == (70.0, 2205.0)
    # ESPN has Wemby second and he is second here; the guard ESPN doesn't rank
    assert (by_id[WEMBY]["market_delta"], by_id[GUARD]["market_delta"]) == (0, None)
    # where he plays now, else his pool row's team
    assert (by_id[WEMBY]["team"], by_id[GUARD]["team"], by_id[WING]["team"]) == ("SAS", "T01", "T03")
    # my next pick is 4: ADP 1.8 is gone by then, and nobody says when the guard goes
    assert (by_id[WEMBY]["availability"], by_id[GUARD]["availability"]) == ("gone", None)
    # the rookie only ESPN ranks has no value
    assert found["market_only"] == [{"player_id": ROOKIE, "team": "T04", "playoff": None, "availability": "gone",
                                     "cap_blocked": False, "injury_status": "OUT"}]
    assert [(c["player_id"], c["score"], c["source"]) for c in found["recommendations"]] == [
        (GUARD, 2205.0, "cv"), (WEMBY, 1872.0, "cv")]
    for card in found["recommendations"]:
        assert sum(c["value"] for c in card["components"] if c["in_score"]) == card["score"]
    assert found["counts"] == {"pool": 3, "projection": 2, "baseline": 1}
    assert found["fit"] is None and found["in_season"] is None and found["rank_source"] == "cv"
    # three starting seats, the one week sent, and the one player of mine on a team
    assert found["congestion"] == {"benched_per_week": 0.0, "benched_season": 0.0, "sample_weeks": [8],
                                   "season_weeks": 1, "slots": 3, "stacks": [], "no_team": [], "evaluated": 2}


def test_the_stand_in_holds_me_to_a_cap_and_orders_the_cards_as_the_room_asks():
    # a league that rosters no centre at all: Wemby is one too many
    capped = SimpleNamespace(**{**vars(league()), "position_limits": {"C": 0}})
    _, found = standin_board(resolve_scoring(capped))
    by_id = {p["player_id"]: p for p in found["players"]}
    assert by_id[WEMBY]["cap_blocked"] is True and by_id[WEMBY]["room_rank"] is None
    assert [c["player_id"] for c in found["recommendations"]] == [GUARD]

    # ESPN's order: Wemby (ESPN's second) before the guard it doesn't rank
    _, espn = standin_board(room=session(rank_source="espn"))
    assert espn["rank_source"] == "espn"
    assert [(c["player_id"], c["source"]) for c in espn["recommendations"]] == [(WEMBY, "espn"), (GUARD, "espn")]


def test_the_stand_in_reads_a_category_room_off_its_seats():
    scoring = resolve_scoring(league(scoring_type="categories", category_win_mode="each_category",
                                     categories=nine_cat()))
    # my seat (1) holds a player no line values; seat 2 holds the wing (22 points, 6 rebounds)
    _, found = standin_board(scoring, room=session(punts=("tov", "nope")))

    fit = found["fit"]
    assert (fit["punts"], fit["pace_source"], fit["seats_drafted"]) == (["tov"], "seats", 1)
    needs = {n["key"]: n for n in fit["needs"]}
    assert needs["pts"] == {"key": "pts", "label": "PTS", "mine": 0.0, "pace": 22.0, "need": 22.0, "weight": 1.0,
                            "punted": False, "my_rank": 2, "seats": 2}
    # fewer turnovers is better: level with a seat that has none either
    assert (needs["tov"]["punted"], needs["tov"]["weight"], needs["tov"]["my_rank"]) == (True, 0.0, 1)
    assert all(p["fit_value"] == p["value"] for p in found["players"])

    # before anybody else drafts there is no seat to pace against
    alone = engine.BoardFacts(**{**vars(facts()), "picks": _Picks()})
    body = engine.request_of(scoring, frozenset(), frozenset(), alone, session())
    opening = features_standin.draft_board(body)["fit"]
    assert (opening["pace_source"], opening["seats_drafted"]) == ("tier", 0)
    assert all(n["my_rank"] is None and n["seats"] is None for n in opening["needs"])


def test_the_stand_in_says_a_board_is_in_season_and_shows_this_seasons_games():
    body = engine.request_of(resolve_scoring(league()), frozenset(), frozenset(), in_season(), session())
    found = features_standin.draft_board(body)

    by_id = {p["player_id"]: p for p in found["players"]}
    # the values are the pool's still; this season's games sit beside them
    assert (by_id[WEMBY]["value"], by_id[WEMBY]["season_gp"], by_id[WEMBY]["season_fpts_avg"]) == (26.0, 60, 58.0)
    assert by_id[GUARD]["season_gp"] is None and by_id[GUARD]["injury_status"] == "DAY_TO_DAY"
    assert found["in_season"]["games_from"] == "2026-12-11" and found["in_season"]["blended"] == 1


def test_the_stand_ins_answer_is_laid_out_as_a_board(service):
    asked = features_standin.serve(service, {features.DRAFT_BOARD: features_standin.draft_board})

    resp = board()

    [(route, payload)] = asked
    assert route is features.DRAFT_BOARD and payload["room"]["my_next_pick"] == 8
    # an ESPN league: the rookie at his ESPN rank, Wemby at his, the guard ESPN doesn't rank last
    assert [(r.player_id, r.value, r.cv_rank) for r in resp.data] == [
        (ROOKIE, None, None), (WEMBY, 26.0, 2), (GUARD, 31.5, 1)]
    assert [(c.player_id, c.name) for c in resp.recommendations] == [
        (GUARD, "Made-up Guard"), (WEMBY, "Victor Wembanyama")]
    assert resp.recommendations[0].reason == "Made-up Guard: +2205.0 over replacement"
