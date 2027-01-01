"""
Integration: the draft room's write paths against the real schema.

The unit layer states the rules; this is where the unique indexes and the
transactions actually decide — one pick per player per session, a PATCH that
reshapes the draft re-deriving every pick's round and slot (or refusing to
leave the session inconsistent), and a pick recorded before its player reached
nba.players counting as his everywhere once he has.
"""

import json
from datetime import date, datetime

import pytest
from peewee import IntegrityError

from core.settings import settings
from cv_core.errors import BadRequestError, ConflictError, NotFoundError
from db.models.drafts import DraftPick, DraftSession
from cv_core.db.models.leagues import League
from cv_core.db.models.nba.draft_market import DraftMarket
from cv_core.db.models.nba.players import Player
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from schemas.draft import DraftPickCreate, DraftSessionCreate, DraftSessionUpdate
from services.drafts import draft_board_engine, draft_service
from services.drafts.draft_service import DraftService

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture
def user(integration_db):
    return User.create(email="draft@courtvision.dev", clerk_user_id="user_draft", created_at=datetime.utcnow())


@pytest.fixture
def players(integration_db):
    Player.create(id=1, name="Star", name_normalized="star", espn_id=101, position="C")
    Player.create(id=2, name="Guard", name_normalized="guard", espn_id=102, position="G")


async def _session(user, **overrides):
    """A four-team snake, 13 rounds (52 picks), the caller in seat 3."""
    body = dict(pick_order=[10, 6, 5, 8], my_slot=3, rounds=13)
    body.update(overrides)
    return (await DraftService.create_session(user.user_id, DraftSessionCreate(**body))).data


def _stored(session_id):
    return list(DraftPick.select().where(DraftPick.session == session_id).order_by(DraftPick.overall_pick))


async def test_the_same_player_is_recorded_once_per_session(user, players):
    session = await _session(user)
    await DraftService.add_pick(session.id, DraftPickCreate(player_id=1, by_me=True))

    with pytest.raises(ConflictError) as exc:
        await DraftService.add_pick(session.id, DraftPickCreate(player_id=1, overall_pick=7))
    assert exc.value.error_code == "DRAFT_PLAYER_ALREADY_DRAFTED"

    # The earlier pick may predate the player: it went in off an ESPN id while
    # nba.players had no such row. Once it does, the resolved player collides.
    await DraftService.add_pick(session.id, DraftPickCreate(espn_player_id=109, player_name="Rookie"))
    Player.create(id=9, name="Rookie", name_normalized="rookie", espn_id=109, position="F")
    with pytest.raises(ConflictError):
        await DraftService.add_pick(session.id, DraftPickCreate(player_id=9))
    with pytest.raises(ConflictError):
        await DraftService.add_pick(session.id, DraftPickCreate(player_name=" rookie "))

    assert [p.overall_pick for p in _stored(session.id)] == [1, 2]


async def test_the_partial_index_settles_the_race_the_service_read_cannot_see(user, players):
    """The service checks before it writes; when two writes race, the index on
    (session_id, player_id) decides. Written behind the service's back to prove
    it fires — and that unresolved picks, having no player_id, sit outside it."""
    session = await _session(user)
    DraftPick.create(session_id=session.id, overall_pick=1, player_id=1)

    with pytest.raises(IntegrityError) as exc:
        DraftPick.create(session_id=session.id, overall_pick=2, player_id=1)
    assert "draft_picks_session_player_uq" in str(exc.value)
    # ...and the service reads that exact failure as the player conflict, not the number one.
    assert DraftService._pick_conflict(exc.value, 2, "Star").error_code == "DRAFT_PLAYER_ALREADY_DRAFTED"

    DraftPick.create(session_id=session.id, overall_pick=3, espn_player_id=555, player_name="Lagging")
    DraftPick.create(session_id=session.id, overall_pick=4, espn_player_id=555, player_name="Lagging")


