"""
services.drafts.draft_board_service with the tables stubbed (no database): what the backend reads for a
Draft lab board, and where the draft has got to.

The board itself is the features service's (Rust plan steps 5a and 5d). `services.drafts.draft_board_engine`
asks for it, `tests/unit/test_draft_board_engine.py` covers the request and the layout, and the
features repo checks the numbers (`fantasy/tests/draft.rs`). What is checked here is the backend's
own part: the pool before this season's games (a projection over each player's last season), ESPN's
market columns, the room's picks, names and teams, what a draft held in season reads on top, the
draft's geometry, the order the rows come back in, and the league's shape.
"""

from datetime import date, datetime
from types import SimpleNamespace

import pytest

from cv_core.db.models.nba.daily_rankings import BOARD_POINTS
from cv_core.sports import NBA
from schemas.draft import DraftBoardRow
from services.drafts import draft_board_engine as engine
from services.drafts import draft_board_service as module
from services.drafts import draft_in_season, draft_live
from services.drafts.draft_board_service import (
    DEFAULT_PLAYOFF_WEIGHT,
    BoardSession,
    DraftBoardService,
    _Picks,
    _SeasonReads,
    playoff_weight_of,
)
from services.scoring.fantasy_weeks import SampleWeek
from services.scoring.category_rank import PoolRow
from services.scoring.models import StatLine
from services.scoring.resolver import resolve_scoring, resolve_scoring_for_room

pytestmark = pytest.mark.unit

SEASON = "2026-27"


