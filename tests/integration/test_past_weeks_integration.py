"""
Finished weeks against real SQL: stored lineups (migration 0029's tables, as the
nightly pipeline writes them) and box scores read back by `past_week_service`,
with no provider read.
"""

import json
from datetime import date, time
from types import SimpleNamespace

import pytest

from cv_core.errors import BadRequestError, NotFoundError
from cv_core.db.models.lineup_snapshots import LineupSnapshot, LineupSnapshotPlayer
from cv_core.db.models.nba.games import Game
from cv_core.db.models.nba.player_game_stats import PlayerGameStats
from cv_core.db.models.nba.players import Player
from cv_core.db.models.nba.teams import NBATeam
from services.desks import past_week_service as pw
from services.leagues.lineup_snapshot_service import league_ref, public_league_info

pytestmark = pytest.mark.integration

OPENING_NIGHT = date(2026, 10, 20)
MON, TUE, WED = date(2026, 10, 26), date(2026, 10, 27), date(2026, 10, 28)
THU = date(2026, 10, 29)
LINE = {"pts": 20, "reb": 5, "ast": 5, "stl": 1, "blk": 1, "tov": 2, "min": 30,
        "fgm": 8, "fga": 16, "fg3m": 2, "fg3a": 5, "ftm": 2, "fta": 2}
OWNER = SimpleNamespace(
    team_id=7, user_id=42, league_id=None, league=None,
    league_info_json=json.dumps({"provider": "espn", "league_id": 1001, "team_name": "Goblins", "year": 2027}),
)
INFO = public_league_info(OWNER)
REF = league_ref(INFO)
PERIODS = {"2": [2]}    # the calendar under test is another season's: weeks come from the stored days


def _stored(team_id, name, day, period, opponent, applied, players):
    header = LineupSnapshot.create(
        provider="espn", provider_league_id="1001", season=2027, provider_team_id=team_id, team_name=name,
        scoring_period_id=(day - OPENING_NIGHT).days + 1, nba_date=day, matchup_period_id=period,
        opponent_provider_team_id=opponent, applied_stat_total=applied, player_count=len(players),
    )
    for espn_id, slot in players:
        LineupSnapshotPlayer.create(snapshot=header, player_id=espn_id, player_name=f"Player {espn_id}",
                                    pro_team="SAS" if espn_id < 200 else "NYK", default_position_id=5,
                                    lineup_slot_id=slot)


@pytest.fixture
def week_two(integration_db):
    for abbrev in ("SAS", "NYK"):
        NBATeam.get_or_create(id=abbrev, defaults={"name": abbrev, "city": abbrev,
                                                   "conference": "West", "division": "Southwest"})
    for nba_id, espn_id in ((1, 101), (2, 102), (3, 201), (4, 202)):
        Player.create(id=nba_id, espn_id=espn_id, name=f"Player {espn_id}", name_normalized=f"player {espn_id}")
    for n, day in enumerate((MON, TUE, WED, THU)):
        Game.create(game_id=f"00226000{n}", game_date=day, season="2026-27", home_team="SAS", away_team="NYK",
                    status="final", start_time_et=time(19, 0))
        for nba_id, team, fpts in ((1, "SAS", 50), (2, "SAS", 30), (3, "NYK", 40), (4, "NYK", 20)):
            PlayerGameStats.create(player=nba_id, team=team, game_date=day, game=f"00226000{n}", season="2026-27",
                                   season_type="Regular Season", fpts=fpts, **LINE)
    # Week 2 (Mon-Wed): Goblins (1) start 101 and bench 102; Franz (6) start 201 and bench 202.
    # Thursday opens week 3 against another team.
    for day in (MON, TUE, WED):
        _stored(1, "Goblins", day, 2, 6, 50.0, [(101, 0), (102, 12)])
        _stored(6, "Franz", day, 2, 1, 40.0, [(201, 0), (202, 12)])
    _stored(1, "Goblins", THU, 3, 4, 80.0, [(101, 0), (102, 1)])
    _stored(3, "Someone Else", MON, 2, 9, 999.0, [(202, 0)])


