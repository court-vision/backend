"""
The mock autopicker against a real database, in the shape of a real draft.

The league is the replay capture's own — a 4-team, 13-round snake, 52 picks,
seat 3 mine — so the geometry the autopicker fills is the geometry a genuine
ESPN draft had. The *players* are not the capture's: a hundred ranked players
for a 52-pick draft, so a queue is longer than a draft.

Who each seat takes is the features service's to decide since Rust plan step
5d, and no Rust binary runs here, so a stand-in decides for it
(`tests.features_standin.draft_mock`: each seat takes the head of the queue its
caps allow, no reaching). What is pinned here is the backend's half over a real
database:

- the service is sent the room as it stands: the turns to play, who each seat
  holds, the caps and the market's queue (with no market snapshot, the room's
  board to rank)
- its picks are the draft that is written, once each, my seat included, and a
  run that stopped short is recorded as where and why
- 'sim to my pick' stops on the clock, and a mock can be finished on it alone
- the rooms the autopicker refuses to touch
- a room that changed while the seats were deciding is read again, never
  written over
- an advance the service can't decide is an error, with nothing written

The seats' own rules (the draw behind a reach, a room replaying identically,
caps never breached) are checked in the features repo (`fantasy/tests/mock.rs`).
"""

from datetime import date, datetime
from pathlib import Path

import pytest

import httpx
from typestry import features

from api import deps
from cv_core.errors import BadRequestError, ConflictError, ServiceUnavailableError
from core.settings import settings
from cv_core import schedule_service
from db.base import db
from db.models.drafts import DraftPick, DraftSession
from cv_core.db.models.leagues import League
from cv_core.db.models.nba.daily_rankings import BOARD_POINTS, SOURCE_ESPN, DailyRanking
from cv_core.db.models.nba.draft_market import DraftMarket
from cv_core.db.models.nba.player_season_stats import PlayerSeasonStats
from cv_core.db.models.nba.players import Player
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from schemas.draft import (
    DraftInitSyncRequest,
    DraftPickCreate,
    DraftSessionCreate,
    DraftSessionUpdate,
    MockAdvanceRequest,
)
from services.drafts.draft_mock_service import DraftMockService
from services.drafts.draft_recap_service import DraftRecapService
from services.drafts.draft_service import DraftService, slot_of
from services.drafts.draft_sync_service import DraftSyncService
from services.scoring.pool import baseline_season
from services.scoring.resolver import resolve_scoring
from tests import features_standin
from utils.espn_draft_init import strip_init_prefix

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
ROOMOPEN = strip_init_prefix((FIXTURES / "espn_draft_init_roomopen.b64").read_text())

ROSTER_SLOTS = {"PG": 1, "SG": 1, "SF": 1, "PF": 1, "C": 1, "G": 1, "F": 1,
                "UT": 3, "BE": 3, "IR": 1}
POSITION_LIMITS = {"C": 4}          # the plan's cap; four centres of thirteen picks
CENTRE = 5                          # ESPN's `defaultPositionId` for one
POSITIONS = ["PG", "SG", "SF", "PF", "C"]
ELIGIBLE = {"PG": [0, 5, 11], "SG": [1, 5, 11], "SF": [2, 6, 11],
            "PF": [3, 6, 11], "C": [4, 11]}
MY_SLOT = 3
POOL_SIZE = 100                     # ranked players for a 52-pick draft


@pytest.fixture
def league(integration_db, replay):
    return League.create(
        provider="espn", provider_league_id=str(replay["league_id"]), season=2027,
        name="Mock League", scoring_type="points", categories=[],
        point_weights={"pts": 1.0, "reb": 1.2, "ast": 1.5, "stl": 3.0, "blk": 3.0, "tov": -1.0},
        matchup_periods={}, roster_slots=ROSTER_SLOTS, position_limits=POSITION_LIMITS,
        draft_settings={
            "type": replay["draft_type"].upper(),
            "pick_order": replay["pick_order"],
            "keeper_count": 0,
        },
        raw_settings={}, settings_synced_at=datetime.utcnow(),
    )


@pytest.fixture
def team(league):
    user = User.create(email="mock@courtvision.dev", clerk_user_id="user_mock",
                       created_at=datetime.utcnow())
    return Team.create(user_id=user.user_id, team_identifier="mock", league_info="{}", league=league)


