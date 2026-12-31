"""
End-to-end replay of a real ESPN draft — the plan's Sep-14 exit criterion
("manually replay the disposable-league draft, 52 picks, with undo and
keepers"), automated so it re-runs on every change instead of once.

The capture is `tests/fixtures/draft_replay_4team_13round.json`: 52 picks of a
genuine 4-team, 13-round snake, with the league's own pick order. Nothing here
asserts what we think a draft looks like — it asserts what one did.

What this guards, in the order the bugs actually appeared:

- the seat on the clock for all 52 picks (also checked without a database in
  tests/unit/test_draft_replay.py — this file adds the recorded rows)
- the front after an undo mid-draft: the hole is re-fillable, but the draft has
  not gone backwards
- one player, one pick
- keepers as picks spent before the start: off the board, never the front
- the board and roster tracking the record, with caps counted on ESPN's
  primary position

The captured league designated no keepers (`keeperCount: 0`), so the keeper
cases are layered on top of the real pick sequence and say so.

The board's numbers are the features service's (Rust plan step 5d: no Python
works a board out). No Rust binary runs here, so a stand-in answers for it
(`tests.features_standin.draft_board`: a player's value is his stored points per
game, a cap counts his primary position, a card is one of the five best I can
still draft). What these tests pin is the backend's half: that the request
carries the record (who is drafted, by which seat, where the draft has got to)
and that the answer is laid out on the room's own rows.
"""

from datetime import date, datetime

import httpx
import pytest
from typestry import features

from cv_core.errors import BadRequestError, ConflictError, ServiceUnavailableError
from db.models.drafts import DraftPick
from cv_core.db.models.leagues import League
from cv_core.db.models.nba.draft_market import DraftMarket
from cv_core.db.models.nba.player_profiles import PlayerProfile
from cv_core.db.models.nba.player_season_stats import PlayerSeasonStats
from cv_core.db.models.nba.players import Player
from cv_core.db.models.nba.teams import NBATeam
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from core.settings import settings
from schemas.draft import DraftPickCreate, DraftSessionCreate, DraftSessionUpdate
from services.drafts import draft_board_engine
from services.drafts.draft_board_service import BoardSession, DraftBoardService
from services.drafts.draft_service import DraftService
from services.scoring.pool import baseline_season
from services.scoring.resolver import resolve_scoring

from tests import features_standin

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

# The ESPN H2H roster: 13 draftable slots, which is exactly the captured draft's
# 13 rounds — the league's own shape, so `rounds` prefills to the real number.
ROSTER_SLOTS = {"PG": 1, "SG": 1, "SF": 1, "PF": 1, "C": 1, "G": 1, "F": 1,
                "UT": 3, "BE": 3, "IR": 1}
POSITION_LIMITS = {"C": 3}
POSITIONS = ["PG", "SG", "SF", "PF", "C"]
ELIGIBLE = {"PG": [0, 5, 11], "SG": [1, 5, 11], "SF": [2, 6, 11],
            "PF": [3, 6, 11], "C": [4, 11]}
MY_SLOT = 3        # seat 3 of the captured pick order is ESPN team 4


@pytest.fixture(autouse=True)
def asked(monkeypatch):
    """The features service, stood in for. Returns what it was asked: (route, payload)."""
    return features_standin.serve(monkeypatch, {features.DRAFT_BOARD: features_standin.draft_board})