async def test_reshaping_the_draft_rederives_every_recorded_pick(user, players):
    session = await _session(user)
    await DraftService.add_pick(session.id, DraftPickCreate(player_id=1))
    await DraftService.add_pick(session.id, DraftPickCreate(player_id=2))
    for name in ("Third", "Fourth", "Fifth"):
        await DraftService.add_pick(session.id, DraftPickCreate(player_name=name))
    assert [(p.round, p.slot) for p in _stored(session.id)] == [(1, 1), (1, 2), (1, 3), (1, 4), (2, 4)]

    # An auction has no rounds or slots — for the picks already made either.
    resp = await DraftService.update_session(session.id, DraftSessionUpdate(draft_type="auction"))
    assert [(p.round, p.slot) for p in resp.data.picks] == [(None, None)] * 5
    assert [(p.round, p.slot) for p in _stored(session.id)] == [(None, None)] * 5

    # Back to a snake with a fifth seat: pick 5 now closes round one instead of opening round two.
    resp = await DraftService.update_session(
        session.id, DraftSessionUpdate(draft_type="snake", pick_order=[10, 6, 5, 8, 2])
    )
    expected = [(1, 1), (1, 2), (1, 3), (1, 4), (1, 5)]
    assert [(p.round, p.slot) for p in resp.data.picks] == expected
    assert [(p.round, p.slot) for p in _stored(session.id)] == expected

    # A change that does not touch the geometry leaves the picks alone.
    await DraftService.update_session(session.id, DraftSessionUpdate(status="completed"))
    assert [(p.round, p.slot) for p in _stored(session.id)] == expected


async def test_a_patch_that_would_leave_the_session_inconsistent_is_refused_whole(user, players):
    session = await _session(user)                       # seat 3 of 4; 13 rounds = 52 picks
    await DraftService.add_pick(session.id, DraftPickCreate(player_id=1, overall_pick=30))

    # Shrinking the order under the confirmed slot, with no my_slot in the request.
    with pytest.raises(BadRequestError) as exc:
        await DraftService.update_session(session.id, DraftSessionUpdate(pick_order=[10, 6]))
    assert exc.value.error_code == "DRAFT_SLOT_OUT_OF_RANGE"

    # Shortening the draft below a pick already in it: 4 x 7 = 28 < 30.
    with pytest.raises(BadRequestError) as exc:
        await DraftService.update_session(session.id, DraftSessionUpdate(rounds=7))
    assert exc.value.error_code == "DRAFT_SHORTER_THAN_PICKS"

    # Neither wrote anything: header and pick are exactly as they were.
    stored = DraftSession.get_by_id(session.id)
    assert (stored.pick_order, stored.rounds, stored.my_slot) == ([10, 6, 5, 8], 13, 3)
    assert [(p.overall_pick, p.round, p.slot) for p in _stored(session.id)] == [(30, 8, 3)]


async def test_a_pick_recorded_before_its_player_synced_is_his_once_he_has(user, players):
    session = await _session(user)
    await DraftService.add_pick(
        session.id, DraftPickCreate(espn_player_id=109, player_name="Rookie", by_me=True)
    )
    assert _stored(session.id)[0].player_id is None      # provider identity only

    # Before the sync the board cannot count him; after it he is drafted, and mine.
    before = draft_board_engine.fetch_facts(frozenset(), session.id)
    assert before.picks.session_picked == frozenset()
    Player.create(id=9, name="Rookie", name_normalized="rookie", espn_id=109, position="F")
    after = draft_board_engine.fetch_facts(frozenset(), session.id)
    assert after.picks.session_picked == frozenset({9}) and after.picks.session_mine == frozenset({9})
    assert after.positions.get(9) == "F"                 # read for the cap rule

    # The session detail says the same — and the row itself was not rewritten.
    detail = await DraftService.get_session(session.id)
    assert detail.data.picks[0].player_id == 9
    assert _stored(session.id)[0].player_id is None