@pytest.fixture
def pool(integration_db):
    """A hundred ranked players, best first, positions cycling PG..C.

    ADP is the player's own rank, so "best available" reads straight off the id
    and a mock's picks are checkable by eye. Stored points per game descend
    with rank too, so the board the service ranks with no market snapshot is
    the same queue by a different route.
    """
    ids = []
    season = baseline_season()
    for index in range(POOL_SIZE):
        nba_id = 900_001 + index
        position = POSITIONS[index % len(POSITIONS)]
        Player.create(id=nba_id, espn_id=500_001 + index, name=f"Mock {index + 1:03d}",
                      name_normalized=f"mock {index + 1:03d}", position=position)
        per_game, gp = 40.0 - index * 0.3, 70
        PlayerSeasonStats.create(
            player=nba_id, team=None, as_of_date=date(2025, 4, 10), season=season, gp=gp,
            fpts=int(per_game * gp), pts=int(per_game * gp), reb=gp * 5, ast=gp * 3,
            stl=gp, blk=gp, tov=gp * 2, min=gp * 30,
            fgm=gp * 8, fga=gp * 16, fg3m=gp * 2, fg3a=gp * 5, ftm=gp * 4, fta=gp * 5,
        )
        DraftMarket.create(
            player=nba_id, season=settings.nba_season, source="espn",
            as_of_date=date(2026, 9, 1), overall_rank=index + 1, adp=float(index + 1),
            auction_value=None, default_position_id=POSITIONS.index(position) + 1,
            eligible_slot_ids=ELIGIBLE[position], injury_status=None,
        )
        ids.append(nba_id)
    return ids


@pytest.fixture(autouse=True)
def asked(monkeypatch):
    """The features service, stood in for in every test here. What it was asked, in order."""
    return features_standin.serve(monkeypatch, {
        features.DRAFT_MOCK: features_standin.draft_mock,
        features.DRAFT_RECAP: features_standin.draft_recap,
    })


async def _room(team, replay, **overrides):
    """A mock room over the captured league's shape, following nothing."""
    body = dict(team_id=team.team_id, kind="mock", my_slot=MY_SLOT)
    body.update(overrides)
    session = (await DraftService.create_session(team.user_id, DraftSessionCreate(**body))).data
    assert session.total_picks == len(replay["picks"]) == 52
    return session


async def _advance(session_id, until="my_turn"):
    return (await DraftMockService.advance(session_id, MockAdvanceRequest(until=until))).data


def _sequence(session_id) -> list[tuple[int, int]]:
    return [
        (p.overall_pick, p.player_id)
        for p in DraftPick.select().where(DraftPick.session == session_id).order_by(DraftPick.overall_pick)
    ]


# ---- a whole draft ---------------------------------------------------------


async def test_the_services_picks_are_the_draft_that_is_written(team, pool, replay, asked):
    session = await _room(team, replay)

    data = await _advance(session.id, until="end")

    assert data.picks_made == 52
    assert data.stopped_reason == "end" and data.stopped_at is None
    assert data.completed is True and data.fallback is False
    assert data.market_as_of == date(2026, 9, 1) and data.drafted_by == "adp"
    # the stand-in's draft, pick for pick: the market's queue in order (nobody meets the centre
    # cap in thirteen picks of it)
    assert _sequence(session.id) == [(n, pool[n - 1]) for n in range(1, 53)]

    stored = list(DraftPick.select().where(DraftPick.session == session.id).order_by(DraftPick.overall_pick))
    assert all(p.source == "mock" for p in stored)
    assert all(p.espn_team_id is None for p in stored), "the autopicker is not ESPN saying anything"
    assert (stored[0].player_name, stored[0].espn_player_id) == ("Mock 001", 500_001)
    assert all(p.slot == slot_of(p.overall_pick, 4) for p in stored)
    # My seat is played like any other, and its picks are recorded as mine.
    assert {p.overall_pick for p in stored if p.by_me} == {
        n for n in range(1, 53) if slot_of(n, 4) == MY_SLOT
    }

    detail = (await DraftService.get_session(session.id)).data
    assert detail.status == "completed" and detail.completed_at is not None
    assert detail.pick_count == 52 and detail.started_at is not None

    [(route, payload)] = asked
    assert route is features.DRAFT_MOCK and payload["session_id"] == session.id
    assert [t["overall_pick"] for t in payload["turns"]] == list(range(1, 53))
    assert [t["seat"] for t in payload["turns"][:8]] == [1, 2, 3, 4, 4, 3, 2, 1]
    assert payload["position_limits"] == POSITION_LIMITS and payload["seats"] == {} and payload["drafted"] == []
    assert len(payload["candidates"]) == POOL_SIZE and len(payload["people"]) == POOL_SIZE
    assert payload["candidates"][:2] == [{"player_id": pool[0], "order_key": 1.0},
                                         {"player_id": pool[1], "order_key": 2.0}]
    assert payload["people"][4] == {"player_id": pool[4], "primary": "C", "coarse": "C"}


