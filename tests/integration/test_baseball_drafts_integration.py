"""Draft rooms of baseball, on its own tables (`mlb.*`, `services/drafts/priced_board.py`).

The features service has baseball's seasons itself, so what is checked here is the other half: a room that knows its sport,
what the service is sent for it (who the players are, whom ESPN says to draft, the calendar, and nobody's season), a board,
a mock and a recap laid out from its answer, and that a room of one sport never takes another's players, leagues or draft.
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import pytest
from freezegun import freeze_time
from typestry import features

from api import deps
from api.v1.internal import dime_draft
from cv_core.db.models.leagues import League
from cv_core.db.models.mlb import DraftMarket, Player, Projection
from cv_core.db.models.nba.players import Player as NbaPlayer
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from cv_core.errors import AppError, BadRequestError, ConflictError, NotFoundError
from cv_core.sports import MLB, NBA
from db.models.drafts import DraftPick, DraftRecap, DraftSession
from schemas.common import FantasyProvider, LeagueInfo
from schemas.draft import DraftInitSyncRequest, DraftPickCreate, DraftSessionCreate, MockAdvanceRequest
from services import sports
from services.dime import agent_service, tools
from services.dime import draft as dime_room
from services.drafts import draft_adoption_service, draft_board_engine
from services.drafts.draft_adoption_service import DraftAdoptionService
from services.drafts.draft_board_service import BoardSession, DraftBoardService
from services.drafts.draft_mock_service import DraftMockService
from services.drafts.draft_recap_service import DraftRecapService
from services.drafts.draft_service import DraftService
from services.drafts.draft_sync_service import DraftSyncService
from services.leagues.owned_teams import _owned_session
from services.leagues.team_service import TeamService
from services.scoring.resolver import resolve_scoring_for_room
from tests import features_standin
from utils.espn_draft_init import decode_init, strip_init_prefix

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
BASKETBALLS_ROOM = strip_init_prefix((FIXTURES / "espn_draft_init_roomopen.b64").read_text())
MARCH, MAY = datetime(2026, 3, 10, 17), datetime(2026, 5, 9, 17)
LISTED, FIRST = date(2026, 3, 1), 30001
# Built one evening in New York, pricing from opening day on
ENGINE: features.EngineState = {"version": 1, "as_of": "2026-03-25", "built_at": "2026-03-11T02:00:00", "stored_run": None}


def player(n: int, name: str, position: str, slots: list[int], **other) -> None:
    Player.create(id=n, name=name, name_normalized=name.lower(), position=position, eligible_slots=slots, team="NYY", **other)


@pytest.fixture(autouse=True)
def players(integration_db):
    """Sixteen players ESPN ranks 1 to 16: the first eight have an ADP, and it is the other way round."""
    def empty():
        integration_db.execute_sql("truncate mlb.players, mlb.projections, mlb.draft_market cascade")

    empty()
    for i in range(16):
        position, slots = [("SP", [14, 13]), ("C", [0, 12]), ("SS", [4, 6, 19, 12]), ("RP", [15, 13])][i % 4]
        player(FIRST + i, f"Player {i + 1}", position, slots)
        DraftMarket.create(player_id=FIRST + i, day=LISTED, overall_rank=i + 1, roto_rank=16 - i, auction_value=40 - i,
                           roto_auction_value=20 + i, adp=float(8 - i) if i < 8 else None)
    yield
    empty()


@pytest.fixture(autouse=True)
def on_offer(monkeypatch):
    monkeypatch.setattr(sports, "ON_OFFER", (NBA, MLB))


@pytest.fixture(autouse=True)
def spring():
    with freeze_time(MARCH):
        yield


@pytest.fixture
def user(integration_db):
    return User.create(email="draft@courtvision.dev", clerk_user_id="user_draft", created_at=datetime(2026, 1, 1))


def board_answer(payload: dict) -> dict:
    """Everybody it was told of, best first as they were sent."""
    people = [p["player_id"] for p in payload["people"]]
    return features_standin.whole(features.DraftAnswer, {"rank_source": "espn", "playoff_weight": 1.0, "engine": ENGINE, "players": [
        {"player_id": pid, "cv_rank": n, "available": True, "value": 20.0 - n / 100, "season_value": 2000.0 - n,
         "over": 500.0 - n, "value_source": "projection", "team": "NYY", "season_games": 150.0, "fpts_avg": 20.0, "room_rank": n}
        for n, pid in enumerate(people, start=1)]})


@pytest.fixture(autouse=True)
def asked(monkeypatch):
    return features_standin.serve(monkeypatch, {
        features.DRAFT_BOARD: board_answer,
        features.DRAFT_MOCK: features_standin.draft_mock,
        features.DRAFT_RECAP: lambda payload: {**features_standin.draft_recap(payload), "engine": ENGINE},
    })


async def room(user, **said):
    """Four teams, three rounds, the second seat mine."""
    body = {"sport": "mlb", "kind": "mock", "my_slot": 2, "pick_order": [1, 2, 3, 4], "rounds": 3, **said}
    return (await DraftService.create_session(user.user_id, DraftSessionCreate(**body))).data


def owned(session, user):
    context = _owned_session(session.id, user.user_id)
    assert context is not None
    return context


def scoring_of(context):
    return resolve_scoring_for_room(context.league, context.scoring_format, context.sport)


async def board(session, user):
    context = owned(session, user)
    return (await DraftBoardService.get_board(scoring_of(context), session=BoardSession.of(context)))


def drafted(session) -> list[int]:
    return [p.player_id for p in DraftPick.select().where(DraftPick.session == session.id).order_by(DraftPick.overall_pick)]


# ---- a room ------------------------------------------------------------------------------------


async def test_a_room_keeps_its_sport_and_starts_as_that_sports_usual_league(user):
    session = await room(user, pick_order=None, rounds=None, my_slot=None)
    assert session.sport == DraftSession.get_by_id(session.id).sport == "mlb"
    assert session.rounds == sum(n for slot, n in MLB.usual_lineup.items() if slot not in ("IL", "IR"))
    assert (await DraftService.list_sessions(user.user_id)).data[0].sport == "mlb"


async def test_a_sport_nobody_is_offered_yet_has_no_rooms(user, monkeypatch):
    monkeypatch.setattr(sports, "ON_OFFER", (NBA,))
    for sport in ("mlb", "nfl"):
        with pytest.raises(BadRequestError) as refused:
            await room(user, sport=sport)
        assert refused.value.error_code == "SPORT_NOT_SUPPORTED"
    assert DraftSession.select().count() == 0


async def test_one_number_is_another_league_in_each_sport(user):
    """ESPN numbers each sport's leagues on their own."""
    teams = {}
    for sport in ("nba", "mlb"):
        league = League.create(provider="espn", sport=sport, provider_league_id="77", season=2026, name="L", scoring_type="points",
                               categories=[], point_weights={}, matchup_periods={}, roster_slots={}, position_limits={},
                               draft_settings={}, raw_settings={}, settings_synced_at=datetime(2026, 1, 1))
        teams[sport] = Team.create(user_id=user.user_id, team_identifier=f"{sport}77", league_info="{}", league=league)
    rooms = [(await room(user, sport=None, team_id=t.team_id, kind="live")) for t in teams.values()]
    assert [(r.sport, r.espn_league_id) for r in rooms] == [("nba", 77), ("mlb", 77)]
    with pytest.raises(ConflictError):
        await room(user, sport=None, team_id=teams["mlb"].team_id, kind="live")


