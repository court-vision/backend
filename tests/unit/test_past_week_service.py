"""Finished weeks from stored days: their spans, opponents and finals (`services.desks.past_week_service`)."""

from datetime import date

import pytest

from schemas.matchup import DailyMatchupData, DailyMatchupPlayerStats, DailyMatchupTeam
from services.desks import past_week_service as pw
from services.desks.past_week_service import StoredWeek, TeamDay
from services.scoring import CategoryDef, CategoryScoring, DEFAULT_POINT_WEIGHTS
from services.scoring.resolver import ResolvedScoring

pytestmark = pytest.mark.unit

POINTS = ResolvedScoring("points", None, False, dict(DEFAULT_POINT_WEIGHTS))
CATS = ResolvedScoring("categories", None, True, dict(DEFAULT_POINT_WEIGHTS),
                       CategoryScoring([CategoryDef.for_key(k) for k in ("pts", "reb", "fg_pct")]))

MON, TUE, WED, THU = date(2026, 11, 30), date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)


def _day(day, period=7, opponent=6, applied=100.0, team=1, name="Goblins"):
    return TeamDay(team_id=team, team_name=name, day=day, period=period, opponent=opponent, applied=applied)


@pytest.fixture
def calendar(monkeypatch):
    """League week 7 is Mon-Wed on the calendar; any other week is off it."""
    def dates_for(ids):
        return (MON, WED) if ids == [7] else None
    monkeypatch.setattr(pw.schedule_service, "get_dates_for_scoring_periods", dates_for)


def test_a_week_spans_its_calendar_days_and_takes_the_opponent_most_days_name(calendar):
    own = [_day(MON, opponent=6), _day(TUE, opponent=9), _day(WED, opponent=6)]
    (week,) = pw.stored_weeks(own, {})
    assert (week.period, week.start, week.end, week.opponent) == (7, MON, WED, 6)
    assert week.dates == [MON, TUE, WED] and sorted(week.own) == [MON, TUE, WED]


def test_a_day_stored_without_its_week_joins_the_week_its_date_is_in(calendar):
    own = [_day(MON), _day(TUE, period=None), _day(WED)]
    (week,) = pw.stored_weeks(own, {})
    assert sorted(week.own) == [MON, TUE, WED]


def test_the_opponent_counts_the_untagged_days_too(calendar):
    own = [_day(MON, opponent=6), _day(TUE, period=None, opponent=9), _day(WED, period=None, opponent=9)]
    (week,) = pw.stored_weeks(own, {})
    assert week.opponent == 9 and sorted(week.own) == [MON, TUE, WED]


def test_a_tagged_day_stays_with_its_own_week_where_spans_overlap(calendar):
    # Week 7 is Mon-Wed on the calendar; week 8 is off it, spanned by its own Wed and Thu.
    own = [_day(MON), _day(TUE), _day(WED, period=8, opponent=4), _day(THU, period=8, opponent=4)]
    seven, eight = pw.stored_weeks(own, {})
    assert sorted(seven.own) == [MON, TUE] and sorted(eight.own) == [WED, THU]
    assert eight.opponent == 4


def test_the_stored_days_span_the_week_when_the_calendar_does_not_hold_them(calendar):
    # The league's week 8 is not on the calendar: the stored days decide.
    own = [_day(WED, period=8), _day(THU, period=8)]
    (week,) = pw.stored_weeks(own, {})
    assert (week.start, week.end) == (WED, THU)


def test_the_calendar_span_gives_way_when_a_stored_day_falls_outside_it(calendar):
    own = [_day(TUE), _day(THU)]                      # Thursday tagged week 7, past the calendar's Wednesday
    (week,) = pw.stored_weeks(own, {})
    assert (week.start, week.end) == (TUE, THU)


def test_a_calendar_week_is_over_once_its_last_day_has_passed(calendar):
    (week,) = pw.stored_weeks([_day(MON), _day(TUE)], {})
    assert week.on_calendar and week.end == WED
    assert pw.finished_weeks([week], WED) == [] and pw.finished_weeks([week], THU) == [week]


def test_a_week_off_the_calendar_is_over_only_once_a_later_week_is_stored(calendar):
    # Week 8 is off the calendar: its last stored day (Wednesday) may not be its last day.
    own = [_day(TUE, period=8), _day(WED, period=8)]
    (week,) = pw.stored_weeks(own, {})
    assert not week.on_calendar
    assert pw.finished_weeks([week], date(2026, 12, 10)) == []
    later = pw.stored_weeks(own + [_day(THU, period=9)], {})
    assert [w.period for w in pw.finished_weeks(later, date(2026, 12, 10))] == [8]