async def test_a_keeper_pick_is_spent_before_the_draft_and_never_the_front(user, players):
    """Seat 3 of a four-team snake keeps Star in round two: pick 6 (4 + (4-3+1)).
    Recording it up front takes him off the board without moving the draft."""
    session = await _session(user, keepers=[{"player_id": 1, "name": "Star", "round": 2}])
    assert session.keepers[0].overall_pick == 6

    await DraftService.add_pick(
        session.id, DraftPickCreate(player_id=1, by_me=True, source="keeper", overall_pick=6)
    )
    await DraftService.add_pick(session.id, DraftPickCreate(player_id=2))        # pick 1, on the clock
    detail = (await DraftService.get_session(session.id)).data
    assert [(p.overall_pick, p.source) for p in detail.picks] == [(1, "manual"), (6, "keeper")]
    assert (detail.next_overall_pick, detail.my_next_pick, detail.picks_until_my_turn) == (2, 3, 1)

    # Once the front reaches the kept pick it steps over it, and my next turn is round three's.
    for name in ("P2", "P3", "P4", "P5"):
        await DraftService.add_pick(session.id, DraftPickCreate(player_name=name))  # picks 2..5
    detail = (await DraftService.get_session(session.id)).data
    assert (detail.next_overall_pick, detail.my_next_pick, detail.picks_until_my_turn) == (7, 11, 4)
    listed = (await DraftService.list_sessions(user.user_id)).data[0]
    assert (listed.my_next_pick, listed.picks_until_my_turn) == (11, 4)

    picks = draft_board_engine.fetch_facts(frozenset(), session.id).picks
    assert picks.session_mine == frozenset({1}) and 2 in picks.session_picked
    # the kept pick is spent, and never the front
    assert picks.keeper_picks == (6,) and picks.used_picks == (1, 2, 3, 4, 5, 6)


async def test_a_keeper_source_must_name_a_designated_keeper_at_its_own_pick(user, players):
    """`source: keeper` takes a pick out of the draft front, so it is not a
    label a client can spend freely: it has to be a keeper this session
    designated, at the number that keeper's round costs."""
    session = await _session(user, keepers=[{"player_id": 1, "name": "Star", "round": 2}])
    assert session.keepers[0].overall_pick == 6

    # Not designated at all.
    with pytest.raises(BadRequestError) as exc:
        await DraftService.add_pick(
            session.id, DraftPickCreate(player_id=2, source="keeper", overall_pick=40)
        )
    assert exc.value.error_code == "DRAFT_KEEPER_NOT_DESIGNATED"

    # Designated, but parked on someone else's number — the attack that would
    # make every later whose-turn answer skip pick 40.
    with pytest.raises(BadRequestError) as exc:
        await DraftService.add_pick(
            session.id, DraftPickCreate(player_id=1, source="keeper", overall_pick=40)
        )
    assert exc.value.error_code == "DRAFT_KEEPER_WRONG_PICK"

    assert _stored(session.id) == []
    # At its own number it is accepted.
    await DraftService.add_pick(
        session.id, DraftPickCreate(player_id=1, source="keeper", overall_pick=6)
    )
    assert [(p.overall_pick, p.source) for p in _stored(session.id)] == [(6, "keeper")]


async def test_repricing_a_keeper_moves_its_recorded_pick_with_the_header(user, players):
    """Seat 3 of four keeps in round two: pick 6. Moving to seat 2 reprices it
    to 7, and the recorded row moves too — otherwise the response would say 7
    while the clock still skipped 6."""
    session = await _session(user, keepers=[{"player_id": 1, "name": "Star", "round": 2}])
    await DraftService.add_pick(
        session.id, DraftPickCreate(player_id=1, source="keeper", overall_pick=6)
    )

    resp = await DraftService.update_session(session.id, DraftSessionUpdate(my_slot=2))
    assert resp.data.keepers[0].overall_pick == 7
    assert [(p.overall_pick, p.source) for p in _stored(session.id)] == [(7, "keeper")]
    # The front is unmoved by a keeper wherever it sits.
    assert resp.data.next_overall_pick == 1

    # An edit that leaves a recorded keeper unpriceable is refused whole.
    with pytest.raises(BadRequestError) as exc:
        await DraftService.update_session(session.id, DraftSessionUpdate(my_slot=None))
    assert exc.value.error_code == "DRAFT_KEEPER_PICK_UNPRICED"
    assert DraftSession.get_by_id(session.id).my_slot == 2
    assert [p.overall_pick for p in _stored(session.id)] == [7]

    # ...and one that would land it on an occupied pick is refused too.
    await DraftService.add_pick(session.id, DraftPickCreate(player_id=2, overall_pick=6))
    with pytest.raises(BadRequestError) as exc:
        await DraftService.update_session(session.id, DraftSessionUpdate(my_slot=3))
    assert exc.value.error_code == "DRAFT_KEEPER_PICK_CONFLICT"
    assert sorted(p.overall_pick for p in _stored(session.id)) == [6, 7]


# ------------------------------ linking ------------------------------ #


def _espn_league(provider_league_id="35392660", **overrides):
    fields = dict(
        provider="espn", provider_league_id=provider_league_id, season=2026, name="League",
        scoring_type="points", roster_slots={}, position_limits={},
        draft_settings={"pick_order": [10, 6, 5, 8]},
    )
    fields.update(overrides)
    return League.create(**fields)


