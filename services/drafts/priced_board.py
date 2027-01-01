"""What a draft board reads in a sport whose players' seasons the features service has itself (`SportFacts.draft_seasons`
says "priced"; baseball).

Basketball's board sends a line for everybody it knows of: a projection, last season's, this season's. Here none is sent.
What is left to read is who the players are, whom ESPN says to draft, the room's picks and the sport's calendar, and it
comes back as the same `BoardFacts`, so the request, the rows and the recap are the same code for every sport.

There are no stored daily boards either, so ESPN's list is one thing before the season and in it: whom it said to draft
as of a day. That is today for a room that drafts, and the day it drafted for a recap.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Optional

from cv_core.season_calendar import Calendar
from services.drafts import draft_in_season
from services.drafts.draft_board_service import BoardFacts, DraftBoardService, _Priors, _SeasonReads
from services.scoring.fantasy_weeks import SampleWeek
from services.sports.base import SportFacts

Span = tuple[Optional[date], Optional[date]]


def dated_calendar(calendar: Calendar) -> tuple[draft_in_season.DatedWeek, ...]:
    """Every fantasy week, its days as the teams that play, once for each game. Empty while the season has no calendar."""
    try:
        return tuple(draft_in_season.DatedWeek(week["start_date"], SampleWeek(week["matchup_number"], tuple(
            tuple(team for game in calendar.games_on_date(week["start_date"] + timedelta(days=day))
                  for team in (game["homeTeam"], game["awayTeam"]))
            for day in range(week["game_span"])))) for week in calendar.iter_weeks())
    except FileNotFoundError:
        return ()


def season_span(calendar: Calendar) -> Span:
    """Its first day and its last; a pair of None while the season has no calendar."""
    try:
        bounds = calendar.bounds()
    except (FileNotFoundError, ValueError):
        return None, None
    return bounds.opening_night, bounds.regular_season_end


def list_day(span: Span, today: date, *, kind: Optional[str], drafted: Optional[date], graded: bool) -> date:
    """The day whose ESPN list a room goes by. Nobody recorded when an imported draft was held, so its recap goes by the
    last list before the season."""
    if not graded:
        return today
    if kind in draft_in_season.PRESEASON_ONLY_KINDS:
        return min(today, span[0] - timedelta(days=1)) if span[0] is not None else today
    return drafted or today


def fetch_facts(facts: SportFacts, my_ids: frozenset[int], session_id: Optional[int], *, graded: bool) -> BoardFacts:
    """One trip to the database (`draft_board_engine.fetch_facts`)."""
    today = facts.today()
    season = facts.sport.season_on(today)
    calendar = facts.sport.calendar(season)
    span = season_span(calendar)
    kind, drafted = DraftBoardService._drafted(session_id, today)
    picks = DraftBoardService._read_picks(session_id, facts.sport.key)
    listed = facts.draft_list(list_day(span, today, kind=kind, drafted=drafted, graded=graded))
    people = facts.draft_people(season, {*listed.players, *picks.session_picked, *my_ids})
    hurt = {pid: person.injury for pid, person in people.items() if person.injury}

    first_day = draft_in_season.games_from(today, *span, kind=kind, started=drafted)
    weeks = dated_calendar(calendar)
    return BoardFacts(
        season=season, picks=picks,
        priors=_Priors(pool={}, source={}, value_season={}, last_season_gp={}, projected_gp={}, game_rates={},
                       projections_as_of=None, projection_source="cv"),
        market=listed.players, market_as_of=listed.as_of,
        names={pid: (person.name or "", person.espn_id) for pid, person in people.items()},
        current_team={pid: person.team for pid, person in people.items()},
        calendar=weeks,
        reads=None if first_day is None else _SeasonReads(
            first_day=first_day, rows=[], as_of=None, calendar=weeks, season_end=span[1],
            injuries={pid: draft_in_season.LiveInjury(status, None) for pid, status in hurt.items()}),
        priced=True,
        primary={pid: person.position for pid, person in people.items() if person.position},
        slots={pid: list(person.slots) for pid, person in people.items() if person.slots},
        hurt=hurt,
    )
