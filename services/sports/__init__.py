"""
What a sport's calendar and tables say, asked the same way for each.

A board, a matchup and its days are worked out once, for any sport, in terms of lineup days: the days a
lineup is set for. In basketball and baseball that is a day; in football it is a week, filed under the
Tuesday ESPN's scoring period opens on. What differs between the sports is answered here, by `facts_of(league)`:

    facts = facts_of(league_info)               a usr.leagues row, a LeagueInfo: whatever carries `sport`
    facts.today()                               the lineup day we are in
    facts.period_of(day), facts.day_of(17)      ESPN's scoring period of a lineup day, and back
    facts.games(days)                           who plays whom, by lineup day
    facts.box_scores(ids, days)                 what players did, by (player, lineup day)
    facts.points(row, scoring, "QB")            what a row is worth in a league

`basketball`, `football` and `baseball` are the three. Nothing else in the services reads one sport's tables on behalf
of code that serves both.

`ON_OFFER` says which of them people can have a team of. A sport that isn't in it is built and tested, and
nobody using the app meets it: its teams can't be added, and no list names it.
"""

from __future__ import annotations

from typing import Any

from cv_core.sports import MLB, NBA, NFL, Sport, get_sport, sport_of
from services.sports.base import GameOn, SportFacts
from services.sports.baseball import Baseball
from services.sports.basketball import Basketball
from services.sports.football import Football

BASKETBALL = Basketball()
FOOTBALL = Football()
BASEBALL = Baseball()
_FACTS: dict[str, SportFacts] = {NBA.key: BASKETBALL, NFL.key: FOOTBALL, MLB.key: BASEBALL}

#: The sports people can add a team of. Football waits for a season to be tried in (James, 2026-12-29), and
#: baseball for its site and for a league of 2027 to have been read.
ON_OFFER: tuple[Sport, ...] = (NBA,)

__all__ = ["BASEBALL", "BASKETBALL", "FOOTBALL", "ON_OFFER", "GameOn", "SportFacts", "facts_for", "facts_of", "on_offer"]


def on_offer(sport: Sport | str | None) -> bool:
    """Whether people can add a team of this sport."""
    return (sport if isinstance(sport, Sport) else get_sport(sport)) in ON_OFFER


def facts_for(sport: Sport | str | None) -> SportFacts:
    """The facts of a sport, by itself or by its key; basketball's when none is named."""
    return _FACTS[(sport if isinstance(sport, Sport) else get_sport(sport)).key]


def facts_of(league: Any) -> SportFacts:
    """The facts of a league's sport; basketball's when there is no league, or it says none."""
    return _FACTS[sport_of(league).key]