def _team(user, league):
    return Team.create(
        user_id=user, team_identifier=f"t-{league.id}", league=league,
        league_info=json.dumps({"provider": league.provider, "league_id": league.provider_league_id}),
    )


@pytest.mark.parametrize("kind", ["live", "manual", "mock"])
async def test_a_football_team_opens_no_room(user, kind):
    """The board is the NBA's, and ESPN counts each sport's leagues on their own: the same number is another draft."""
    team = _team(user, _espn_league(sport="nfl"))
    with pytest.raises(BadRequestError) as refused:
        await DraftService.create_session(user.user_id, DraftSessionCreate(kind=kind, team_id=team.team_id, my_slot=3))
    assert refused.value.error_code == "SPORT_NOT_SUPPORTED"
    assert DraftSession.select().count() == 0


async def test_a_live_room_is_linked_to_its_league_at_creation_and_is_exclusive(user):
    team = _team(user, _espn_league())
    live = DraftSessionCreate(kind="live", team_id=team.team_id, my_slot=3)
    first = (await DraftService.create_session(user.user_id, live)).data
    assert first.espn_league_id == 35392660

    with pytest.raises(ConflictError) as exc:
        await DraftService.create_session(user.user_id, live)
    assert exc.value.error_code == "DRAFT_ROOM_ALREADY_LINKED"
    assert str(first.id) in exc.value.message

    # A finished room leaves the index: next season's draft gets a fresh one.
    await DraftService.update_session(first.id, DraftSessionUpdate(status="completed"))
    second = (await DraftService.create_session(user.user_id, live)).data
    assert second.id != first.id and second.espn_league_id == 35392660


async def test_a_live_room_needs_a_synced_espn_league(user):
    team = _team(user, _espn_league(provider="yahoo", provider_league_id="466.l.12345"))
    with pytest.raises(BadRequestError) as exc:
        await DraftService.create_session(user.user_id, DraftSessionCreate(kind="live", team_id=team.team_id))
    assert exc.value.error_code == "DRAFT_LIVE_NEEDS_ESPN_LEAGUE"
    # The same team is fine for practice: a mock room links later, to whatever lobby it joins.
    mock = (await DraftService.create_session(user.user_id, DraftSessionCreate(kind="mock", team_id=team.team_id))).data
    assert mock.espn_league_id is None
    # No team at all is the other way in: the room is league-pending and adopts
    # whichever ESPN draft the tap connects to, on the generic settings until then.
    pending = (await DraftService.create_session(user.user_id, DraftSessionCreate(kind="live", scoring_format="points"))).data
    assert pending.league_pending is True and pending.team_id is None and pending.espn_league_id is None
    assert pending.rounds == 13 and pending.scoring_format == "points"
    assert mock.league_pending is False


async def test_linking_by_patch_is_exclusive_and_an_explicit_null_unlinks(user):
    a = await _session(user, kind="mock")
    b = await _session(user, kind="mock")
    assert (await DraftService.update_session(a.id, DraftSessionUpdate(espn_league_id=777))).data.espn_league_id == 777

    with pytest.raises(ConflictError) as exc:
        await DraftService.update_session(b.id, DraftSessionUpdate(espn_league_id=777))
    assert exc.value.error_code == "DRAFT_ROOM_ALREADY_LINKED"

    # Re-linking to the same room is not a conflict with itself.
    assert (await DraftService.update_session(a.id, DraftSessionUpdate(espn_league_id=777))).data.espn_league_id == 777
    assert (await DraftService.update_session(a.id, DraftSessionUpdate(espn_league_id=None))).data.espn_league_id is None
    assert (await DraftService.update_session(b.id, DraftSessionUpdate(espn_league_id=777))).data.espn_league_id == 777


async def test_a_league_less_mock_created_for_categories_can_punt(user):
    """The reason the format exists. A room with no team has no league to take
    categories from, so before this it drafted for points and `punt_options`
    was empty -- every punt refused, on the one kind of room whose whole job is
    practising a category draft."""
    session = await _session(user, kind="mock", scoring_format="categories")
    assert session.scoring_format == "categories"

    punted = (await DraftService.update_session(session.id, DraftSessionUpdate(punts=["ft_pct", "tov"]))).data
    assert punted.punts == ["ft_pct", "tov"]