def test_a_finished_week_is_every_day_past_on_the_lineups_that_counted(week_two):
    week = pw._finished_week(7, REF, INFO, PERIODS, 2, date(2026, 11, 2))
    assert week.matchup_period == 2 and [d.date for d in week.days] == ["2026-10-26", "2026-10-27", "2026-10-28"]
    assert {d.day_type for d in week.days} == {"past"}
    mon = week.days[0]
    assert (mon.your_team.team_name, mon.opponent_team.team_name) == ("Goblins", "Franz")
    assert [(p.player_id, p.lineup_slot, p.fpts) for p in mon.your_team.roster] == [(101, "PG", 50.0), (102, "BE", 30.0)]
    assert mon.your_team.total_fpts == 50.0 and mon.opponent_team.total_fpts == 40.0      # benches never count
    assert mon.your_team.roster_source == "snapshot" and mon.opponent_team.roster_source == "snapshot"
    final = week.final
    assert (final.your_score, final.opponent_score, final.result, final.score_source) == (150.0, 120.0, "win", "provider")


def test_a_week_short_of_espns_totals_is_scored_from_the_box_scores(week_two):
    LineupSnapshot.update(applied_stat_total=None).where(
        (LineupSnapshot.provider_team_id == 6) & (LineupSnapshot.nba_date == TUE)).execute()
    final = pw._finished_week(7, REF, INFO, PERIODS, 2, date(2026, 11, 2)).final
    assert (final.your_score, final.opponent_score, final.score_source) == (150.0, 120.0, "box_scores")


def test_a_missing_day_lists_the_weeks_nearest_stored_roster_and_counts_everyone(week_two):
    LineupSnapshot.delete().where((LineupSnapshot.provider_team_id == 6) & (LineupSnapshot.nba_date == WED)).execute()
    week = pw._finished_week(7, REF, INFO, PERIODS, 2, date(2026, 11, 2))
    wed = week.days[2]
    assert wed.opponent_team.roster_source == "current"
    assert wed.opponent_team.total_fpts == 60.0                # no record that day: 201 and 202 both count
    assert week.final.score_source == "box_scores" and week.final.opponent_score == 140.0


def test_a_missing_day_takes_the_stored_roster_nearest_it(week_two):
    # The opponent's Tuesday is missing and Wednesday's roster has lost 201: Monday and
    # Wednesday are both a day away, and the earlier one stands in.
    LineupSnapshot.delete().where((LineupSnapshot.provider_team_id == 6) & (LineupSnapshot.nba_date == TUE)).execute()
    wed = LineupSnapshot.get((LineupSnapshot.provider_team_id == 6) & (LineupSnapshot.nba_date == WED))
    LineupSnapshotPlayer.delete().where((LineupSnapshotPlayer.snapshot == wed) & (LineupSnapshotPlayer.player_id == 201)).execute()
    tue = pw._finished_week(7, REF, INFO, PERIODS, 2, date(2026, 11, 2)).days[1]
    assert tue.opponent_team.roster_source == "current"
    assert sorted(p.player_id for p in tue.opponent_team.roster) == [201, 202]


def test_the_season_lists_finished_weeks_only(week_two):
    data = pw._season(7, REF, INFO, PERIODS, date(2026, 10, 29))        # Thursday: week 3 under way
    assert [w.matchup_period for w in data.weeks] == [2]
    (week,) = data.weeks
    assert (week.start_date, week.end_date, week.opponent_team_name) == ("2026-10-26", "2026-10-28", "Franz")
    assert (week.days, week.stored_days) == (3, 3)
    assert (week.final.your_score, week.final.opponent_score, week.final.result) == (150.0, 120.0, "win")


def test_a_week_not_stored_or_not_over_is_refused(week_two):
    with pytest.raises(NotFoundError):
        pw._finished_week(7, REF, INFO, PERIODS, 1, date(2026, 11, 2))
    with pytest.raises(BadRequestError):
        pw._finished_week(7, REF, INFO, PERIODS, 3, date(2026, 10, 29))


def test_the_teams_id_is_learned_from_its_name_when_not_saved(week_two):
    # INFO carries no ESPN team id: the stored days under "Goblins" name it.
    assert INFO.espn_team_id is None
    assert pw._own_id(REF, INFO) == 1