async def test_the_service_is_sent_the_room_as_it_stands(team, pool, replay, asked):
    session = await _room(team, replay)
    await _advance(session.id, until="my_turn")
    await DraftService.add_pick(session.id, DraftPickCreate(player_id=pool[10], by_me=True, source="manual"))

    data = await _advance(session.id, until="my_turn")

    # seat 4 plays twice on the turn before my pick 6
    assert (data.from_pick, data.picks_made, data.stopped_at) == (4, 2, 6)
    _first, (_route, payload) = asked
    assert [(t["overall_pick"], t["seat"]) for t in payload["turns"]] == [(4, 4), (5, 4)]
    assert payload["seats"] == {"1": [pool[0]], "2": [pool[1]], "3": [pool[10]]}
    assert payload["drafted"] == sorted([pool[0], pool[1], pool[10]])
    assert not {pool[0], pool[1], pool[10]} & {c["player_id"] for c in payload["candidates"]}
    assert len(payload["people"]) == POOL_SIZE


async def test_a_run_a_cap_stops_is_recorded_as_far_as_it_got(team, pool, replay, asked):
    """Only centres are left in the market: each seat takes its four, and the seat on the clock at
    pick 17 can hold no fifth. The service says where it stopped and for whom; the picks before
    the stop are written and the room stays open."""
    DraftMarket.delete().where(DraftMarket.default_position_id != CENTRE).execute()
    session = await _room(team, replay)

    data = await _advance(session.id, until="end")

    assert (data.picks_made, data.stopped_at, data.stopped_reason, data.completed) == (16, 17, "cap_blocked", False)
    centres = [pid for index, pid in enumerate(pool) if index % 5 == 4]
    assert _sequence(session.id) == [(n, centres[n - 1]) for n in range(1, 17)]
    held = {}
    for pick in DraftPick.select().where(DraftPick.session == session.id):
        held[pick.slot] = held.get(pick.slot, 0) + 1
    assert held == {1: 4, 2: 4, 3: 4, 4: 4}
    assert (await DraftService.get_session(session.id)).data.status == "active"
    # the cap is the league's, sent with each player's primary position for the service to count on
    [(_route, payload)] = asked
    assert payload["position_limits"] == {"C": 4} and len(payload["candidates"]) == 20
    assert {p["primary"] for p in payload["people"] if p["player_id"] in centres} == {"C"}


async def test_a_mock_the_seats_drafted_recaps_end_to_end(team, pool, replay, asked):
    """The path a user can walk without touching ESPN: open a mock, let the seats draft, read the
    grades. It is also the seam between the autopicker's `source: mock` picks and the recap that
    reads them."""
    session = await _room(team, replay)
    await _advance(session.id, until="end")

    ctx = deps._owned_session(session.id, team.user_id)
    recap = (await DraftRecapService.get_recap(resolve_scoring(ctx.league), ctx))

    assert [route for route, _payload in asked] == [features.DRAFT_MOCK, features.DRAFT_RECAP]
    sent = asked[1][1]["picks"]
    assert [(p["overall_pick"], p["player_id"]) for p in sent] == _sequence(session.id)
    assert recap.meta.picks_made == 52 and recap.meta.complete is True and recap.meta.status == "completed"
    assert {p.source for p in recap.data} == {"mock"}
    assert [p.player_name for p in recap.data[:2]] == ["Mock 001", "Mock 002"]
    assert [s.picks for s in recap.seats] == [13, 13, 13, 13]
    assert [s.is_me for s in recap.seats] == [False, False, True, False]