async def test_a_league_less_mock_left_on_points_still_has_nothing_to_punt(user):
    session = await _session(user, kind="mock")
    assert session.scoring_format is None

    with pytest.raises(BadRequestError) as exc:
        await DraftService.update_session(session.id, DraftSessionUpdate(punts=["ft_pct"]))
    assert exc.value.error_code == "PUNTS_NEED_CATEGORIES"


async def test_the_database_refuses_a_format_on_a_room_that_has_a_league(user):
    """The schema rejects `scoring_format` beside a `team_id`; this is the
    backstop under it, so no path can leave a room with two answers."""
    session = await _session(user, kind="mock", scoring_format="categories")
    league = League.create(provider="espn", provider_league_id="99", season=2027, name="L",
                           scoring_type="categories")

    with pytest.raises(IntegrityError):
        DraftSession.update(league_id=league.id).where(DraftSession.id == session.id).execute()


async def test_a_tracked_room_refuses_to_undo_espns_own_pick(user, players):
    """The E2E found this the hard way: ⌘Z on an ESPN pick removed it locally,
    which changes nothing on ESPN and would be undone again by the next INIT
    reconcile. The pick must still be there after the refusal."""
    session = await _session(user, kind="mock")
    await DraftService.update_session(session.id, DraftSessionUpdate(espn_league_id=426893737))
    await DraftService.add_pick(session.id, DraftPickCreate(player_id=1, source="espn_sync"))

    with pytest.raises(BadRequestError) as exc:
        await DraftService.remove_pick(session.id, 1)
    assert exc.value.error_code == "DRAFT_PICK_NOT_UNDOABLE"
    assert (await DraftService.get_session(session.id)).data.pick_count == 1


async def test_a_tracked_room_follows_an_undo_made_on_espn(user, players):
    """The commissioner undid it there, so ESPN's own pick goes, and the number is free for whoever is
    picked instead. The same undo may come again after that, and takes nobody else out."""
    session = await _session(user, kind="mock")
    await DraftService.update_session(session.id, DraftSessionUpdate(espn_league_id=426893740))
    await DraftService.add_pick(session.id, DraftPickCreate(player_id=1, source="espn_sync"))

    assert (await DraftService.remove_pick(session.id, 1, undone_on_espn=101)).data == 1
    assert (await DraftService.get_session(session.id)).data.pick_count == 0
    again = await DraftService.add_pick(session.id, DraftPickCreate(player_id=2, overall_pick=1, source="espn_sync"))
    assert again.data.overall_pick == 1 and again.data.player_id == 2

    with pytest.raises(NotFoundError) as exc:
        await DraftService.remove_pick(session.id, 1, undone_on_espn=101)
    assert exc.value.error_code == "DRAFT_PICK_NOT_FOUND"
    assert [p.player_id for p in (await DraftService.get_session(session.id)).data.picks] == [2]


async def test_an_undo_on_espn_finds_a_player_nba_players_does_not_know(user, players):
    """ESPN can name somebody who isn't in `nba.players` yet: his pick has only the ESPN id."""
    session = await _session(user, kind="mock")
    await DraftService.update_session(session.id, DraftSessionUpdate(espn_league_id=426893741))
    await DraftService.add_pick(session.id, DraftPickCreate(espn_player_id=999, source="espn_sync"))

    with pytest.raises(NotFoundError):
        await DraftService.remove_pick(session.id, 1, undone_on_espn=998)
    assert (await DraftService.remove_pick(session.id, 1, undone_on_espn=999)).data == 1


async def test_a_tracked_room_still_undoes_a_pick_it_recorded_by_hand(user, players):
    """The other half of the rule, and the reason it is not a blanket ban: the
    manual input is the fallback when the tap misses a frame, so a pick entered
    there has to be correctable."""
    session = await _session(user, kind="mock")
    await DraftService.update_session(session.id, DraftSessionUpdate(espn_league_id=426893738))
    await DraftService.add_pick(session.id, DraftPickCreate(player_id=1))

    assert (await DraftService.remove_pick(session.id, 1)).data == 1
    assert (await DraftService.get_session(session.id)).data.pick_count == 0