# ---- a pick ------------------------------------------------------------------------------------


async def test_a_pick_is_of_the_rooms_own_players(user):
    """A name or a number that basketball knows too is another player here."""
    NbaPlayer.create(id=FIRST + 1, name="Another Sport", name_normalized="another sport", espn_id=9, position="G")
    NbaPlayer.create(id=5, name="Player 4", name_normalized="player 4", espn_id=FIRST + 50, position="G")
    session = await room(user, kind="manual")

    async def pick(**said):
        return (await DraftService.add_pick(session.id, DraftPickCreate(**said))).data

    assert (await pick(player_id=FIRST + 1)).player_name == "Player 2"
    assert (await pick(espn_player_id=FIRST + 2)).player_id == FIRST + 2
    assert (await pick(player_name="Player 4")).player_id == FIRST + 3
    assert (await pick(player_name="Another Sport")).player_id is None
    assert (await pick(espn_player_id=FIRST + 50, player_name="Called Up")).player_id == FIRST + 50     # ESPN's id is ours
    with pytest.raises(NotFoundError):
        await pick(player_id=5)


# ---- the board ---------------------------------------------------------------------------------


async def test_the_service_is_sent_who_the_players_are_and_nobodys_season(user, asked):
    player(40001, "Hurt Prospect", "SP", [14, 13], injury_status="SIXTY_DAY_DL")
    player(40002, "Nobody", "C", [0, 12])
    Projection.create(player_id=40001, day=LISTED, line={"outs": 300})
    session = await room(user)
    DraftPick.create(session=session.id, overall_pick=1, round=1, slot=1, player_id=FIRST, source="manual")
    found = await board(session, user)

    [(route, sent)] = asked
    assert route is features.DRAFT_BOARD
    assert (sent["sport"], sent["season"], sent["players"], sent["season_rows"], sent["first_day"]) == ("mlb", "2026", [], [], None)
    people = {p["player_id"]: p for p in sent["people"]}
    assert set(people) == {*range(FIRST, FIRST + 16), 40001}            # whom ESPN ranks, and whom something is expected of
    first = people[FIRST]
    assert (first["rank"], first["adp"], first["primary"], first["slots"], first["injury"]) == (1, 8.0, "SP", ["SP", "P"], None)
    assert (people[40001]["in_market"], people[40001]["injury"]) == (False, "SIXTY_DAY_DL")
    assert dict(sent["league"]["roster_slots"]) == dict(MLB.usual_lineup)
    week = next(w for w in sent["calendar"] if w["number"] == 1)
    assert (week["start"], len(week["days"])) == ("2026-03-25", 12)
    assert week["days"][10].count("KC") == week["days"][10].count("MIL") == 2       # two games that day
    assert sent["room"]["picked"] == [FIRST] and sent["room"]["seats"] == {"1": [FIRST]}

    row = found.data[0]
    assert (row.player_id, row.espn_id, row.name, row.primary_position, row.positions, row.over) == (
        FIRST + 1, FIRST + 1, "Player 2", "C", ["C", "UTIL"], 498.0)
    assert (row.value, row.season_games, row.season_value) == (19.98, 150.0, 1998.0)
    assert (row.market_rank, row.adp, row.auction_value) == (2, 7.0, 39.0)
    assert found.meta.projections_as_of == date(2026, 3, 10) and found.meta.market_as_of == LISTED


