"""The draft board in season over a real database: this season's stat rows,
today's injury report and the room's own dates (services/draft_in_season.py).

Today is pinned to Nov 15, 2026, inside the 2026-27 calendar, so the test reads
the same whatever day it runs.
"""

import json
from datetime import date, datetime

import pytest

from core.nba_calendar import nba_date_et
from core.settings import settings
from db.models.drafts import DraftSession
from db.models.nba.draft_market import DraftMarket
from db.models.nba.player_injuries import PlayerInjury
from db.models.nba.player_projections import PlayerProjection
from db.models.nba.player_season_stats import PlayerSeasonStats
from db.models.nba.players import Player
from db.models.users import User
from services import draft_board_engine, live_projection, schedule_service
from services.draft_board_service import BoardSession, DraftBoardService
from services.scoring.pool import baseline_season
from services.scoring.resolver import resolve_scoring

pytestmark = pytest.mark.integration

TODAY = date(2026, 11, 15)


def _season_row(player_id, season, gp, per_game, as_of):
    return PlayerSeasonStats.create(
        player=player_id, team=None, as_of_date=as_of, season=season, gp=gp,
        fpts=int(per_game * gp), pts=int(per_game * gp), reb=gp * 5, ast=gp * 3, stl=gp, blk=gp,
        tov=gp * 2, min=gp * 30, fgm=gp * 8, fga=gp * 16, fg3m=gp * 2, fg3a=gp * 5, ftm=gp * 4, fta=gp * 5,
    )


@pytest.fixture
def players(integration_db, monkeypatch):
    monkeypatch.setattr(settings, "nba_season", "2026-27", raising=False)
    monkeypatch.setattr(schedule_service, "get_nba_today", lambda: TODAY)
    last = baseline_season()
    for pid, name in ((910_001, "Hot Start"), (910_002, "Newly Hurt"), (910_003, "Late Arrival")):
        Player.create(id=pid, espn_id=pid - 900_000, name=name, name_normalized=name.lower(), position="G")
    _season_row(910_001, last, 70, 30.0, date(2026, 4, 12))
    _season_row(910_002, last, 70, 28.0, date(2026, 4, 12))
    # This season: ten games at 40 a game for the first, nothing yet for the second,
    # and twelve for a player with no last season to blend with
    _season_row(910_001, "2026-27", 10, 40.0, date(2026, 11, 14))
    _season_row(910_003, "2026-27", 12, 25.0, date(2026, 11, 14))
    for pid in (910_001, 910_002):
        DraftMarket.create(player=pid, season="2026-27", source="espn", as_of_date=date(2026, 10, 31),
                           overall_rank=pid - 910_000, adp=float(pid - 910_000), injury_status=None)
    PlayerInjury.upsert_injury(910_002, nba_date_et(), "Out")
    return User.create(email="inseason@courtvision.dev", clerk_user_id="user_inseason",
                       created_at=datetime.utcnow())


def _room(user, **fields):
    base = dict(user=user.user_id, kind="live", status="active", draft_type="snake", pick_order=[1, 2],
                my_slot=1, rounds=13, created_at=datetime(2026, 10, 1, 12))
    base.update(fields)
    return DraftSession.create(**base)


def test_a_room_drafting_now_values_on_this_season(players):
    # Made in October, no pick yet: it drafts now
    room = _room(players)

    inputs = DraftBoardService._fetch_inputs(frozenset(), room.id)

    assert inputs.in_season is not None and inputs.in_season.games_from == TODAY
    by_id = {row.id: row for row in inputs.pool}
    # Half last season's 30, half this season's 40
    assert by_id[910_001].fpts_avg == 35.0
    assert by_id[910_002].fpts_avg == 28.0
    assert inputs.source[910_003] == "season" and by_id[910_003].fpts_avg == 25.0
    assert inputs.in_season.season_gp == {910_001: 10, 910_003: 12}
    # Today's report, an injury the Oct 31 snapshot didn't have
    assert inputs.live_injury == {910_002: "OUT"} and inputs.new_injury == frozenset({910_002})
    # Fewer games than a full season are left
    assert 0 < inputs.games_left[910_001] < 65
    assert sum(len(w.days) for w in inputs.calendar) < sum(
        len(w.days) for w in DraftBoardService._calendar_weeks())