def test_provider_points_need_every_day_of_both_sides():
    week = StoredWeek(period=7, start=MON, end=TUE, opponent=6)
    applied = {(1, MON): 157.0, (1, TUE): 252.0, (6, MON): 220.0, (6, TUE): 201.0}
    assert pw.provider_points(week, applied, 1) == (409.0, 421.0)
    assert pw.provider_points(week, {**applied, (6, TUE): None}, 1) is None
    assert pw.provider_points(week, {k: v for k, v in applied.items() if k != (1, TUE)}, 1) is None
    assert pw.provider_points(StoredWeek(period=7, start=MON, end=TUE), applied, 1) is None


def _p(pid, slot_id, fpts, **line):
    stats = dict(pts=line.get("pts", 10), reb=line.get("reb", 5), ast=0, stl=0, blk=0, tov=0, min=30,
                 fgm=line.get("fgm", 4), fga=line.get("fga", 8), fg3m=0, fg3a=0, ftm=0, fta=0)
    return DailyMatchupPlayerStats(player_id=pid, name=f"P{pid}", team="SAS", position="C", had_game=True,
                                   lineup_slot_id=slot_id, fpts=fpts, **stats)


def _built(day, mine, theirs, you_total, opp_total, source="snapshot"):
    return DailyMatchupData(
        date=day.isoformat(), day_type="past", day_of_week="Mon", day_index=0, matchup_period=7,
        matchup_period_start=MON.isoformat(), matchup_period_end=TUE.isoformat(),
        your_team=DailyMatchupTeam(team_name="Goblins", team_id=1, total_fpts=you_total, roster=mine, roster_source=source),
        opponent_team=DailyMatchupTeam(team_name="Franz", team_id=6, total_fpts=opp_total, roster=theirs,
                                       roster_source=source),
    )


def test_a_points_final_takes_espns_totals_when_it_has_them_else_ours():
    days = [_built(MON, [_p(1, 0, 30)], [_p(2, 0, 40)], 30.0, 40.0), _built(TUE, [_p(1, 0, 25)], [_p(2, 0, 10)], 25.0, 10.0)]
    espn = pw.final_from_days(days, POINTS, "Goblins", "Franz", (56.0, 50.0))
    assert (espn.your_score, espn.opponent_score, espn.result, espn.score_source) == (56.0, 50.0, "win", "provider")
    ours = pw.final_from_days(days, POINTS, "Goblins", "Franz", None)
    assert (ours.your_score, ours.opponent_score, ours.result, ours.score_source) == (55.0, 50.0, "win", "box_scores")
    assert pw.final_from_days(days, POINTS, "G", "F", (50.0, 50.0)).result == "tie"


def test_a_category_final_counts_the_active_spots_and_rates_from_makes():
    # Monday: your bench big's 40 points never count. Tuesday has no record (today's roster stood in): all count.
    days = [
        _built(MON, [_p(1, 0, 20, pts=10, reb=5, fgm=4, fga=8), _p(3, 12, 50, pts=40, reb=20, fgm=16, fga=20)],
               [_p(2, 0, 20, pts=12, reb=4, fgm=6, fga=10)], 20.0, 20.0),
        _built(TUE, [_p(1, None, 20, pts=10, reb=5, fgm=1, fga=10)], [_p(2, None, 20, pts=12, reb=4, fgm=5, fga=10)],
               20.0, 20.0, source="current"),
    ]
    final = pw.final_from_days(days, CATS, "Goblins", "Franz", (999.0, 0.0))   # ESPN's points never decide a category week
    items = {i.key: (i.you, i.opp, i.winner) for i in final.category_comparison.items}
    assert items["pts"] == (20.0, 24.0, "opp")
    assert items["reb"] == (10.0, 8.0, "you")
    assert items["fg_pct"] == (round(5 / 18, 4), 0.55, "opp")
    assert (final.your_score, final.opponent_score, final.result) == (1.0, 2.0, "loss")
    assert (final.scoring_format, final.score_source) == ("categories", "box_scores")


def test_a_days_stat_line_counts_its_double_double_and_triple_double():
    from services.leagues.matchup_days import player_stat_line

    def player(**stats):
        base = dict(player_id=1, name="Victor Wembanyama", team="SAS", position="C", had_game=True, fpts=50.0,
                    pts=0, reb=0, ast=0, stl=0, blk=0, tov=0, min=34, fgm=0, fga=0, fg3m=0, fg3a=0, ftm=0, fta=0)
        return DailyMatchupPlayerStats(**{**base, **stats})

    line = player_stat_line(player(pts=24, reb=12, blk=10))
    assert (line.dd, line.td) == (1.0, 1.0)
    line = player_stat_line(player(pts=24, reb=12, blk=4))
    assert (line.dd, line.td) == (1.0, 0.0)
    assert player_stat_line(player(pts=30, reb=8)).dd == 0.0