async def test_an_unlinked_room_undoes_a_synced_pick_it_kept_after_unlinking(user, players):
    """Unlinking is the deliberate way to take a room's picks back into its own
    hands — the room then follows nothing, so it owns them again."""
    session = await _session(user, kind="mock")
    await DraftService.update_session(session.id, DraftSessionUpdate(espn_league_id=426893739))
    await DraftService.add_pick(session.id, DraftPickCreate(player_id=1, source="espn_sync"))
    await DraftService.update_session(session.id, DraftSessionUpdate(espn_league_id=None))

    assert (await DraftService.remove_pick(session.id, 1)).data == 1


async def test_a_name_is_trimmed_and_an_empty_one_clears_it(user):
    session = await _session(user, name="  Tuesday practice  ")
    assert session.name == "Tuesday practice"
    assert (await DraftService.update_session(session.id, DraftSessionUpdate(name="   "))).data.name is None


async def test_the_last_pick_closes_the_room_and_an_undo_reopens_it(user):
    session = await _session(user, rounds=2)      # four teams, two rounds: eight picks
    for i in range(1, 8):
        await DraftService.add_pick(session.id, DraftPickCreate(player_name=f"Player {i}"))
    assert (await DraftService.get_session(session.id)).data.status == "active"

    await DraftService.add_pick(session.id, DraftPickCreate(player_name="Player 8"))
    closed = (await DraftService.get_session(session.id)).data
    assert closed.status == "completed" and closed.completed_at is not None and closed.pick_count == 8

    await DraftService.remove_pick(session.id, 8)
    reopened = (await DraftService.get_session(session.id)).data
    assert reopened.status == "active" and reopened.completed_at is None


async def test_delete_removes_the_room_and_its_picks(user):
    session = await _session(user)
    await DraftService.add_pick(session.id, DraftPickCreate(player_name="A"))
    await DraftService.add_pick(session.id, DraftPickCreate(player_name="B"))

    assert (await DraftService.delete_session(session.id)).data == session.id
    assert DraftSession.get_or_none(DraftSession.id == session.id) is None
    assert _stored(session.id) == []
    with pytest.raises(NotFoundError):
        await DraftService.delete_session(session.id)


# ----------------------------- attribution ---------------------------- #


async def test_a_pick_from_espn_sits_in_its_teams_seat(user):
    session = await _session(user)                        # order [10, 6, 5, 8]
    traded = (await DraftService.add_pick(session.id, DraftPickCreate(player_name="Traded", espn_team_id=5))).data
    assert (traded.round, traded.slot, traded.espn_team_id) == (1, 3, 5)
    plain = (await DraftService.add_pick(session.id, DraftPickCreate(player_name="Plain"))).data
    assert (plain.round, plain.slot, plain.espn_team_id) == (1, 2, None)

    # Reshaping the draft keeps the observed seat and re-derives the guessed one.
    reshaped = (await DraftService.update_session(session.id, DraftSessionUpdate(pick_order=[8, 10, 6, 5]))).data
    by_number = {p.overall_pick: p for p in reshaped.picks}
    assert by_number[1].slot == 4 and by_number[2].slot == 2


async def test_an_auction_pick_gets_a_seat_from_its_team_and_no_round(user):
    session = await _session(user, draft_type="auction")
    pick = (await DraftService.add_pick(session.id, DraftPickCreate(player_name="Bought", espn_team_id=8, bid=40))).data
    assert (pick.round, pick.slot, pick.espn_team_id) == (None, 4, 8)