def test_a_room_that_drafted_before_opening_night_keeps_its_preseason_values(players):
    early = _room(players, started_at=datetime(2026, 10, 12, 1))
    imported = _room(players, kind="import", status="completed", started_at=datetime(2026, 11, 14, 2))

    for room in (early, imported):
        inputs = DraftBoardService._fetch_inputs(frozenset(), room.id)
        assert inputs.in_season is None and inputs.live_injury is None
        assert {row.id: row.fpts_avg for row in inputs.pool}[910_001] == 30.0
        assert 910_003 not in {row.id for row in inputs.pool}


# ---- the same facts, read for the features service's board (services/draft_board_engine.py) ----


def _live_row(player_id, as_of):
    return PlayerProjection.create(player=player_id, season="2026-27", source=live_projection.SOURCE,
                                   as_of_date=as_of, pts=20, reb=5, ast=5, fgm=7, fga=15, projected_gp=60)


def test_the_newest_fresh_morning_says_who_the_engine_values(players):
    Player.create(id=910_004, espn_id=10_004, name="Engine Only", name_normalized="engine only", position="F")
    _live_row(910_001, date(2026, 11, 13))
    _live_row(910_004, date(2026, 11, 14))
    _live_row(910_003, date(2026, 11, 14))

    assert live_projection.carried("2026-27", TODAY) == frozenset({910_003, 910_004})
    # A morning after the board's own day, an older one and another season's are not read
    assert live_projection.carried("2026-27", date(2026, 11, 13)) == frozenset({910_001})
    assert live_projection.carried("2026-27", date(2026, 11, 20)) == frozenset()
    assert live_projection.carried("2025-26", TODAY) == frozenset()


def test_the_services_board_is_asked_with_this_seasons_facts(players):
    # A player only the pricing engine knows: no stat row, no market row, no last season
    Player.create(id=910_004, espn_id=10_004, name="Engine Only", name_normalized="engine only", position="F")
    _live_row(910_004, date(2026, 11, 14))
    room = _room(players)

    facts = draft_board_engine.fetch_facts(frozenset(), room.id)

    assert facts.reads is not None and facts.reads.first_day == TODAY
    # The stored snapshot's lines stay in the database: the engine's own state prices the board
    assert facts.reads.live is None
    assert {910_001, 910_002, 910_003, 910_004} <= set(facts.names)
    assert facts.names[910_004] == ("Engine Only", 10_004)

    scoring = resolve_scoring(None)
    session = DraftBoardService._with_geometry(
        BoardSession(session_id=room.id, my_slot=1, league_size=2, rounds=13), facts.picks)
    body = draft_board_engine.request_of(scoring, frozenset(), frozenset(), facts, session)

    assert body["first_day"] == TODAY.isoformat()
    assert body["live_injury"] == {"910002": "OUT"}
    assert {row["player_id"]: row["gp"] for row in body["season_rows"]} == {910_001: 10, 910_003: 12}
    people = {person["player_id"] for person in body["people"]}
    assert {910_001, 910_002, 910_003, 910_004} <= people
    # The whole season goes, dated: the service counts from `first_day` itself
    assert len(body["calendar"]) == len(DraftBoardService._calendar_weeks())
    assert body["calendar"][0]["start"] < TODAY.isoformat() < body["calendar"][-1]["start"]
    assert json.loads(json.dumps(body)) == body


def test_a_preseason_room_is_asked_without_a_first_day(players):
    early = _room(players, started_at=datetime(2026, 10, 12, 1))

    facts = draft_board_engine.fetch_facts(frozenset(), early.id)

    assert facts.reads is None
    scoring = resolve_scoring(None)
    session = DraftBoardService._with_geometry(
        BoardSession(session_id=early.id, my_slot=1, league_size=2, rounds=13), facts.picks)
    body = draft_board_engine.request_of(scoring, frozenset(), frozenset(), facts, session)
    assert body["first_day"] is None and body["season_rows"] == [] and body["live_injury"] is None
    assert len(body["calendar"]) == len(DraftBoardService._calendar_weeks())