async def test_my_own_players_carry_their_season(user):
    session = await room(user)
    DraftPick.create(session=session.id, overall_pick=2, round=1, slot=2, player_id=FIRST, by_me=True, source="manual")
    mine = {entry.player_id: entry for entry in (await board(session, user)).roster}
    assert (mine[FIRST].value, mine[FIRST].season_games, mine[FIRST].season_value) == (19.99, 150.0, 1999.0)


async def test_a_category_room_goes_by_espns_other_list(user, asked):
    await board(await room(user, scoring_format="categories"), user)
    [(_, sent)] = asked
    assert sent["league"]["format"] == "categories" and sent["league"]["categories"]
    assert {p["player_id"]: p["rank"] for p in sent["people"]}[FIRST] == 16


async def test_a_board_shows_no_more_than_anybody_drafts(user, monkeypatch):
    monkeypatch.setattr(draft_board_engine, "PRICED_ROWS", 10)
    DraftMarket.update(overall_rank=4).where(DraftMarket.player_id == FIRST + 14).execute()
    found = await board(await room(user), user)
    # ten by the service's order, and whoever else ESPN has that high
    assert {row.player_id - FIRST + 1 for row in found.data} == {*range(1, 11), 15}


async def test_in_season_the_days_left_count(user, asked):
    with freeze_time(MAY):
        await board(await room(user), user)
    [(_, sent)] = asked
    assert sent["first_day"] == "2026-05-09" and sent["live_injury"] == {}


# ---- a mock ------------------------------------------------------------------------------------