def _league(**overrides):
    base = dict(
        id=3, provider="espn", provider_league_id="993431466", season=2027, name="Dunk Dynasty",
        scoring_type="points", category_win_mode=None, categories=[], point_weights={"pts": 1.0},
        matchup_periods={},
        roster_slots={"PG": 1, "SG": 1, "SF": 1, "PF": 1, "C": 1, "G": 1, "F": 1, "UT": 3, "BE": 3, "IR": 1},
        position_limits={}, draft_settings={"pick_order": [1, 2, 3, 4]},
        raw_settings={}, settings_synced_at=datetime(2026, 8, 24, 12, 0, 0),
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _row(id: int, fpts: float, gp: int = 60, name=None, team="DEN", espn_id=None, season=None, **stats) -> PoolRow:
    return PoolRow(id=id, name=name or f"P{id}", team=team, gp=gp,
                   line=StatLine.from_dict(stats), fpts_avg=fpts, fpts_total=round(fpts * gp, 1),
                   espn_id=espn_id, name_normalized=(name or f"P{id}").lower(), season=season)


# ---- the one trip to the database ---------------------------------------------------------------


class _Query(list):
    """A stand-in for a peewee query: iterable, `.where()` returns itself, `.first()` its first row."""

    def where(self, *_args, **_kwargs):
        return self

    def first(self):
        return self[0] if self else None


@pytest.fixture
def fake_tables(monkeypatch):
    """Every table a board's facts are read from, as in-memory stand-ins. `state["wanted"]` is
    whom the trip last asked names and teams for."""
    players = {
        1: SimpleNamespace(id=1, name="Victor Wembanyama", position="C", espn_id=101, name_normalized="victor wembanyama"),
        2: SimpleNamespace(id=2, name="Guard", position="G", espn_id=102, name_normalized="guard"),
        9: SimpleNamespace(id=9, name="Rookie", position="F", espn_id=109, name_normalized="rookie"),
    }
    state = {"players": players, "picks": [], "projections": [], "cv_projections": [], "market": [],
             "profiles": [], "baseline": [_row(1, fpts=50.0, gp=70, name="Victor Wembanyama", espn_id=101),
                                          _row(2, fpts=30.0, gp=60, name="Guard", espn_id=102)],
             "season_reads": None, "carried": frozenset(), "wanted": None, "ranks": None, "ranks_asked": []}

    monkeypatch.setattr(engine.settings, "nba_season", SEASON, raising=False)
    monkeypatch.setattr(module, "load_baseline_pool", lambda walk_back=False: list(state["baseline"]))
    # `projections` is ESPN's snapshot, `cv_projections` Court Vision's own.
    monkeypatch.setattr(
        DraftBoardService, "_latest_projections",
        staticmethod(lambda season, source="espn": (
            (date(2026, 9, 2), state["cv_projections"]) if source == "cv"
            else (date(2026, 9, 1), state["projections"]))),
    )
    monkeypatch.setattr(module.DraftMarket, "latest_for_season",
                        classmethod(lambda cls, season, source="espn": state["market"]))
    monkeypatch.setattr(module.Player, "select",
                        classmethod(lambda cls, *fields: _Query(players.values())))
    monkeypatch.setattr(module.DraftPick, "select",
                        classmethod(lambda cls, *fields: _Query(state["picks"])))
    monkeypatch.setattr(module.PlayerProfile, "select",
                        classmethod(lambda cls, *fields: _Query(state["profiles"])))
    # The calendar is a real file; these tests are about the tables.
    monkeypatch.setattr(DraftBoardService, "_dated_calendar", staticmethod(lambda: ()))
    # Preseason unless a test says otherwise: today's date must not decide a read.
    monkeypatch.setattr(DraftBoardService, "_season_reads",
                        staticmethod(lambda session_id, season: state["season_reads"]))
    monkeypatch.setattr(engine.live_projection, "carried", lambda season, day: state["carried"])

    def stored_boards(season, day):
        state["ranks_asked"].append(day)
        return state["ranks"]

    monkeypatch.setattr(engine.draft_live, "load", stored_boards)

    read_people = DraftBoardService._read_people

    def recorded(wanted):
        state["wanted"] = set(wanted)
        return read_people(wanted)

    monkeypatch.setattr(DraftBoardService, "_read_people", staticmethod(recorded))
    return state


def _market_row(player_id, **overrides):
    base = dict(player_id=player_id, as_of_date=date(2026, 9, 1), overall_rank=None,
                roto_rank=None, adp=None, auction_value=None, roto_auction_value=None,
                default_position_id=None, eligible_slot_ids=None, injury_status=None)
    base.update(overrides)
    return SimpleNamespace(**base)


def _projection(fake_tables, player_id, **overrides):
    base = dict(player_id=player_id, projected_gp=66, player=fake_tables["players"][player_id],
                pts=24.0, reb=9.0, ast=7.0, stl=1.0, blk=0.7, tov=3.0,
                fgm=9.0, fga=17.0, fg3m=1.0, fg3a=3.0, ftm=5.0, fta=6.0, min=33.0,
                raw={"dd_rate": 0.4, "td_rate": 0.05})
    base.update(overrides)
    return SimpleNamespace(**base)


def test_the_facts_carry_the_pool_and_espns_market_columns(fake_tables):
    fake_tables["market"] = [
        # Both of ESPN's boards: the points #1 is only the category #2.
        _market_row(1, overall_rank=1, adp=1.789, auction_value=65.0,
                    roto_rank=2, roto_auction_value=61.0,
                    default_position_id=5, eligible_slot_ids=[4, 9, 11, 12, 13],
                    injury_status="DAY_TO_DAY"),
    ]

    facts = engine.fetch_facts(frozenset(), None)

    assert facts.season == SEASON and facts.reads is None
    priors = facts.priors
    assert set(priors.pool) == {1, 2}
    assert priors.source == {1: "baseline", 2: "baseline"}
    assert priors.last_season_gp == {1: 70, 2: 60}
    # nobody projects anyone yet
    assert (priors.projected_gp, priors.game_rates, priors.projection_source) == ({}, {}, None)
    assert facts.market_as_of == date(2026, 9, 1)
    assert facts.market[1] == {
        "overall_rank": 1, "roto_rank": 2, "adp": 1.79,
        "auction_value": 65.0, "roto_auction_value": 61.0,
        "default_position_id": 5, "eligible_slot_ids": [4, 9, 11, 12, 13],
        "injury_status": "DAY_TO_DAY",
    }
    assert fake_tables["wanted"] == {1, 2}
    assert facts.names[1] == ("Victor Wembanyama", 101) and facts.positions[2] == "G"
    assert facts.picks == _Picks()


def test_a_player_espn_ranks_whom_nothing_values_is_read_too(fake_tables):
    """A rookie before projections: no stat line, so he is not in the pool, but ESPN drafts him.
    His name and position are read, so the service can put him on the board at his ESPN rank."""
    fake_tables["market"] = [_market_row(9, overall_rank=25), _market_row(1, overall_rank=1)]

    facts = engine.fetch_facts(frozenset(), None)

    assert 9 not in facts.priors.pool and set(facts.market) == {9, 1}
    assert fake_tables["wanted"] == {1, 2, 9}
    assert facts.names[9] == ("Rookie", 109) and facts.positions[9] == "F"


def test_the_callers_own_picks_are_read_even_when_nothing_else_names_them(fake_tables):
    engine.fetch_facts(frozenset({9}), None)
    assert fake_tables["wanted"] == {1, 2, 9}


def test_projections_win_over_the_baseline_and_carry_projected_games(fake_tables):
    fake_tables["projections"] = [_projection(fake_tables, 1, pts=30.0, reb=12.0, projected_gp=78, raw=None)]

    priors = engine.fetch_facts(frozenset(), None).priors

    assert priors.source == {1: "projection", 2: "baseline"}
    assert priors.projected_gp == {1: 78}
    projected = priors.pool[1]
    assert projected.line.pts == 30.0 and projected.gp == 78
    assert (projected.name, projected.espn_id) == ("Victor Wembanyama", 101)
    # The baseline row still supplies the NBA team a projection does not carry.
    assert projected.team == "DEN"
    assert (priors.projection_source, priors.projections_as_of) == ("espn", date(2026, 9, 1))
    # ESPN's projection says nothing of double-doubles
    assert priors.game_rates == {}
    # his last season's games stay beside the projection's
    assert priors.last_season_gp == {1: 70, 2: 60}


def test_a_projection_without_its_games_counts_none(fake_tables):
    fake_tables["projections"] = [_projection(fake_tables, 1, projected_gp=None, raw=None)]

    priors = engine.fetch_facts(frozenset(), None).priors

    assert priors.projected_gp == {1: None}
    assert (priors.pool[1].gp, priors.pool[1].fpts_total) == (0, 0.0)


def test_court_visions_projection_is_preferred_and_its_game_rates_are_read(fake_tables):
    fake_tables["projections"] = [_projection(fake_tables, 1, pts=30.0, projected_gp=78, raw=None)]
    fake_tables["cv_projections"] = [_projection(fake_tables, 1),
                                     _projection(fake_tables, 2, pts=12.0, raw={"dd_rate": 0.1, "td_rate": None})]

    priors = engine.fetch_facts(frozenset(), None).priors

    assert (priors.projection_source, priors.projections_as_of) == ("cv", date(2026, 9, 2))
    assert priors.pool[1].line.pts == 24.0          # CV's line, not ESPN's: never a mix
    assert priors.projected_gp == {1: 66, 2: 66}
    assert priors.game_rates == {1: (0.4, 0.05), 2: (0.1, 0.0)}


def test_baseline_players_court_vision_did_not_project_leave_the_pool(fake_tables):
    """CV projects every rostered player with a stat line; a baseline row it
    skipped is a retired or unsigned player. He leaves the valued pool, and
    stays known only as ESPN's opinion, when ESPN still has one."""
    fake_tables["cv_projections"] = [_projection(fake_tables, 1)]
    fake_tables["market"] = [_market_row(2, overall_rank=409)]

    facts = engine.fetch_facts(frozenset(), None)

    assert set(facts.priors.pool) == {1}
    assert 2 not in facts.priors.source and 2 not in facts.priors.last_season_gp
    # ESPN still ranks him, so he is still read: the service lists him with no value
    assert fake_tables["wanted"] == {1, 2} and facts.names[2] == ("Guard", 102)


def test_every_baseline_row_stays_while_only_espn_projects(fake_tables):
    """ESPN projects a few hundred players; the baseline is still the only
    stat line the rest of the league has."""
    fake_tables["projections"] = [_projection(fake_tables, 1, raw=None)]

    assert set(engine.fetch_facts(frozenset(), None).priors.pool) == {1, 2}


def test_a_value_older_than_last_season_says_which_season_it_is_from(fake_tables, monkeypatch):
    """A player who missed all of last season is valued off the last one he played, and the
    board says so. A projection is for the coming season and carries no such flag."""
    monkeypatch.setattr(module, "baseline_season", lambda: "2025-26")
    fake_tables["baseline"] = [_row(1, fpts=50.0, gp=70, name="Victor Wembanyama", season="2024-25"),
                               _row(2, fpts=30.0, gp=60, name="Guard", season="2025-26")]

    assert engine.fetch_facts(frozenset(), None).priors.value_season == {1: "2024-25"}

    fake_tables["projections"] = [_projection(fake_tables, 1, raw=None)]
    assert engine.fetch_facts(frozenset(), None).priors.value_season == {}


def test_a_rooms_picks_are_everyones_mine_the_numbers_spent_and_each_seats(fake_tables):
    fake_tables["picks"] = [
        SimpleNamespace(player_id=1, by_me=True, espn_player_id=101, player_name="Victor Wembanyama",
                        overall_pick=3, source="manual", slot=3),
        SimpleNamespace(player_id=2, by_me=False, espn_player_id=None, player_name=None,
                        overall_pick=1, source="manual", slot=1),
        SimpleNamespace(player_id=9, by_me=False, espn_player_id=109, player_name="Rookie",
                        overall_pick=8, source="keeper", slot=None),
    ]

    picks = engine.fetch_facts(frozenset(), 77).picks

    assert picks.session_picked == frozenset({1, 2, 9})
    assert picks.session_mine == frozenset({1})
    assert (picks.used_picks, picks.keeper_picks, picks.session_unlisted) == ((1, 3, 8), (8,), ())
    # a pick with no seat recorded is off the board and on nobody's roster
    assert picks.seat_players == {3: frozenset({1}), 1: frozenset({2})}
    # everyone drafted is read by name, in the pool or not
    assert fake_tables["wanted"] == {1, 2, 9}
    # No session id, no pick query at all.
    assert engine.fetch_facts(frozenset(), None).picks == _Picks()


def test_a_pick_recorded_before_its_player_was_synced_counts(fake_tables):
    """Pick 1 was recorded off ESPN id 109 and pick 2 off a name while nba.players
    had neither; the sync has since landed them as players 9 and 2. Both picks
    are theirs: off the board, and the first one counted against my caps."""
    fake_tables["picks"] = [
        SimpleNamespace(player_id=None, by_me=True, espn_player_id=109, player_name=None,
                        overall_pick=1, source="manual", slot=1),
        SimpleNamespace(player_id=None, by_me=False, espn_player_id=None, player_name="Guard",
                        overall_pick=2, source="manual", slot=2),
        SimpleNamespace(player_id=None, by_me=False, espn_player_id=999, player_name="Nobody Yet",
                        overall_pick=3, source="manual", slot=3),
        SimpleNamespace(player_id=None, by_me=True, espn_player_id=998, player_name="Nor Him",
                        overall_pick=4, source="manual", slot=1),
    ]

    facts = engine.fetch_facts(frozenset(), 77)

    assert facts.picks.session_picked == frozenset({9, 2})
    assert facts.picks.session_mine == frozenset({9})
    assert facts.picks.seat_players == {1: frozenset({9}), 2: frozenset({2})}
    # a pick nobody can name yet still spends its number, and mine fills one of my slots
    assert facts.picks.used_picks == (1, 2, 3, 4)
    assert facts.picks.session_unlisted == (4,)
    assert facts.positions[9] == "F"          # read for the cap rule like any drafted player


def test_where_each_player_plays_now_comes_from_his_profile(fake_tables, monkeypatch):
    fake_tables["profiles"] = [SimpleNamespace(player_id=1, team_id="SAS"),
                               SimpleNamespace(player_id=2, team_id=None)]
    week = draft_in_season.DatedWeek(date(2026, 10, 19), SampleWeek(1, (frozenset({"SAS"}),)))

    facts = engine.fetch_facts(frozenset(), None)
    assert facts.current_team == {1: "SAS", 2: None}
    assert facts.calendar == ()

    # before the season the calendar is the whole season's
    monkeypatch.setattr(DraftBoardService, "_dated_calendar", staticmethod(lambda: (week,)))
    assert engine.fetch_facts(frozenset(), None).calendar == (week,)


def _season_reads(**overrides) -> _SeasonReads:
    base = dict(
        first_day=date(2026, 11, 15),
        rows=[_row(1, fpts=60.0, gp=10, name="Victor Wembanyama", espn_id=101, team="SAS", pts=40),
              _row(9, fpts=22.0, gp=3, name="Rookie", espn_id=109, team="DEN", pts=14),
              _row(8, fpts=0.0, gp=0, name="Nobody Yet", team="DEN")],
        as_of=date(2026, 11, 14),
        injuries={2: draft_in_season.LiveInjury("OUT", "Knee"), 1: draft_in_season.LiveInjury("QUESTIONABLE", None)},
        calendar=(
            draft_in_season.DatedWeek(date(2026, 11, 9), SampleWeek(4, tuple(frozenset({"DEN", "SAS"}) for _ in range(7)))),
            draft_in_season.DatedWeek(date(2026, 11, 16), SampleWeek(5, (frozenset({"DEN"}),) * 7)),
        ),
    )
    base.update(overrides)
    return _SeasonReads(**base)


def _stored(day: date, *espn: int) -> draft_live.StoredRanks:
    """The boards stored by `day`, ESPN's points board ranking `espn` in that order."""
    board = draft_live.BoardRanks(espn_as_of=day, espn={
        pid: draft_live.EspnNow(rank=n, value=None, since=day, since_first_stored=False)
        for n, pid in enumerate(espn, start=1)})
    return draft_live.StoredRanks(as_of=day, day=None, week=None, boards={BOARD_POINTS: board})


def test_in_season_the_facts_carry_this_season_and_everyone_it_may_show(fake_tables):
    reads = _season_reads()
    fake_tables["season_reads"] = reads
    fake_tables["carried"] = frozenset({7})         # the pricing engine values him this morning
    fake_tables["ranks"] = _stored(date(2026, 11, 15), 1, 8)      # ESPN ranks 8 now, and never in October

    facts = engine.fetch_facts(frozenset(), None)

    # this season's rows, today's injuries and the stored boards go on as they were read; the
    # service blends and prices them
    assert facts.reads is reads and facts.calendar == reads.calendar
    assert facts.ranks is fake_tables["ranks"] and fake_tables["ranks_asked"] == [reads.first_day]
    # the pool is still the one before this season's games
    assert set(facts.priors.pool) == {1, 2} and facts.priors.pool[1].fpts_avg == 50.0
    # names are read for this season's players with a game, for whoever the engine carries, and for
    # everyone ESPN ranks this morning
    assert fake_tables["wanted"] == {1, 2, 9, 7, 8}


def test_in_season_with_no_calendar_nobody_is_asked_whom_the_engine_carries(fake_tables, monkeypatch):
    fake_tables["season_reads"] = _season_reads(calendar=())
    monkeypatch.setattr(engine.live_projection, "carried", lambda season, day: pytest.fail("read"))

    assert fake_tables["wanted"] is None
    engine.fetch_facts(frozenset(), None)
    assert fake_tables["wanted"] == {1, 2, 9}


def test_a_recap_reads_the_boards_of_the_day_the_room_was_drafted(fake_tables, monkeypatch):
    """Whatever day it is read on: in season, or after it, when the board itself is the preseason's."""
    monkeypatch.setattr(DraftBoardService, "_draft_day", staticmethod(lambda session_id, season: date(2026, 11, 15)))
    fake_tables["ranks"] = _stored(date(2026, 11, 15), 1)

    for reads in (_season_reads(first_day=date(2027, 1, 20)), None):
        fake_tables.update(season_reads=reads, ranks_asked=[])
        assert engine.fetch_facts(frozenset(), 77, graded=True).ranks is fake_tables["ranks"]
        assert fake_tables["ranks_asked"] == [date(2026, 11, 15)]


def test_a_preseason_board_and_the_recap_of_a_preseason_draft_read_no_stored_boards(fake_tables, monkeypatch):
    monkeypatch.setattr(DraftBoardService, "_draft_day", staticmethod(lambda session_id, season: None))

    assert engine.fetch_facts(frozenset(), 77).ranks is None
    # an October draft graded in December: the board prices nothing of today's into it either way
    assert engine.fetch_facts(frozenset(), 77, graded=True).ranks is None
    assert fake_tables["ranks_asked"] == []


# ---- what a draft held in season reads on top --------------------------------------------------


@pytest.fixture
def season(monkeypatch):
    """Nov 15 of a season that opened Oct 20, with the in-season reads stood in for. `state["room"]`
    is the room's stored row."""
    state = {"room": None, "today": date(2026, 11, 15)}
    bounds = SimpleNamespace(opening_night=date(2026, 10, 20), regular_season_end=date(2027, 4, 11))
    rows = [_row(1, fpts=60.0, gp=10, name="Victor Wembanyama", team="SAS")]
    week = draft_in_season.DatedWeek(date(2026, 11, 9), SampleWeek(4, (frozenset({"SAS"}),)))

    monkeypatch.setattr(module.schedule_service, "get_nba_today", lambda: state["today"])
    monkeypatch.setattr(module.schedule_service, "get_season_bounds", lambda season: bounds)
    monkeypatch.setattr(module.DraftSession, "select",
                        classmethod(lambda cls, *fields: _Query([state["room"]] if state["room"] else [])))
    monkeypatch.setattr(module.draft_in_season, "load_season_rows", lambda season: (date(2026, 11, 14), rows))
    monkeypatch.setattr(module.draft_in_season, "load_live_injuries", lambda day: {1: draft_in_season.LiveInjury("DAY_TO_DAY", "Knee")})
    monkeypatch.setattr(module, "nba_date_et", lambda: date(2026, 11, 15))
    monkeypatch.setattr(DraftBoardService, "_dated_calendar", staticmethod(lambda: (week,)))
    state.update(rows=rows, week=week)
    return state


def _room(kind="live", status="active", started_at=None, created_at=datetime(2026, 11, 15, 18)):
    return SimpleNamespace(kind=kind, status=status, started_at=started_at, created_at=created_at)


def test_a_draft_held_in_season_reads_this_season_and_todays_report(season):
    reads = DraftBoardService._season_reads(None, SEASON)

    assert reads == _SeasonReads(first_day=date(2026, 11, 15), rows=season["rows"], as_of=date(2026, 11, 14),
                                 injuries={1: draft_in_season.LiveInjury("DAY_TO_DAY", "Knee")},
                                 calendar=(season["week"],), season_end=date(2027, 4, 11))

    # a room drafting now reads the same
    season["room"] = _room()
    assert DraftBoardService._season_reads(77, SEASON) == reads


def test_a_room_on_the_preseason_valuation_reads_nothing_more(season):
    # a room that drafted in October keeps October's board
    season["room"] = _room(status="completed", started_at=datetime(2026, 10, 12, 23))
    assert DraftBoardService._season_reads(77, SEASON) is None
    # an import records a draft that already happened
    season["room"] = _room(kind="import")
    assert DraftBoardService._season_reads(77, SEASON) is None
    # before opening night, and after the regular season
    season["room"] = None
    season["today"] = date(2026, 10, 1)
    assert DraftBoardService._season_reads(None, SEASON) is None
    season["today"] = date(2027, 5, 1)
    assert DraftBoardService._season_reads(None, SEASON) is None


def test_the_day_a_room_was_drafted_stays_when_today_moves_on(season):
    # 7 PM ET on Nov 15, read in January and after the season
    season["room"] = _room(status="completed", started_at=datetime(2026, 11, 16, 0))
    for today in (date(2026, 11, 15), date(2027, 1, 20), date(2027, 5, 1)):
        season["today"] = today
        assert DraftBoardService._draft_day(77, SEASON) == date(2026, 11, 15)
    # drafted in October
    season["room"] = _room(status="completed", started_at=datetime(2026, 10, 12, 23))
    assert DraftBoardService._draft_day(77, SEASON) is None


def test_a_season_with_no_calendar_is_the_preseason_valuation(season, monkeypatch):
    def missing(season):
        raise FileNotFoundError("no calendar on disk")

    monkeypatch.setattr(module.schedule_service, "get_season_bounds", missing)
    assert DraftBoardService._season_reads(None, SEASON) is None
    season["room"] = _room()
    assert DraftBoardService._draft_day(77, SEASON) is None


def test_the_dated_calendar_reads_every_week_and_all_of_a_merged_one(monkeypatch):
    calendar = [
        {"matchup_number": 3, "start_date": date(2026, 11, 2), "game_span": 7,
         "games": {"DEN": {"0": True, "3": True}, "BOS": {"1": True}}},
        {"matchup_number": 18, "start_date": date(2027, 2, 8), "game_span": 14, "games": {"DEN": {"13": True}}},
    ]
    monkeypatch.setattr(module.schedule_service, "iter_weeks", lambda: iter(calendar))

    weeks = DraftBoardService._dated_calendar()

    assert [(w.start, w.week.number) for w in weeks] == [(date(2026, 11, 2), 3), (date(2027, 2, 8), 18)]
    first, merged = (w.week.days for w in weeks)
    assert len(first) == 7 and len(merged) == 14
    assert first[0] == {"DEN"} and first[1] == {"BOS"} and first[2] == set()
    assert merged[13] == {"DEN"}

    def missing():
        raise FileNotFoundError("no calendar on disk")

    monkeypatch.setattr(module.schedule_service, "iter_weeks", missing)
    assert DraftBoardService._dated_calendar() == ()


# ---- where the draft has got to -----------------------------------------------------------------


def _geometry(used=(), keepers=(), **session):
    base = dict(session_id=77, my_slot=3, league_size=4, rounds=13)
    base.update(session)
    found = DraftBoardService._with_geometry(BoardSession(**base),
                                             _Picks(used_picks=tuple(used), keeper_picks=tuple(keepers)))
    return found.draft_front, found.my_next_pick, found.my_following_pick


def test_my_next_two_turns_are_counted_from_the_front():
    # Three picks into a four-team snake: the front is 4, seat 3 picks at 6 and then 11.
    assert _geometry(used=(1, 2, 3)) == (4, 6, 11)
    # Nothing drafted yet: my first turn is my seat's
    assert _geometry() == (1, 3, 6)


def test_on_the_clock_the_pick_on_the_clock_is_my_next_pick():
    """While I am picking, everything on the board is available now: the pick on the clock is my
    next pick (James, 2026-11-26)."""
    assert _geometry(used=(1, 2, 3, 4, 5)) == (6, 6, 11)


def test_the_front_is_one_past_the_last_pick_made_not_the_lowest_unused_number():
    # An undo left pick 2 open; the draft is still at 6.
    assert _geometry(used=(1, 3, 4, 5)) == (6, 6, 11)


def test_the_front_steps_over_keepers_when_it_finds_my_turn():
    """A keeper is spent before the draft starts: it neither moves the front nor counts as my
    turn, so availability is asked about the pick I actually get to use."""
    assert _geometry(used=(1, 2, 3, 6), keepers=(6,)) == (4, 11, 14)
    # a keeper on the front itself: the draft is at the pick after it
    assert _geometry(used=(1, 2, 3, 4), keepers=(4,)) == (5, 6, 11)


def test_a_room_with_no_seat_confirmed_has_no_next_pick():
    assert _geometry(used=(1, 2, 3), my_slot=None) == (4, None, None)
    # nor does a draft that is no snake, or one whose size nobody knows
    assert _geometry(used=(1, 2, 3), draft_type="auction") == (4, None, None)
    assert _geometry(used=(1, 2, 3), league_size=None) == (4, None, None)


def test_no_turn_is_counted_past_the_end_of_the_draft():
    # Four teams, two rounds: seat 3 picks at 3 and 6, and never again.
    assert _geometry(used=(1, 2, 3), rounds=2) == (4, 6, None)
    assert _geometry(used=range(1, 9), rounds=2) == (9, None, None)


def test_the_stateless_board_has_no_draft_to_count_from():
    session = BoardSession(my_slot=3, league_size=4, rounds=13)
    assert DraftBoardService._with_geometry(session, _Picks(used_picks=(1, 2, 3))) is session


def test_a_board_session_is_the_rooms_own_facts():
    ctx = SimpleNamespace(session_id=77, my_slot=3, rounds=13, league_size=4, draft_type="snake",
                          punts=["tov", "ft_pct"], espn_league_id=426893737)

    session = BoardSession.of(ctx, rank_source="espn", board_source="my_team", playoff_weight=3.0)

    assert session == BoardSession(session_id=77, my_slot=3, rounds=13, league_size=4, draft_type="snake",
                                   punts=("tov", "ft_pct"), rank_source="espn", board_source="my_team",
                                   playoff_weight=3.0, espn_league_id=426893737)
    # what nobody asked for: Court Vision's cards, ESPN's order, the default weight on playoff weeks
    plain = BoardSession.of(ctx)
    assert (plain.rank_source, plain.board_source, plain.playoff_weight) == ("cv", "espn", DEFAULT_PLAYOFF_WEIGHT)
    assert (plain.draft_front, plain.my_next_pick, plain.my_following_pick) == (None, None, None)


@pytest.mark.parametrize("raw,expected", [
    (None, DEFAULT_PLAYOFF_WEIGHT), ("abc", DEFAULT_PLAYOFF_WEIGHT), ("1", 1.0),
    (1.2, 1.0), (1.3, 1.5), (2.4, 2.0), (2.6, 3.0), (9, 4.0), (0, 1.0),
])
def test_playoff_weight_snaps_to_the_offered_steps(raw, expected):
    assert playoff_weight_of(raw) == expected


# ---- the order the rows come back in ------------------------------------------------------------


def _board_row(player_id, cv_rank=None, market_rank=None, room_rank=None) -> DraftBoardRow:
    return DraftBoardRow(player_id=player_id, name=f"P{player_id}",
                         value_source="market" if cv_rank is None else "projection",
                         cv_rank=cv_rank, market_rank=market_rank, room_rank=room_rank)


def _ordered(basis):
    rows = [
        _board_row(1, cv_rank=1, market_rank=2, room_rank=3),
        _board_row(2, cv_rank=2, market_rank=None, room_rank=1),      # ESPN doesn't rank him
        _board_row(3, cv_rank=3, market_rank=1, room_rank=None),      # I can't draft him (a cap)
        _board_row(4, cv_rank=None, market_rank=3),                   # a rookie only ESPN ranks
        _board_row(5, cv_rank=4, market_rank=None, room_rank=2),
        _board_row(6),                                                # nobody ranks him
    ]
    DraftBoardService._sort_rows(rows, basis)
    return [r.player_id for r in rows]


def test_espns_board_puts_a_rookie_at_his_espn_rank_and_the_unranked_after_in_cvs_order():
    assert _ordered("espn") == [3, 1, 4, 2, 5, 6]


def test_cvs_board_trails_with_those_only_espn_ranks():
    assert _ordered("cv") == [1, 2, 3, 5, 4, 6]


def test_my_teams_board_is_the_room_rank_then_cvs_order_then_espns():
    assert _ordered("my_team") == [2, 5, 1, 3, 4, 6]


# ---- positions ----------------------------------------------------------------------------------


def _facts(market) -> SimpleNamespace:
    return module.BoardFacts(season=SEASON, picks=_Picks(), priors=None, market=market)


def test_the_primary_position_is_espns_one_based_id_from_the_market_only():
    facts = _facts({
        1: {"default_position_id": 5}, 2: {"default_position_id": 1}, 3: {"default_position_id": 4},
        4: {"default_position_id": None}, 5: {}, 6: {"default_position_id": 0}, 7: {"default_position_id": 99},
    })
    assert DraftBoardService._primary_positions(facts) == {1: "C", 2: "PG", 3: "PF"}


def test_the_lineup_slots_are_espns_zero_based_ids_less_the_seats_nobody_starts_in():
    facts = _facts({
        # a centre: C, PF/C... and bench and IR, which say nothing about where he can start
        1: {"eligible_slot_ids": [4, 9, 10, 11, 12, 13]},
        2: {"eligible_slot_ids": [0, 5, 11]},
        3: {"eligible_slot_ids": [12, 13]},             # bench and IR alone: nothing usable
        4: {"eligible_slot_ids": None}, 5: {},
        6: {"eligible_slot_ids": ["4", 4.0, 999, 11]},  # only whole numbers ESPN names
    })
    assert DraftBoardService._eligible_slots(facts) == {
        1: ["C", "PF/C", "F/C", "UT"], 2: ["PG", "G", "UT"], 6: ["UT"],
    }


# ---- the league's shape, and a market row's flag ------------------------------------------------


def test_a_leagues_lineup_and_caps_are_its_own():
    scoring = resolve_scoring(_league(position_limits={"C": 4}, roster_slots={"PG": 1, "UT": 2, "BE": 3}))
    assert DraftBoardService._roster_slots(scoring) == {"PG": 1, "UT": 2, "BE": 3}
    assert DraftBoardService._position_limits(scoring) == {"C": 4}


def test_a_league_less_room_fields_espns_default_lineup_and_no_caps():
    """A mock or a manual room: thirteen roster spots, ten of them starters, what an ESPN mock
    lobby drafts for."""
    scoring = resolve_scoring_for_room(None, "categories")
    slots = DraftBoardService._roster_slots(scoring)
    assert slots == NBA.usual_lineup and slots is not NBA.usual_lineup
    assert sum(slots.values()) == 14 and sum(n for k, n in slots.items() if k not in ("BE", "IR")) == 10
    assert DraftBoardService._position_limits(scoring) == {}


def test_a_league_whose_settings_never_synced_has_no_lineup_to_assume():
    scoring = resolve_scoring(_league(roster_slots={}, position_limits=None))
    assert DraftBoardService._roster_slots(scoring) == {}
    assert DraftBoardService._position_limits(scoring) == {}


def test_the_drafts_size_is_the_rooms_pick_order_else_the_leagues():
    scoring = resolve_scoring(_league())
    assert DraftBoardService._league_size(scoring, BoardSession(league_size=10)) == 10
    assert DraftBoardService._league_size(scoring, BoardSession()) == 4
    assert DraftBoardService._league_size(resolve_scoring(_league(draft_settings={})), BoardSession()) is None
    assert DraftBoardService._league_size(resolve_scoring_for_room(None, "points"), BoardSession()) is None


def test_a_healthy_market_flag_is_no_flag():
    def flag(market):
        return DraftBoardService._injury_of(_facts({1: market}), 1)

    assert flag({"injury_status": "OUT"}) == "OUT" and flag({"injury_status": "DAY_TO_DAY"}) == "DAY_TO_DAY"
    assert flag({"injury_status": "ACTIVE"}) is None and flag({"injury_status": "normal"}) is None
    assert flag({"injury_status": None}) is None and flag({}) is None
