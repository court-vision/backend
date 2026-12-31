"""The recap over a real draft: the captured 52 picks, sent to the features service and laid out.

Reuses the replay league's fixtures, so nothing here invents a draft: the picks are the ones ESPN
recorded (`tests/fixtures/draft_replay_4team_13round.json`) and the seats are the ones that made
them.

No Python works a recap out since Rust plan step 5d, and no Rust binary runs here, so a stand-in
answers for the service (`tests.features_standin.draft_recap`: a player's value is his stored
points per game, worked by hand). What is pinned here is the backend's half over a real database:
the request carries the room as it is stored (its picks, the board it drafted off, whose board
grades the seats), the answer comes back on the room's own rows, and a recap the service can't
work out is an error. The recap's arithmetic is checked in the features repo
(`fantasy/tests/recap.rs`).

The capture's board is deliberately monotone (stored points per game descend with draft order),
so the plain replay is a par draft: every seat took exactly the player ranked at its pick.
"""

import copy
from datetime import date, datetime

import httpx
import pytest
from typestry import features

from api import deps
from core.settings import settings
from cv_core import schedule_service
from cv_core.errors import ServiceUnavailableError
from cv_core.db.models.leagues import League
from cv_core.db.models.nba.daily_rankings import BOARD_POINTS, SOURCE_ESPN, DailyRanking
from cv_core.db.models.nba.draft_market import DraftMarket
from db.base import db
from db.models.drafts import DraftSession
from schemas.draft import DraftPickCreate
from services.drafts.draft_recap_service import DraftRecapService
from services.drafts.draft_service import DraftService
from services.scoring.category_value import default_category_defs
from services.scoring.resolver import resolve_scoring