async def test_the_seats_draft_by_adp_and_then_by_espns_rank(user, asked):
    session = await room(user)
    made = (await DraftMockService.advance(session.id, MockAdvanceRequest(until="end"))).data
    assert (made.picks_made, made.completed, made.drafted_by, made.fallback, made.market_as_of) == (12, True, "adp", False, LISTED)
    # ADP 1 to 8 is the first eight the other way round; the rest have only a rank
    assert drafted(session) == [*range(FIRST + 7, FIRST - 1, -1), *range(FIRST + 8, FIRST + 12)]
    [(route, sent)] = asked
    assert route is features.DRAFT_MOCK and sent["sport"] == "mlb"
    assert dict(sent["roster_slots"]) == dict(MLB.usual_lineup)
    assert next(p for p in sent["people"] if p["player_id"] == FIRST + 2)["slots"] == ["SS", "2B/SS", "IF", "UTIL"]


async def test_in_season_they_draft_by_rank_alone(user):
    with freeze_time(MAY):
        session = await room(user)
        made = (await DraftMockService.advance(session.id, MockAdvanceRequest(until="end"))).data
    assert made.drafted_by == "espn_rank" and drafted(session) == list(range(FIRST, FIRST + 12))


async def test_a_list_that_ran_out_is_still_the_list(user, asked):
    """Everybody ESPN ranks is taken, in two advances as in one: nobody is drafted off another list."""
    DraftMarket.delete().where(DraftMarket.player_id >= FIRST + 3).execute()
    session = await room(user, my_slot=4)
    Projection.create(player_id=FIRST + 9, day=LISTED, line={"outs": 300})
    for until in ("my_turn", "end"):
        made = (await DraftMockService.advance(session.id, MockAdvanceRequest(until=until))).data
    assert (made.picks_made, made.stopped_reason, made.drafted_by, made.fallback) == (0, "pool_exhausted", "adp", False)
    assert drafted(session) == [FIRST + 2, FIRST + 1, FIRST] and asked[-1][1]["candidates"] == []


async def test_with_no_list_the_service_ranks_them_itself(user, asked):
    DraftMarket.delete().execute()
    Projection.create(player_id=FIRST, day=LISTED, line={"outs": 300})
    await DraftMockService.advance((await room(user)).id, MockAdvanceRequest(until="my_turn"))
    [(_, sent)] = asked
    assert sent["candidates"] is None and sent["board"]["sport"] == "mlb"
    assert [p["player_id"] for p in sent["board"]["people"]] == [FIRST]


# ---- a recap -----------------------------------------------------------------------------------


async def test_a_finished_rooms_grades_are_those_of_draft_day(user, asked):
    session = await room(user)
    await DraftMockService.advance(session.id, MockAdvanceRequest(until="end"))
    asked.clear()

    async def recap():
        context = owned(session, user)
        return await DraftRecapService.get_recap(scoring_of(context), context)

    first = await recap()
    assert [route for route, _ in asked] == [features.DRAFT_RECAP]
    assert first.meta.projections_as_of == date(2026, 3, 10)
    assert [p.player_name for p in first.data[:2]] == ["Player 8", "Player 7"] and first.data[0].market_rank == 8

    # By June ESPN ranks them otherwise and the service prices them otherwise
    DraftMarket.create(player_id=FIRST + 7, day=date(2026, 6, 1), overall_rank=500)
    with freeze_time(datetime(2026, 6, 2, 17)):
        assert await recap() == first and len(asked) == 1
        # A pick put right is another draft. ESPN's list is still the one they drafted off
        DraftPick.update(player_id=FIRST + 15, player_name="Player 16").where(
            (DraftPick.session == session.id) & (DraftPick.overall_pick == 12)).execute()
        again = await recap()
        assert len(asked) == 2 and again.data[0].market_rank == 8 and again.data[-1].player_name == "Player 16"
    assert DraftRecap.select().count() == 2
    await DraftService.delete_session(session.id)
    assert DraftRecap.select().count() == 0


async def test_a_draft_still_going_on_is_graded_each_time(user, asked):
    session = await room(user)
    await DraftMockService.advance(session.id, MockAdvanceRequest(until="my_turn"))
    for _ in range(2):
        context = owned(session, user)
        await DraftRecapService.get_recap(scoring_of(context), context)
    assert [route for route, _ in asked].count(features.DRAFT_RECAP) == 2 and DraftRecap.select().count() == 0