async def test_a_punt_survives_the_round_trip_and_an_empty_list_clears_it(user, players):
    """The column migration 0015 adds, exercised through the service that
    validates it: a category league's own keys go in, anything else is refused,
    and clearing the build is an empty list rather than a null."""
    from cv_core.db.models.leagues import League

    league = League.create(
        provider="espn", provider_league_id="993431466", season=2027, name="Cat League",
        scoring_type="categories", category_win_mode="each_category",
        categories=[{"key": "pts", "label": "PTS", "higher_is_better": True, "is_rate": False},
                    {"key": "tov", "label": "TO", "higher_is_better": False, "is_rate": False}],
        point_weights={}, roster_slots={"PG": 1, "C": 1, "BE": 3}, position_limits={},
        draft_settings={"type": "SNAKE", "pick_order": [10, 6, 5, 8]},
        raw_settings={}, settings_synced_at=datetime.utcnow(),
    )
    # Through a team, which is how a real room is created: scoring (and so the
    # punt vocabulary) resolves team -> league, preview included.
    from cv_core.db.models.teams import Team

    team = Team.create(user_id=user.user_id, team_identifier="punt", league_info="{}", league=league)
    session = (await DraftService.create_session(
        user.user_id, DraftSessionCreate(team_id=team.team_id, my_slot=3)
    )).data
    assert session.league_id == league.id

    updated = (await DraftService.update_session(
        session.id, DraftSessionUpdate(punts=[" TOV "])
    )).data
    assert updated.punts == ["tov"]
    assert DraftSession.get_by_id(session.id).punts == ["tov"]

    with pytest.raises(BadRequestError) as exc:
        await DraftService.update_session(session.id, DraftSessionUpdate(punts=["dunks"]))
    assert exc.value.error_code == "PUNTS_UNKNOWN_CATEGORY"
    assert DraftSession.get_by_id(session.id).punts == ["tov"]      # refused whole

    cleared = (await DraftService.update_session(session.id, DraftSessionUpdate(punts=[]))).data
    assert cleared.punts == []
    assert DraftSession.get_by_id(session.id).punts == []


async def test_a_points_room_cannot_store_a_punt(user, players):
    session = await _session(user)          # no league at all: scored by points
    with pytest.raises(BadRequestError) as exc:
        await DraftService.update_session(session.id, DraftSessionUpdate(punts=["tov"]))
    assert exc.value.error_code == "PUNTS_NEED_CATEGORIES"
    assert DraftSession.get_by_id(session.id).punts == []


async def test_a_new_session_starts_with_no_build_and_the_column_defaults_empty(user):
    session = await _session(user)
    assert session.punts == []
    assert DraftSession.get_by_id(session.id).punts == []


async def test_the_source_check_accepts_a_mock_pick_and_still_refuses_nonsense(user, players):
    """Migration 0015 widens draft_picks_source_check for the autopicker that
    lands next; the constraint has to be live before any code writes one."""
    session = await _session(user)
    DraftPick.create(session_id=session.id, overall_pick=1, player_id=1, source="mock")
    assert _stored(session.id)[0].source == "mock"

    with pytest.raises(IntegrityError) as exc:
        DraftPick.create(session_id=session.id, overall_pick=2, player_id=2, source="guess")
    assert "draft_picks_source_check" in str(exc.value)


async def test_a_patch_that_links_and_closes_at_once_is_judged_by_the_closed_status(user):
    a = await _session(user, kind="mock")
    b = await _session(user, kind="mock")
    await DraftService.update_session(a.id, DraftSessionUpdate(espn_league_id=888))
    # b takes the same draft while closing: a completed room holds nothing, so no conflict.
    closed = (await DraftService.update_session(b.id, DraftSessionUpdate(espn_league_id=888, status="completed"))).data
    assert closed.espn_league_id == 888 and closed.status == "completed"


async def test_an_undo_that_would_reopen_a_room_onto_a_draft_another_room_now_holds_is_refused(user):
    old = await _session(user, rounds=2, kind="mock")             # eight picks
    await DraftService.update_session(old.id, DraftSessionUpdate(espn_league_id=555))
    for i in range(1, 9):
        await DraftService.add_pick(old.id, DraftPickCreate(player_name=f"P{i}"))
    assert (await DraftService.get_session(old.id)).data.status == "completed"

    fresh = await _session(user, kind="mock")
    await DraftService.update_session(fresh.id, DraftSessionUpdate(espn_league_id=555))   # free: old is closed

    with pytest.raises(ConflictError) as exc:
        await DraftService.remove_pick(old.id, 8)
    assert exc.value.error_code == "DRAFT_ROOM_ALREADY_LINKED"
    still = (await DraftService.get_session(old.id)).data
    assert still.status == "completed" and still.pick_count == 8      # nothing was deleted