from tests import features_standin
from tests.integration.test_draft_replay_integration import (  # noqa: F401  (fixtures)
    MY_SLOT,
    _open_room,
    _record,
    board_players,
    league,
    team,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture
def asked(monkeypatch):
    """The features service, stood in for. What it was asked, in order."""
    return features_standin.serve(monkeypatch, {features.DRAFT_RECAP: features_standin.draft_recap})


async def _recap(session_id, user_id):
    """The route's own dependency, run against the database, then the route's own call."""
    ctx = deps._owned_session(session_id, user_id)
    return await DraftRecapService.get_recap(resolve_scoring(ctx.league), ctx)


async def _replay_all(team, replay, board_players, picks=None):
    session = await _open_room(team, replay)
    for pick in picks or replay["picks"]:
        await _record(session.id, pick, board_players, replay)
    return session


def _swapped(replay, count=None):
    """The capture with its first and last player changing places: a reach and a steal."""
    picks = copy.deepcopy(replay["picks"][:count])
    first, last = picks[0]["espn_player_id"], picks[-1]["espn_player_id"]
    picks[0]["espn_player_id"], picks[-1]["espn_player_id"] = last, first
    return picks


# ---- what the service is asked -------------------------------------------------------------------


async def test_the_captured_draft_is_sent_pick_for_pick(team, board_players, replay, asked):
    session = await _replay_all(team, replay, board_players)

    await _recap(session.id, team.user_id)

    [(route, body)] = asked                        # one room, one ask
    assert route is features.DRAFT_RECAP
    order, mine = replay["pick_order"], replay["pick_order"][MY_SLOT - 1]
    assert [p["overall_pick"] for p in body["picks"]] == [p["overall"] for p in replay["picks"]]
    assert [order[p["slot"] - 1] for p in body["picks"]] == [p["team"] for p in replay["picks"]]
    assert [p["by_me"] for p in body["picks"]] == [p["team"] == mine for p in replay["picks"]]
    assert [p["player_id"] for p in body["picks"]] == [board_players[p["espn_player_id"]] for p in replay["picks"]]
    assert all(p["bid"] is None for p in body["picks"])
    # A snake in an ESPN league whose snapshot prices nobody (the fixture's auction values are all
    # null): the seats can only be graded on CV's board
    assert (body["draft_type"], body["grade_basis"]) == ("snake", "cv")


async def test_the_board_the_room_drafted_off_goes_with_the_picks(team, board_players, replay, asked, league):
    session = await _replay_all(team, replay, board_players)

    await _recap(session.id, team.user_id)

    board = asked[0][1]["board"]
    assert (board["league"]["format"], board["league"]["provider"]) == ("points", "espn")
    assert (board["league"]["league_size"], board["league"]["rounds"]) == (4, 13)
    assert dict(board["league"]["weights"]) == league.point_weights
    assert board["league"]["position_limits"] == {"C": 3}
    # the pool: every stored season line, each with the points per game stored for him
    pool = {p["player_id"]: p for p in board["players"]}
    assert set(pool) == set(board_players.values())
    # (the last one stored 671 points over 70 games)
    assert [pool[900_001 + i]["fpts_avg"] for i in (0, 1, 51)] == [30.0, 29.6, round(671 / 70, 2)]
    assert pool[900_001]["line"]["reb"] == 5.0 and pool[900_001]["source"] == "baseline"
    # ESPN's board as the snapshot stores it: a rank and an ADP for everyone, a price for nobody
    people = {p["player_id"]: p for p in board["people"]}
    for pick in replay["picks"]:
        person = people[board_players[pick["espn_player_id"]]]
        assert (person["rank"], person["adp"], person["auction"]) == (pick["overall"], float(pick["overall"]), None)
    # the room: whose seat is the user's, and who sits where
    assert board["room"]["my_slot"] == MY_SLOT
    seats = {int(seat): ids for seat, ids in board["room"]["seats"].items()}
    assert sorted(seats) == [1, 2, 3, 4] and all(len(ids) == 13 for ids in seats.values())
    assert seats[MY_SLOT] == sorted(
        board_players[p["espn_player_id"]] for p in replay["picks"] if p["team"] == replay["pick_order"][MY_SLOT - 1]
    )


async def test_an_espn_room_sends_espns_prices_and_asks_for_grades_on_them(team, board_players, replay, asked):
    DraftMarket.update(auction_value=100 - DraftMarket.overall_rank).execute()
    session = await _replay_all(team, replay, board_players)

    recap = await _recap(session.id, team.user_id)

    body = asked[0][1]
    assert body["grade_basis"] == "espn"
    priced = [p for p in body["board"]["people"] if p.get("auction") is not None]
    assert len(priced) == DraftMarket.select().count() == 52
    assert all(p["auction"] == 100.0 - p["rank"] for p in priced)
    assert (recap.meta.grade_basis, recap.meta.grade_basis_reason) == ("espn", "espn_league")
    assert recap.meta.graded_by == "market_value_over_slot"


async def test_a_category_league_sends_its_categories(team, board_players, replay, league, asked):
    League.update(
        scoring_type="categories", categories=[c.to_json() for c in default_category_defs()],
    ).where(League.id == league.id).execute()
    session = await _replay_all(team, replay, board_players)

    recap = await _recap(session.id, team.user_id)

    sent = asked[0][1]["board"]["league"]
    assert sent["format"] == "categories" and sent["weights"] == []
    assert [c["key"] for c in sent["categories"]] == [c.key for c in default_category_defs()]
    rates = {c["key"]: (c["numerator"], c["denominator"]) for c in sent["categories"] if c["numerator"]}
    assert rates == {"fg_pct": ("fgm", "fga"), "ft_pct": ("ftm", "fta")}
    assert [c["key"] for c in sent["categories"] if not c["higher_is_better"]] == ["tov"]
    # and the recap says what it was scored as, each standing a line per category in that order
    assert (recap.meta.format, recap.meta.standings_basis, recap.meta.value_kind) == ("categories", "z_sum", "cat_value")
    assert recap.meta.market_rank_type == "roto"
    assert [c.key for c in recap.meta.categories] == [c["key"] for c in sent["categories"]]
    assert [s.slot for s in recap.standings] == [1, 2, 3, 4]
    for standing in recap.standings:
        assert [line.key for line in standing.categories] == [c["key"] for c in sent["categories"]]
        assert standing.season_value is None and standing.roto_points is not None


# ---- how the answer is laid out ------------------------------------------------------------------


async def test_the_answer_comes_back_on_the_rooms_own_rows(team, board_players, replay, asked):
    session = await _replay_all(team, replay, board_players)

    recap = await _recap(session.id, team.user_id)

    # the room's own columns, as it recorded them
    assert [p.overall_pick for p in recap.data] == [p["overall"] for p in replay["picks"]]
    assert [p.round for p in recap.data] == [p["round"] for p in replay["picks"]]
    order = replay["pick_order"]
    assert [order[p.slot - 1] for p in recap.data] == [p["team"] for p in replay["picks"]]
    assert [p.espn_player_id for p in recap.data] == [p["espn_player_id"] for p in replay["picks"]]
    assert [p.player_name for p in recap.data] == [f"Replay {p['overall']:02d}" for p in replay["picks"]]
    assert {p.source for p in recap.data} == {"manual"}
    # the service's figures, each on the pick it answered: the stand-in values a player at his
    # stored points per game, and the capture took the board in order
    assert [p.value for p in recap.data[:3]] == [30.0, 29.6, 29.2]
    assert [p.cv_rank for p in recap.data] == [p["overall"] for p in replay["picks"]]
    assert [p.market_rank for p in recap.data] == [p["overall"] for p in replay["picks"]]
    assert all(p.value_over_slot == 0.0 and p.surplus_cv == 0 for p in recap.data)
    assert all(p.market_value is None and p.market_value_over_slot is None for p in recap.data)
    # the seats and the standings, the user's seat the room's own
    assert [s.slot for s in recap.seats] == [1, 2, 3, 4]
    assert [s.picks for s in recap.seats] == [13, 13, 13, 13]
    assert [s.is_me for s in recap.seats] == [False, False, True, False]
    assert {s.value_over_slot for s in recap.seats} == {0.0} and len({s.grade for s in recap.seats}) == 1
    assert [s.slot for s in recap.standings] == [1, 2, 3, 4]
    assert all(s.season_value > 0 and s.categories == [] and s.roto_points is None for s in recap.standings)
    assert max(recap.standings, key=lambda s: s.season_value).slot == 1      # first overall in a snake
    # the meta: what the service said beside what the room knows
    meta = recap.meta
    assert (meta.graded_by, meta.unscored, meta.unattributed) == ("value_over_slot", 0, 0)
    assert (meta.grade_basis, meta.grade_basis_reason) == ("cv", "no_auction_values")
    assert (meta.format, meta.standings_basis, meta.market_rank_type) == ("points", "season_value", "standard")
    assert (meta.picks_made, meta.total_picks, meta.league_size, meta.complete) == (52, 52, 4, True)
    assert recap.message == f"52 picks graded across 4 seats; you drafted a {recap.seats[MY_SLOT - 1].grade}"


async def test_a_reach_and_a_steal_land_on_the_seats_that_made_them(team, board_players, replay, asked):
    """The best player in the capture goes last and the worst first, on a board ESPN prices: what
    the service answers for picks 1 and 52 shows on those picks and on seats 1 and 4."""
    DraftMarket.update(auction_value=100 - DraftMarket.overall_rank).execute()
    session = await _replay_all(team, replay, board_players, picks=_swapped(replay))

    recap = await _recap(session.id, team.user_id)

    reach, steal = recap.data[0], recap.data[-1]
    assert (reach.player_name, reach.market_rank, reach.surplus_espn, reach.market_value) == ("Replay 52", 52, 51, 48.0)
    assert (steal.player_name, steal.market_rank, steal.surplus_espn, steal.market_value) == ("Replay 01", 1, -51, 99.0)
    assert (reach.market_value_over_slot, steal.market_value_over_slot) == (-51.0, 51.0)
    by_slot = {seat.slot: seat for seat in recap.seats}
    assert (by_slot[1].market_value_over_slot, by_slot[4].market_value_over_slot) == (-51.0, 51.0)
    assert by_slot[1].worst_pick == 1 and by_slot[4].best_pick == 52
    assert by_slot[2].market_value_over_slot == by_slot[3].market_value_over_slot == 0.0
    assert all(s.unpriced == 0 for s in recap.seats)
    assert by_slot[4].position < by_slot[2].position == by_slot[3].position < by_slot[1].position


async def test_a_draft_held_in_season_is_graded_on_the_ranks_of_its_day(team, board_players, replay, asked,
                                                                        monkeypatch):
    """Dec 11, with ESPN's list turned over since October: seat 1 takes that morning's first and is no
    reach, whatever the snapshot says, and still isn't once ESPN has moved him again."""
    drafted, later = date(2025, 12, 11), date(2025, 12, 20)
    DraftMarket.update(auction_value=100 - DraftMarket.overall_rank).execute()
    ids = [board_players[p["espn_player_id"]] for p in replay["picks"]]
    swapped = [ids[-1], *ids[1:-1], ids[0]]
    with db.atomic():
        for day, order in ((drafted, swapped), (later, ids)):
            DailyRanking.replace_day(day, settings.nba_season, SOURCE_ESPN, BOARD_POINTS, [
                {"player_id": pid, "rank": n, "value": 200.0 - n} for n, pid in enumerate(order, start=1)])
    session = await _replay_all(team, replay, board_players, picks=_swapped(replay))
    # 7 PM ET on the 11th
    DraftSession.update(started_at=datetime(2025, 12, 12, 0)).where(DraftSession.id == session.id).execute()
    monkeypatch.setattr(schedule_service, "get_nba_today", lambda: later)

    recap = await _recap(session.id, team.user_id)

    first, last = recap.data[0], recap.data[-1]
    assert (first.player_name, first.market_rank, first.market_value) == ("Replay 52", 1, 199.0)
    assert (last.player_name, last.market_rank, last.market_value) == ("Replay 01", 52, 148.0)
    assert all(p.surplus_espn == 0 and p.market_value_over_slot == 0.0 for p in recap.data)
    assert (recap.meta.espn_ranks_as_of, recap.meta.graded_by) == (drafted, "market_value_over_slot")


async def test_an_unresolved_pick_is_sent_without_a_player_and_never_dropped(team, board_players, replay, asked):
    """A pick recorded before its player reached `nba.players`: the lag `usr.draft_picks` was
    shaped to carry."""
    session = await _replay_all(team, replay, board_players, picks=replay["picks"][:8])
    await DraftService.add_pick(
        session.id, DraftPickCreate(espn_player_id=987654, player_name="Not In The Pool")
    )

    recap = await _recap(session.id, team.user_id)

    sent = asked[0][1]["picks"]
    assert [p["overall_pick"] for p in sent] == list(range(1, 10))
    assert sent[-1]["player_id"] is None and sent[-1]["slot"] is not None
    lagging = recap.data[-1]
    assert lagging.overall_pick == 9 and lagging.player_id is None
    assert lagging.value is None and lagging.value_over_slot is None
    assert (lagging.player_name, lagging.espn_player_id) == ("Not In The Pool", 987654)
    assert recap.meta.unscored == 1
    charged = next(s for s in recap.seats if s.slot == lagging.slot)
    assert charged.unscored == 1 and charged.picks > charged.unscored
    assert recap.meta.complete is False


async def test_a_room_with_no_picks_is_asked_about_too(team, replay, board_players, asked):
    session = await _open_room(team, replay)

    recap = await _recap(session.id, team.user_id)

    assert asked[0][1]["picks"] == []
    assert recap.data == [] and recap.seats == [] and recap.standings == []
    assert recap.meta.picks_made == 0 and recap.meta.complete is False
    assert recap.message == "No picks recorded yet"


# ---- a recap the service can't work out ----------------------------------------------------------


def _no_route(payload):
    raise httpx.ConnectError("no route")


def _a_pick_short(payload):
    answer = features_standin.draft_recap(payload)
    return {**answer, "picks": answer["picks"][:-1]}


def _another_rooms_seats(payload):
    answer = features_standin.draft_recap(payload)
    return {**answer, "seats": answer["seats"][:-1]}


@pytest.mark.parametrize("answers", [_no_route, _a_pick_short, _another_rooms_seats])
async def test_a_recap_the_service_cant_work_out_is_an_error(team, board_players, replay, monkeypatch, answers):
    """Nobody else works one out: the page and Dime's recap tool get a 503."""
    session = await _replay_all(team, replay, board_players, picks=replay["picks"][:8])
    asked = features_standin.serve(monkeypatch, {features.DRAFT_RECAP: answers})

    with pytest.raises(ServiceUnavailableError) as raised:
        await _recap(session.id, team.user_id)

    assert (raised.value.error_code, raised.value.status_code) == ("PRICING_UNAVAILABLE", 503)
    assert len(asked) == 1


async def test_without_the_service_set_up_the_recap_is_an_error(team, board_players, replay, monkeypatch):
    session = await _replay_all(team, replay, board_players, picks=replay["picks"][:8])
    features_standin.no_service(monkeypatch)

    with pytest.raises(ServiceUnavailableError):
        await _recap(session.id, team.user_id)