# ---- following ESPN's own room -----------------------------------------------------------------


def as_baseballs(payload: str) -> dict:
    """Basketball's recorded room, as if it were baseball's: its bench and injured list by baseball's numbers."""
    decoded = decode_init(payload)
    decoded["league"]["draftRules"].update(benchSlotCategoryId=MLB.bench_slot_id, injurySlotCategoryId=MLB.ir_slot_id)
    return decoded


async def test_a_room_never_follows_another_sports_draft(user, monkeypatch):
    body = DraftInitSyncRequest(payload=BASKETBALLS_ROOM)
    session = await room(user, pick_order=None, rounds=None, my_slot=None)
    with pytest.raises(ConflictError) as refused:
        await DraftSyncService.sync_init(session.id, body)
    assert refused.value.error_code == "DRAFT_INIT_SPORT_MISMATCH"
    assert DraftSession.get_by_id(session.id).espn_league_id is None

    monkeypatch.setattr("services.drafts.draft_sync_service.decode_init", as_baseballs)
    assert (await DraftSyncService.sync_init(session.id, body)).data.session.espn_league_id is not None


async def test_a_pending_room_adopts_a_league_of_its_own_sport(user, monkeypatch):
    session = await room(user, kind="live", pick_order=None, rounds=None, my_slot=None)
    DraftSession.update(espn_league_id=77).where(DraftSession.id == session.id).execute()
    read: list[LeagueInfo] = []

    async def fetch(info, views):
        read.append(info)
        return {"id": 77, "teams": [{"id": 3, "name": "Team 3"}], "settings": {"name": "League"}}

    async def nothing(*args, **kwargs):
        return None

    monkeypatch.setattr(draft_adoption_service.EspnService, "fetch_league", fetch)
    monkeypatch.setattr(draft_adoption_service.LeagueService, "sync_for_team", nothing)
    monkeypatch.setattr(draft_adoption_service.settings_flow, "team_added", nothing)
    monkeypatch.setattr(draft_adoption_service.DraftAdoptionService, "_attach",
                        staticmethod(lambda session_id, team_id, created: (team_id, None)))
    # Basketball's team of the same number and name is another
    other = LeagueInfo(provider=FantasyProvider.ESPN, league_id=77, team_name="Team 3", year=2026)
    Team.create(user_id=user.user_id, team_identifier="77Team 3", league_info=TeamService.serialize_league_info(other))

    adopted = await DraftAdoptionService.adopt(session.id, user.user_id, 77, 3)
    assert (read[0].sport, read[0].year) == ("mlb", 2026)
    assert adopted.team_created is True and Team.select().count() == 2


# ---- Dime, which knows basketball --------------------------------------------------------------


async def test_dime_stays_out_of_another_sports_room(user, monkeypatch):
    baseball, basketball = await room(user), await room(user, sport="nba")
    monkeypatch.setattr(dime_room, "enabled", lambda: True)
    monkeypatch.setattr(agent_service, "has_access", lambda user_id: True)
    views = [await dime_room.room_view(user.user_id, owned(r, user)) for r in (baseball, basketball)]
    assert [view["available"] for view in views] == [False, True]

    context = owned(baseball, user)
    with pytest.raises(AppError) as refused:
        await deps.get_basketball_session(context)
    assert refused.value.error_code == "SPORT_NOT_SUPPORTED"
    assert (await deps.get_basketball_session(owned(basketball, user))).session_id == basketball.id
    asks = tools.ToolContext(user_id=user.user_id)
    with pytest.raises(AppError):
        await tools._get_draft_room(tools.DraftRoomInput(room_id=baseball.id), asks)
    listed = await tools._get_draft_rooms(tools.MyTeamsInput(), asks)
    assert [r["room_id"] for r in listed["rooms"]] == [basketball.id]


async def test_every_route_that_changes_dime_in_a_room_refuses_it():
    for route in dime_draft.router.routes:
        calls = {d.call for d in route.dependant.dependencies}
        assert (deps.get_basketball_session in calls) == (route.methods != {"GET"} and "{session_id}" in route.path), route.path