async def test_migration_0016_backfills_legacy_live_rooms_and_keeps_one_link_per_draft(user, integration_db):
    """The migration's data steps are idempotent, so they can be replayed here
    against rooms shaped like the ones that predate linking."""
    from pathlib import Path

    from db.base import db

    league = _espn_league()
    older = await _session(user, kind="manual")
    newer = await _session(user, kind="manual")
    # Legacy shape: live rooms that carry the league but no link.
    DraftSession.update(kind="live", league=league, espn_league_id=None).where(
        DraftSession.id.in_([older.id, newer.id])
    ).execute()
    DraftSession.update(updated_at=datetime(2026, 1, 1)).where(DraftSession.id == older.id).execute()
    DraftSession.update(updated_at=datetime(2026, 2, 1)).where(DraftSession.id == newer.id).execute()

    # A faithful replay: the index does not exist yet when the migration's
    # data steps run, so it is dropped here and recreated by the file itself.
    db.execute_sql("DROP INDEX IF EXISTS usr.draft_sessions_user_espn_league_active_uq")
    # 0134 makes it again, a room's sport in it.
    folder = Path(__file__).resolve().parents[2] / "migrations"
    for migration in ("0016__draft_session_binding.sql", "0134__a_draft_rooms_sport.sql"):
        db.execute_sql((folder / migration).read_text())

    assert DraftSession.get_by_id(newer.id).espn_league_id == 35392660
    assert DraftSession.get_by_id(older.id).espn_league_id is None
    assert DraftSession.get_by_id(older.id).status == "active"


async def test_a_pick_says_the_position_espn_lists_him_at(user, players):
    """The newest day of the market has it; a player it never listed has none."""
    for day, position in ((date(2026, 9, 1), 4), (date(2026, 10, 1), 5)):
        DraftMarket.create(player=1, season=settings.nba_season, as_of_date=day, default_position_id=position)
    session = await _session(user)
    added = (await DraftService.add_pick(session.id, DraftPickCreate(player_id=1))).data
    await DraftService.add_pick(session.id, DraftPickCreate(player_id=2))

    picks = (await DraftService.get_session(session.id)).data.picks
    assert (added.position, [p.position for p in picks]) == ("C", ["C", None])


async def test_an_undo_can_go_back_to_a_pick(user):
    """A mock's own undo: the caller's last pick, and what the other seats took after it, in one go."""
    session = await _session(user, kind="mock", rounds=2)
    for i in range(1, 9):
        await DraftService.add_pick(session.id, DraftPickCreate(player_name=f"Player {i}", overall_pick=i))
    assert (await DraftService.get_session(session.id)).data.status == "completed"

    await DraftService.remove_pick(session.id, 3, and_later=True)
    left = (await DraftService.get_session(session.id)).data
    assert ([p.overall_pick for p in left.picks], left.status, left.completed_at) == ([1, 2], "active", None)


async def test_going_back_takes_what_the_autopicker_wrote_meanwhile(user, monkeypatch):
    """Its picks are in by the time the undo has the room, and the undo reads the room only then."""
    session = await _session(user, kind="mock")
    for i in (1, 2, 3):
        await DraftService.add_pick(session.id, DraftPickCreate(player_name=f"Player {i}", overall_pick=i))
    take = draft_service.lock_room

    def after_the_autopicker(session_id):
        DraftPick.create(session=session_id, overall_pick=4, round=1, slot=4, player_name="Player 4", source="mock")
        take(session_id)

    monkeypatch.setattr(draft_service, "lock_room", after_the_autopicker)
    await DraftService.remove_pick(session.id, 2, and_later=True)
    assert [p.overall_pick for p in _stored(session.id)] == [1]


async def test_going_back_to_a_pick_keeps_the_keepers(user):
    session = await _session(user, kind="mock")
    for i, source in ((1, "manual"), (2, "manual"), (3, "keeper"), (4, "manual")):
        DraftPick.create(session=session.id, overall_pick=i, round=1, slot=i, player_name=f"Player {i}", source=source)
    await DraftService.remove_pick(session.id, 2, and_later=True)
    assert [p.overall_pick for p in _stored(session.id)] == [1, 3]


async def test_going_back_past_espns_own_pick_undoes_nothing(user, players):
    """All of them or none: a room that follows ESPN keeps ESPN's picks, and so the ones before them too."""
    session = await _session(user, kind="mock")
    await DraftService.update_session(session.id, DraftSessionUpdate(espn_league_id=426893742))
    await DraftService.add_pick(session.id, DraftPickCreate(player_id=1))
    await DraftService.add_pick(session.id, DraftPickCreate(player_id=2, source="espn_sync"))
    with pytest.raises(BadRequestError) as exc:
        await DraftService.remove_pick(session.id, 1, and_later=True)
    assert exc.value.error_code == "DRAFT_PICK_NOT_UNDOABLE"
    assert [p.overall_pick for p in _stored(session.id)] == [1, 2]