@pytest.fixture
def league(integration_db, replay):
    """The captured league: its real draft settings, a standard ESPN roster."""
    return League.create(
        provider="espn", provider_league_id=str(replay["league_id"]), season=2027,
        name="Replay League", scoring_type="points", categories=[],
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
    user = User.create(email="replay@courtvision.dev", clerk_user_id="user_replay",
                       created_at=datetime.utcnow())
    return Team.create(user_id=user.user_id, team_identifier="replay", league_info="{}", league=league)


@pytest.fixture
def board_players(integration_db, replay):
    """Every drafted player, valued and ranked, so the board is not empty.

    Value descends with draft order, which makes `cv_rank` meaningful and the
    board's ordering checkable; positions cycle so the roster fills real lineup
    slots and the centre cap is reachable.
    """
    by_espn: dict[int, int] = {}
    season = baseline_season()
    for index, pick in enumerate(replay["picks"]):
        nba_id = 900_001 + index
        espn_id = pick["espn_player_id"]
        position = POSITIONS[index % len(POSITIONS)]
        Player.create(id=nba_id, espn_id=espn_id, name=f"Replay {pick['overall']:02d}",
                      name_normalized=f"replay {pick['overall']:02d}", position=position)
        per_game = 30.0 - index * 0.4          # 30.0 down to 9.6
        gp = 70
        PlayerSeasonStats.create(
            player=nba_id, team=None, as_of_date=date(2025, 4, 10), season=season, gp=gp,
            fpts=int(per_game * gp), pts=int(per_game * gp), reb=gp * 5, ast=gp * 3,
            stl=gp, blk=gp, tov=gp * 2, min=gp * 30,
            fgm=gp * 8, fga=gp * 16, fg3m=gp * 2, fg3a=gp * 5, ftm=gp * 4, fta=gp * 5,
        )
        DraftMarket.create(
            player=nba_id, season=settings.nba_season, source="espn",
            as_of_date=date(2026, 9, 1), overall_rank=pick["overall"],
            adp=float(pick["overall"]), auction_value=None,
            default_position_id=POSITIONS.index(position) + 1,
            eligible_slot_ids=ELIGIBLE[position], injury_status=None,
        )
        by_espn[espn_id] = nba_id
    return by_espn


async def _open_room(team, replay):
    """A room for seat 3, built the way production builds one: everything but
    the slot comes from the league's synced settings."""
    resp = await DraftService.create_session(
        team.user_id, DraftSessionCreate(team_id=team.team_id, my_slot=MY_SLOT)
    )
    session = resp.data
    # The captured draft's own shape, prefilled — not values this test chose.
    assert session.pick_order == replay["pick_order"]
    assert session.rounds == replay["rounds"]
    assert session.total_picks == len(replay["picks"])
    return session


def _mine(replay) -> list[int]:
    """The overall picks belonging to seat 3, from the capture itself."""
    team_id = replay["pick_order"][MY_SLOT - 1]
    return [p["overall"] for p in replay["picks"] if p["team"] == team_id]


async def _record(session_id, pick, by_espn, replay, **overrides):
    body = dict(
        espn_player_id=pick["espn_player_id"],
        by_me=pick["team"] == replay["pick_order"][MY_SLOT - 1],
        source="manual",
    )
    body.update(overrides)
    return await DraftService.add_pick(session_id, DraftPickCreate(**body))


async def test_the_whole_captured_draft_replays_pick_for_pick(team, board_players, replay):
    """All 52 picks, in order, posted the way the room posts them: the player
    only, letting the service assign the number. Every recorded row must match
    what ESPN actually did."""
    session = await _open_room(team, replay)
    order, size = replay["pick_order"], replay["league_size"]

    for pick in replay["picks"]:
        resp = await _record(session.id, pick, board_players, replay)
        got = resp.data
        assert got.overall_pick == pick["overall"], "the next pick number drifted from the draft"
        assert got.round == pick["round"]
        assert got.slot is not None and order[got.slot - 1] == pick["team"], (
            f"pick {pick['overall']} was credited to seat {got.slot}, ESPN gave it to team {pick['team']}"
        )
        assert got.player_id == board_players[pick["espn_player_id"]]

    detail = (await DraftService.get_session(session.id)).data
    assert detail.pick_count == len(replay["picks"])
    assert detail.next_overall_pick == len(replay["picks"]) + 1
    assert [p.overall_pick for p in detail.picks if p.by_me] == _mine(replay)
    # The draft is over, so no seat is on the clock — this replay is what
    # caught the unbounded search answering "pick 54" in a fourteenth round.
    assert detail.my_next_pick is None and detail.picks_until_my_turn is None


async def test_the_clock_counts_down_to_each_of_my_turns(team, board_players, replay):
    """Whose-turn arithmetic, checked at every pick rather than at the end:
    `picks_until_my_turn` must reach 0 exactly on my picks and never skip."""
    session = await _open_room(team, replay)
    mine = set(_mine(replay))

    for pick in replay["picks"]:
        detail = (await DraftService.get_session(session.id)).data
        expected = min((n for n in mine if n >= pick["overall"]), default=None)
        assert detail.my_next_pick == expected, f"before pick {pick['overall']}"
        if expected is not None:
            assert detail.picks_until_my_turn == expected - pick["overall"]
        await _record(session.id, pick, board_players, replay)


async def test_an_undo_mid_draft_refills_the_hole_without_moving_the_draft(team, board_players, replay):
    """The correction workflow: undo pick 20 of 30, and the room offers 20 as
    the next number while still standing at pick 31."""
    session = await _open_room(team, replay)
    for pick in replay["picks"][:30]:
        await _record(session.id, pick, board_players, replay)

    undone = replay["picks"][19]           # overall 20
    await DraftService.remove_pick(session.id, undone["overall"])

    detail = (await DraftService.get_session(session.id)).data
    assert detail.next_overall_pick == 20          # the hole a correction refills
    assert detail.pick_count == 29
    # The draft front is still just past pick 30, so my next turn is unchanged.
    front_turn = min(n for n in _mine(replay) if n >= 31)
    assert detail.my_next_pick == front_turn

    # The player is back on the board, and re-recording him lands in the hole.
    picks = draft_board_engine.fetch_facts(frozenset(), session.id).picks
    assert board_players[undone["espn_player_id"]] not in picks.session_picked
    assert len(picks.used_picks) == 29 and 20 not in picks.used_picks
    resp = await _record(session.id, undone, board_players, replay)
    assert resp.data.overall_pick == 20 and resp.data.round == undone["round"]

    # And nobody can be drafted twice, however the correction is entered.
    with pytest.raises(ConflictError) as exc:
        await _record(session.id, undone, board_players, replay)
    assert exc.value.error_code == "DRAFT_PLAYER_ALREADY_DRAFTED"


async def test_keepers_ride_the_replay_without_becoming_the_front(team, board_players, replay):
    """Layered on the capture, which had none: seat 3 keeps its round-two and
    round-four players. Recorded up front they leave the board, but the draft
    still starts at pick 1 and steps over them."""
    session = await _open_room(team, replay)
    mine = _mine(replay)
    kept = [replay["picks"][n - 1] for n in (mine[1], mine[3])]     # rounds 2 and 4

    updated = (await DraftService.update_session(session.id, DraftSessionUpdate(keepers=[
        {"espn_player_id": k["espn_player_id"], "name": f"Replay {k['overall']:02d}", "round": k["round"]}
        for k in kept
    ]))).data
    assert [k.overall_pick for k in updated.keepers] == [k["overall"] for k in kept]

    for k in kept:
        await _record(session.id, k, board_players, replay, source="keeper", overall_pick=k["overall"])

    detail = (await DraftService.get_session(session.id)).data
    assert detail.pick_count == 2
    assert detail.next_overall_pick == 1              # nothing has been drafted on the clock
    assert detail.my_next_pick == mine[0]             # my first real turn, not the kept one

    # Replay up to the first kept pick: the front steps over it rather than stopping.
    for pick in replay["picks"][: kept[0]["overall"] - 1]:
        await _record(session.id, pick, board_players, replay)
    detail = (await DraftService.get_session(session.id)).data
    assert detail.next_overall_pick == kept[0]["overall"] + 1
    assert detail.my_next_pick == mine[2]             # round three, not the kept round-two pick

    # Both kept players are off the board and on my roster.
    picks = draft_board_engine.fetch_facts(frozenset(), session.id).picks
    for k in kept:
        assert board_players[k["espn_player_id"]] in picks.session_mine
    assert picks.keeper_picks == tuple(k["overall"] for k in kept)


async def test_the_board_and_roster_track_the_record(team, league, board_players, replay, asked):
    """The board is derived, so it has to agree with the record at every point:
    drafted players gone, mine placed with the positions caps count on."""
    session = await _open_room(team, replay)
    scoring = resolve_scoring(league)
    room = BoardSession(session_id=session.id, my_slot=MY_SLOT, rounds=replay["rounds"],
                        league_size=replay["league_size"], draft_type="snake")

    opening = await DraftBoardService.get_board(scoring, session=room)
    # The service was asked about this room as the record has it: nobody drafted, pick 1 on the
    # clock, and seat 3's first turn its own number
    [(route, first)] = asked
    assert route is features.DRAFT_BOARD
    assert (first["room"]["picked"], first["room"]["mine"], first["room"]["seats"]) == ([], [], {})
    assert (first["room"]["front"], first["room"]["my_next_pick"], first["room"]["my_slot"]) == (1, MY_SLOT, MY_SLOT)
    assert (first["league"]["league_size"], first["league"]["rounds"]) == (replay["league_size"], replay["rounds"])
    assert first["league"]["position_limits"] == POSITION_LIMITS and first["league"]["format"] == "points"
    assert len(first["players"]) == len(replay["picks"])
    assert len(opening.data) == len(replay["picks"])        # nobody drafted yet
    assert opening.roster == []
    # Value descends with draft order, so the big board opens in that order —
    # and this is an ESPN league, so the rows sit on ESPN's board, which the
    # fixture seeds in the same order (overall_rank == draft order).
    assert [r.player_id for r in opening.data[:3]] == [900_001, 900_002, 900_003]
    assert opening.meta.rank_basis == "espn" and opening.meta.rank_basis_reason == "espn_league"
    assert [r.board_rank for r in opening.data] == [r.market_rank for r in opening.data]
    assert [r.board_rank for r in opening.data] == sorted(r.board_rank for r in opening.data)

    for pick in replay["picks"][:24]:
        await _record(session.id, pick, board_players, replay)

    board = await DraftBoardService.get_board(scoring, session=room)
    drafted = {board_players[p["espn_player_id"]] for p in replay["picks"][:24]}
    # The request carries the record: everyone drafted, each on the seat ESPN gave the pick to,
    # and the draft at pick 25
    sent = asked[-1][1]["room"]
    assert set(sent["picked"]) == drafted and sent["front"] == 25
    assert sent["my_next_pick"] == min(n for n in _mine(replay) if n >= 25)
    order = replay["pick_order"]
    assert {int(seat): set(ids) for seat, ids in sent["seats"].items()} == {
        seat: {board_players[p["espn_player_id"]] for p in replay["picks"][:24] if p["team"] == order[seat - 1]}
        for seat in range(1, replay["league_size"] + 1)
    }
    on_board = {r.player_id for r in board.data}
    assert on_board.isdisjoint(drafted), "a drafted player is still on the board"
    assert len(board.data) == len(replay["picks"]) - 24

    # My six picks so far are the roster, each carrying what the zone places on.
    mine_so_far = [n for n in _mine(replay) if n <= 24]
    assert {e.player_id for e in board.roster} == set(sent["mine"]) == {
        board_players[replay["picks"][n - 1]["espn_player_id"]] for n in mine_so_far
    }
    assert all(e.primary_position in POSITIONS for e in board.roster)
    assert all(e.positions for e in board.roster)

    # cv_rank is the pre-draft big board: stable as picks remove rows.
    assert [r.cv_rank for r in board.data] == sorted(r.cv_rank for r in board.data)
    # Recommendations never offer someone already gone, or a capped player.
    assert {r.player_id for r in board.recommendations}.isdisjoint(drafted)
    assert not any(r.cap_blocked for r in board.data if r.player_id in
                   {rec.player_id for rec in board.recommendations})


async def test_the_centre_cap_closes_as_the_replay_fills_it(team, league, board_players, replay, asked):
    """The league caps centres at 3. Drafting a fourth is refused by the board
    (flagged, never hidden) once the cap is spent."""
    session = await _open_room(team, replay)
    scoring = resolve_scoring(league)
    room = BoardSession(session_id=session.id, my_slot=MY_SLOT, league_size=replay["league_size"])

    centres = [p for i, p in enumerate(replay["picks"]) if POSITIONS[i % len(POSITIONS)] == "C"]
    for centre in centres[:3]:
        await _record(session.id, centre, board_players, replay, by_me=True)

    board = await DraftBoardService.get_board(scoring, session=room)
    # What the service counts the cap on: my three centres by ESPN's primary position, and the cap
    sent = asked[-1][1]
    primary = {p["player_id"]: p["primary"] for p in sent["people"]}
    assert [primary[pid] for pid in sent["room"]["mine"]] == ["C", "C", "C"]
    assert sent["league"]["position_limits"] == {"C": 3}
    remaining = [r for r in board.data if r.primary_position == "C"]
    assert remaining, "the capture should leave centres on the board"
    assert all(r.cap_blocked for r in remaining), "a fourth centre must be cap-blocked"
    assert not any(r.primary_position == "C" for r in board.recommendations)
    # Everyone else is still draftable.
    assert not any(r.cap_blocked for r in board.data if r.primary_position != "C")


async def test_a_room_opened_without_a_slot_comes_alive_when_one_is_set(team, board_players, replay):
    """The room can be created without a seat — the field is skippable, and an
    unsynced league has no pick order to choose one from. Everything that
    depends on the slot stays quiet until it is set, and starts working the
    moment it is, mid-draft and all. This is what the room's slot editor drives.
    """
    session = (await DraftService.create_session(
        team.user_id, DraftSessionCreate(team_id=team.team_id)
    )).data
    assert session.my_slot is None
    # The draft still runs; it just cannot say which of the seats is yours.
    assert session.my_next_pick is None and session.picks_until_my_turn is None

    for pick in replay["picks"][:8]:
        await _record(session.id, pick, board_players, replay)
    quiet = (await DraftService.get_session(session.id)).data
    assert quiet.pick_count == 8 and quiet.my_next_pick is None

    live = (await DraftService.update_session(
        session.id, DraftSessionUpdate(my_slot=MY_SLOT)
    )).data
    assert live.my_slot == MY_SLOT
    # From the front (pick 9), seat 3's next turn in the captured order.
    assert live.my_next_pick == min(n for n in _mine(replay) if n >= 9)
    assert live.picks_until_my_turn == live.my_next_pick - 9

    # ...and a seat the pick order does not have is still refused.
    with pytest.raises(BadRequestError) as exc:
        await DraftService.update_session(
            session.id, DraftSessionUpdate(my_slot=replay["league_size"] + 1)
        )
    assert exc.value.error_code == "DRAFT_SLOT_OUT_OF_RANGE"


async def test_the_board_paces_against_the_seats_the_real_picks_landed_in(
    team, league, board_players, replay, asked
):
    """B5.1 end to end: the other seats' picks stop being anonymous.

    Every pick the room records carries the seat that made it, so a category
    board can read the three opposing rosters of this four-team draft and pace
    against what they actually hold. Nothing here fabricates a seat: they come
    out of the captured draft, through `add_pick`, into `usr.draft_picks.slot`,
    back through the board's own read and into the request the service gets.

    The captured players are deliberately uniform in every category but points
    (see `board_players`), so what this pins is the wiring: the seats sent, and
    the standings the stand-in counts on them laid out in the room's meta. The
    fit arithmetic itself is the features repo's.
    """
    league.scoring_type = "categories"
    league.category_win_mode = "each_category"
    league.categories = [
        {"key": k, "label": k.upper(), "higher_is_better": k != "tov", "is_rate": False}
        for k in ("pts", "reb", "ast", "stl", "blk", "tov")
    ]
    league.save()

    session = await _open_room(team, replay)
    scoring = resolve_scoring(league)
    assert scoring.is_categories
    room = BoardSession(session_id=session.id, my_slot=MY_SLOT, rounds=replay["rounds"],
                        league_size=replay["league_size"], draft_type="snake")

    # Before anybody has drafted there is nothing to pace against.
    opening = await DraftBoardService.get_board(scoring, session=room)
    assert asked[-1][1]["room"]["seats"] == {}
    assert [c["key"] for c in asked[-1][1]["league"]["categories"]] == ["pts", "reb", "ast", "stl", "blk", "tov"]
    assert opening.meta.pace_source == "tier" and opening.meta.seats_drafted == 0

    # One full round: every seat now holds exactly one player.
    first_round = replay["picks"][:replay["league_size"]]
    for pick in first_round:
        await _record(session.id, pick, board_players, replay)

    board = await DraftBoardService.get_board(scoring, session=room)

    # Every seat came from a real pick's seat, and went to the service as recorded
    seats_recorded = {
        p.slot for p in DraftPick.select().where(DraftPick.session == session.id)
    }
    assert seats_recorded == set(range(1, replay["league_size"] + 1))
    order = replay["pick_order"]
    sent = asked[-1][1]["room"]
    assert sent["seats"] == {
        str(order.index(p["team"]) + 1): [board_players[p["espn_player_id"]]] for p in first_round
    }
    assert sent["my_slot"] == MY_SLOT and sent["mine"] == sent["seats"][str(MY_SLOT)]

    # Three opponents in a four-team draft, read off those seats
    assert board.meta.pace_source == "seats"
    assert board.meta.seats_drafted == replay["league_size"] - 1
    need = {n.key: n for n in board.meta.category_need}
    assert set(need) == {"pts", "reb", "ast", "stl", "blk", "tov"}
    for entry in need.values():
        assert entry.seats == replay["league_size"]         # the room, me included
        assert 1 <= entry.my_rank <= replay["league_size"]
    # Value descends with draft order and seat 3 picked third, so on points,
    # the one category these players differ in, two teams are ahead of me.
    assert need["pts"].my_rank == 3

    # And the fit column is laid out: every scorable row carries one.
    assert all(r.fit_value is not None for r in board.data if r.value is not None)


async def test_the_board_reads_the_current_team_from_profiles_and_the_real_calendar(
    team, league, board_players, replay, asked
):
    """B7 end to end: the board's team comes from nba.player_profiles, and the
    service is sent the real calendar to measure lineup congestion on.

    The captured players carry no team on their stats rows and only my first
    two picks get a profile here, so the request names two Nuggets and nobody
    else, and the roster zone sees its one stack.
    """
    NBATeam.get_or_create(
        id="DEN", defaults={"name": "Denver Nuggets", "conference": "West", "division": "Northwest"}
    )
    mine = [board_players[replay["picks"][n - 1]["espn_player_id"]] for n in _mine(replay)[:2]]
    for pid in mine:
        PlayerProfile.create(player=pid, team="DEN")

    session = await _open_room(team, replay)
    scoring = resolve_scoring(league)
    room = BoardSession(session_id=session.id, my_slot=MY_SLOT, rounds=replay["rounds"],
                        league_size=replay["league_size"], draft_type="snake")

    board = await DraftBoardService.get_board(scoring, my_ids=mine, session=room)

    # The profile is the team; a stats row with none stays None.
    sent = asked[-1][1]
    assert {p["player_id"]: p["current_team"] for p in sent["people"] if p["current_team"]} == {
        pid: "DEN" for pid in mine}
    assert all(p["team"] is None for p in sent["players"])
    assert [(r.player_id, r.team) for r in board.roster] == [(pid, "DEN") for pid in mine]
    assert all(r.team is None for r in board.data)
    # The caller's own picks, which this room never recorded, go as mine
    assert sent["room"]["mine"] == sorted(mine) and sent["room"]["picked"] == []

    # The season's whole calendar, dated: each week its days (the merged All-Star week all
    # fourteen of them) and each day the teams playing
    calendar = sent["calendar"]
    assert [week["number"] for week in calendar] == list(range(1, 25))
    starts = [week["start"] for week in calendar]
    assert starts == sorted(starts) and {7, 14} <= {len(week["days"]) for week in calendar}
    assert any("DEN" in day for day in calendar[0]["days"])
    # The lineup the league starts: thirteen roster spots, ten of them starters
    assert dict(sent["league"]["roster_slots"]) == ROSTER_SLOTS

    meta = board.meta.congestion
    assert meta.sample_weeks == list(range(1, 25)) and meta.season_weeks == 24
    assert meta.slots == 10 and meta.no_team == []
    assert [(s.team, s.count, s.player_ids) for s in meta.stacks] == [("DEN", 2, mine)]
    assert meta.benched_per_week == 0.0 and meta.benched_season == 0.0
    # Everyone the room can still draft is measured, and carries the room score.
    assert meta.evaluated == sum(1 for r in board.data if r.room_rank is not None) > 25
    for rec in board.recommendations:
        assert sum(c.value for c in rec.components if c.in_score) == rec.score


async def test_a_board_the_service_cant_work_out_is_an_error(team, league, board_players, replay, monkeypatch):
    """No Python works a board out (Rust plan step 5d): the room gets a 503 and can ask again."""
    session = await _open_room(team, replay)
    room = BoardSession(session_id=session.id, my_slot=MY_SLOT, rounds=replay["rounds"],
                        league_size=replay["league_size"], draft_type="snake")

    def no_route(payload):
        raise httpx.ConnectError("no route")

    features_standin.serve(monkeypatch, {features.DRAFT_BOARD: no_route})
    with pytest.raises(ServiceUnavailableError) as raised:
        await DraftBoardService.get_board(resolve_scoring(league), session=room)
    assert (raised.value.error_code, raised.value.status_code) == ("PRICING_UNAVAILABLE", 503)

    features_standin.no_service(monkeypatch)
    with pytest.raises(ServiceUnavailableError):
        await DraftBoardService.get_board(resolve_scoring(league), session=room)

    # the record is untouched, and the board is back as soon as the service is
    features_standin.serve(monkeypatch, {features.DRAFT_BOARD: features_standin.draft_board})
    assert len((await DraftBoardService.get_board(resolve_scoring(league), session=room)).data) == len(replay["picks"])