async def test_my_turn_stops_exactly_on_the_clock(team, pool, replay):
    session = await _room(team, replay)

    data = await _advance(session.id, until="my_turn")

    assert data.picks_made == MY_SLOT - 1 == 2
    assert data.from_pick == 1 and data.stopped_at == MY_SLOT
    assert data.stopped_reason == "my_turn"
    assert data.session.my_next_pick == MY_SLOT and data.session.picks_until_my_turn == 0
    assert not any(p.by_me for p in data.session.picks)
    assert data.completed is False

    # Pressing it again on the clock is a no-op, not another round.
    again = await _advance(session.id, until="my_turn")
    assert again.picks_made == 0 and again.stopped_at == MY_SLOT


async def test_a_mock_finishes_on_sim_to_my_pick_alone(team, pool, replay):
    """The Sep-18 exit criterion. Seat 3's last turn is pick 51 of 52, so the
    button has to run to the end once my turns are behind me — otherwise a mock
    can never be finished the way it is played."""
    session = await _room(team, replay)

    for _ in range(20):
        data = await _advance(session.id, until="my_turn")
        if data.stopped_reason == "end":
            break
        assert data.stopped_at == data.session.my_next_pick
        # On the clock, the room records my pick from the board — best available.
        await DraftService.add_pick(session.id, DraftPickCreate(
            player_id=_first_undrafted(session.id, pool), by_me=True, source="manual"
        ))
    else:
        pytest.fail("the room never finished")

    assert data.completed is True
    detail = (await DraftService.get_session(session.id)).data
    assert detail.pick_count == 52 and detail.status == "completed"
    assert len([p for p in detail.picks if p.by_me]) == 13
    assert len([p for p in detail.picks if p.source == "manual"]) == 13


def _first_undrafted(session_id, pool) -> int:
    drafted = {p.player_id for p in DraftPick.select().where(DraftPick.session == session_id)}
    return next(pid for pid in pool if pid not in drafted)


# ---- the rooms it refuses --------------------------------------------------


async def test_a_manual_room_is_refused(team, pool, replay):
    session = await _room(team, replay, kind="manual")
    with pytest.raises(ConflictError) as exc:
        await _advance(session.id, until="end")
    assert exc.value.error_code == "NOT_A_MOCK"
    assert DraftPick.select().where(DraftPick.session == session.id).count() == 0


async def test_a_mock_room_following_an_espn_draft_is_refused(team, pool, replay):
    """A linked room takes its picks from the lobby; simulating into it writes
    fiction the next INIT collides with on every pick number."""
    session = await _room(team, replay)
    await DraftService.update_session(session.id, DraftSessionUpdate(espn_league_id=99887766))

    with pytest.raises(ConflictError) as exc:
        await _advance(session.id, until="end")
    assert exc.value.error_code == "MOCK_ROOM_IS_LINKED"


async def test_a_completed_room_is_refused(team, pool, replay):
    session = await _room(team, replay)
    await _advance(session.id, until="end")
    with pytest.raises(ConflictError) as exc:
        await _advance(session.id, until="end")
    assert exc.value.error_code == "DRAFT_NOT_ACTIVE"


async def test_a_room_with_no_slot_can_be_watched_but_not_stopped_at(team, pool, replay):
    session = await _room(team, replay, my_slot=None)

    with pytest.raises(BadRequestError) as exc:
        await _advance(session.id, until="my_turn")
    assert exc.value.error_code == "DRAFT_MOCK_NEEDS_SLOT"

    data = await _advance(session.id, until="end")
    assert data.picks_made == 52 and not any(p.by_me for p in data.session.picks)


async def test_a_room_with_no_shape_is_refused(team, pool, replay):
    """No pick order means no seats to play and no end to run to."""
    session = (await DraftService.create_session(
        team.user_id, DraftSessionCreate(kind="mock", pick_order=[], rounds=13)
    )).data
    with pytest.raises(BadRequestError) as exc:
        await _advance(session.id, until="end")
    assert exc.value.error_code == "DRAFT_MOCK_NEEDS_SHAPE"


async def test_a_room_linked_while_the_pool_was_fetched_is_refused_before_anything_is_written(
    team, pool, replay, monkeypatch
):
    """The window the room lock closes.

    The candidate pool is fetched outside the transaction, so a live sync can
    link the room while it runs. Standing in for the racing sync (a genuinely
    concurrent test would need a second connection and would be timing-bound),
    the link is written from inside the pool fetch itself — the same interleaving
    the lock makes impossible. What is asserted is the recheck: the advance sees
    the link and refuses, rather than leaving a room that both follows an ESPN
    draft and holds simulated picks.
    """
    from services.drafts import draft_mock_service as module

    session = await _room(team, replay)
    original = module.DraftMockService._pool

    def link_then_fetch(session_id, scoring, drafted):
        DraftSession.update(espn_league_id=99887766).where(
            DraftSession.id == session_id
        ).execute()
        return original(session_id, scoring, drafted)

    monkeypatch.setattr(module.DraftMockService, "_pool", staticmethod(link_then_fetch))

    with pytest.raises(ConflictError) as exc:
        await _advance(session.id, until="end")
    assert exc.value.error_code == "MOCK_ROOM_IS_LINKED"
    assert DraftPick.select().where(DraftPick.session == session.id).count() == 0


async def test_a_simulated_room_refuses_to_start_following_an_espn_draft(team, pool, replay):
    """The mirror of the refusal above: a room plays a simulated draft or
    follows a real one, never both. Without this the numbers are already spent
    and every INIT pick comes back a conflict."""
    session = await _room(team, replay)
    await _advance(session.id, until="my_turn")

    with pytest.raises(ConflictError) as exc:
        await DraftSyncService.sync_init(session.id, DraftInitSyncRequest(payload=ROOMOPEN))
    assert exc.value.error_code == "DRAFT_ROOM_IS_SIMULATED"


# ---- a room that moves under an advance -------------------------------------


async def test_a_pick_entered_while_the_seats_were_deciding_is_never_written_over(
    team, pool, replay, asked, monkeypatch
):
    """The picks are decided outside any transaction, so somebody can enter one meanwhile. Standing
    in for that (a truly concurrent test would be timing-bound), the pick is written from inside
    the first decision. The write sees the room is not the one that was read, nothing of the first
    decision is written, and the seats draft again around the pick that was entered."""
    session = await _room(team, replay)
    original = DraftMockService._decide
    entered = []

    async def enter_then_decide(plan, until):
        if not entered:
            entered.append(DraftPick.create(
                session=session.id, overall_pick=1, round=1, slot=1, player_id=pool[40], espn_player_id=500_041,
                player_name="Entered By Hand", by_me=False, source="manual", created_at=datetime.utcnow(),
            ))
        return await original(plan, until)

    monkeypatch.setattr(DraftMockService, "_decide", staticmethod(enter_then_decide))
    data = await _advance(session.id, until="end")

    assert (data.from_pick, data.picks_made, data.completed) == (2, 51, True)
    sequence = _sequence(session.id)
    assert sequence[0] == (1, pool[40])
    assert [n for n, _ in sequence] == list(range(1, 53))
    assert len({pid for _, pid in sequence}) == 52, "the entered player was drafted again"
    by_hand = DraftPick.get((DraftPick.session == session.id) & (DraftPick.overall_pick == 1))
    assert (by_hand.source, by_hand.player_name) == ("manual", "Entered By Hand")
    # asked twice: once for the room as first read, once for the room with the pick in it
    first, second = (payload for _route, payload in asked)
    assert len(first["turns"]) == 52 and len(second["turns"]) == 51
    assert second["drafted"] == [pool[40]] and second["seats"] == {"1": [pool[40]]}


async def test_a_room_that_keeps_moving_is_given_up_on_with_nothing_simulated(team, pool, replay, monkeypatch):
    session = await _room(team, replay)
    original = DraftMockService._decide
    entered = []

    async def enter_then_decide(plan, until):
        number = len(entered) + 1
        entered.append(DraftPick.create(
            session=session.id, overall_pick=number, round=1, slot=number, player_id=pool[60 + number],
            espn_player_id=None, player_name=f"Entered {number}", by_me=False, source="manual",
            created_at=datetime.utcnow(),
        ))
        return await original(plan, until)

    monkeypatch.setattr(DraftMockService, "_decide", staticmethod(enter_then_decide))
    with pytest.raises(ConflictError) as exc:
        await _advance(session.id, until="end")

    assert exc.value.error_code == "DRAFT_MOCK_ROOM_MOVED"
    stored = list(DraftPick.select().where(DraftPick.session == session.id))
    assert len(stored) == 3 and {p.source for p in stored} == {"manual"}


# ---- no market snapshot ----------------------------------------------------


async def test_in_season_the_seats_draft_by_espns_ranks_of_the_morning(team, pool, replay, asked, monkeypatch):
    """October's crowd has the pool in order; ESPN's list this morning has it the other way round,
    without its old number one and with a player the snapshot never carried."""
    monkeypatch.setattr(schedule_service, "get_nba_today", lambda: date(2025, 12, 11))
    Player.create(id=905_000, espn_id=505_000, name="Late Riser", name_normalized="late riser", position="G")
    listed = [905_000, *reversed(pool[1:])]
    with db.atomic():
        DailyRanking.replace_day(date(2025, 12, 11), settings.nba_season, SOURCE_ESPN, BOARD_POINTS,
                                 [{"player_id": pid, "rank": n} for n, pid in enumerate(listed, start=1)])
    session = await _room(team, replay)

    data = await _advance(session.id)

    assert (data.drafted_by, data.fallback, data.market_as_of) == ("espn_rank", False, date(2025, 12, 11))
    assert _sequence(session.id) == [(n, listed[n - 1]) for n in range(1, MY_SLOT)]
    payload = asked[0][1]
    assert [c["player_id"] for c in payload["candidates"]] == listed
    # ESPN's positions still come off the snapshot; the riser's cap falls back to his coarse one
    people = {p["player_id"]: p for p in payload["people"]}
    assert people[pool[4]]["primary"] == "C" and people[905_000] == {
        "player_id": 905_000, "primary": None, "coarse": "G"}


async def test_with_no_market_the_service_ranks_the_rooms_board(team, pool, replay, asked):
    """Every dev database's only path: nothing has published an ADP, so the seats draft by the
    board's own ranking, which the service works out from the room's board facts, and the advance
    says so."""
    DraftMarket.delete().execute()
    session = await _room(team, replay)

    data = await _advance(session.id, until="end")

    assert data.fallback is True and data.market_as_of is None and data.drafted_by == "cv_value"
    assert data.picks_made == 52 and data.completed is True
    [(route, payload)] = asked
    assert route is features.DRAFT_MOCK and payload["candidates"] is None
    # the room's board facts: the whole pool to rank, each player's position for the caps
    board = payload["board"]
    assert {p["player_id"] for p in board["players"]} == set(pool)
    assert board["league"]["league_size"] == 4 and board["room"]["picked"] == []
    assert {p["player_id"] for p in payload["people"]} == set(pool)
    # the picks are named as the board names them
    stored = {p.player_id: p for p in DraftPick.select().where(DraftPick.session == session.id)}
    assert len(stored) == 52
    for pid, pick in stored.items():
        index = pool.index(pid)
        assert (pick.player_name, pick.espn_player_id) == (f"Mock {index + 1:03d}", 500_001 + index)


# ---- an advance the service can't decide -----------------------------------


def _no_route(payload):
    raise httpx.ConnectError("no route")


def _somebody_nobody_queued(payload):
    answer = features_standin.draft_mock(payload)
    answer["picks"][-1]["player_id"] = 123
    return answer


@pytest.mark.parametrize("market", [True, False])
@pytest.mark.parametrize("answers", [_no_route, _somebody_nobody_queued])
async def test_an_advance_the_service_cant_decide_is_an_error_and_nothing_is_written(
    team, pool, replay, monkeypatch, market, answers
):
    """Nobody else plays the seats: the room gets a 503 and stays exactly as it was."""
    if not market:
        DraftMarket.delete().execute()
    session = await _room(team, replay)
    asked = features_standin.serve(monkeypatch, {features.DRAFT_MOCK: answers})

    with pytest.raises(ServiceUnavailableError) as raised:
        await _advance(session.id, until="end")

    assert (raised.value.error_code, raised.value.status_code) == ("PRICING_UNAVAILABLE", 503)
    assert len(asked) == 1
    assert DraftPick.select().where(DraftPick.session == session.id).count() == 0
    assert (await DraftService.get_session(session.id)).data.status == "active"


async def test_without_the_service_set_up_an_advance_is_an_error(team, pool, replay, monkeypatch):
    session = await _room(team, replay)
    features_standin.no_service(monkeypatch)

    with pytest.raises(ServiceUnavailableError):
        await _advance(session.id, until="my_turn")

    assert DraftPick.select().where(DraftPick.session == session.id).count() == 0


async def test_a_room_the_autopicker_refuses_is_refused_before_the_service_is_asked(team, pool, replay, asked):
    """The room's own refusals come first: a manual room is told it is not a mock, never that the
    seats can't be drafted."""
    session = await _room(team, replay, kind="manual")
    with pytest.raises(ConflictError):
        await _advance(session.id, until="end")
    assert asked == []
