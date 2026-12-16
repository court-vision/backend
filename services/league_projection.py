"""
League projections: every roster's weeks ahead under the league's own scoring, the
league's projections as the benchmark a team is tested against, and playoff odds
(the Analysis desk plan, step 1).

A team on its own says little: 1,250 points a week is a contender in one league and
a seller in the next. So every roster in the league is projected the same way, and a
team's number is read against the rest: the median, the playoff line (the score of
the last team in, `playoff_teams`-th best) and the best.

**A roster's day.** Each player carries his points per game under the league's
scoring and, from the live projection (`services.live_projection`), the chance he
plays each of his team's games. On every day left, the players whose team plays are
seated in the league's lineup slots best first (`draft_congestion.lineup`, the
matching the draft board already trusts), each at his points times his chance; the
seated values are the roster's day. A day's sum is an expectation, not a lineup: a
manager who sets lineups daily gets close to it. Players on IR are projected like
the rest: the timeline already has them out until their return.

**A week, a matchup.** Calendar weeks are the calendar's (`schedule_service`); a
matchup period is the weeks ESPN maps it to (a two-week playoff round is two).
The current matchup starts from the live score when today's games can be read
(`League.today_left`): what's been played counts as played, and today adds only the
rest of each game, the share of it still to play. A player whose game has started is
held in the slot ESPN has him in (a lineup locks at each game's tip), so the players
still to play are seated in the slots left. Without today's games it starts from
ESPN's settled score (through yesterday) and counts today whole, as projected; either
way a game played today is counted once.

**Weeks the calendar can't count.** The NBA sets some games late (the NBA Cup's
knockout window in December). A week with more empty days than its span explains
is `incomplete`: its rows are flagged, and the per-week averages leave it out,
since every roster is undercounted there alike.

**Playoff odds.** The remaining regular-season matchups are played `SIMULATIONS`
times. Each roster's projection carries a season-long error (`TEAM_SD`) and each
matchup its own noise, whose spread grows with the points still to score
(`WEEK_SD` of a typical week for a typical week). The final records then seed the
playoff field, ties broken by points for (a league that breaks ties head to head
gets points for too: the runs don't track who beat whom), and the bracket is
played over the league's playoff matchups with the same noise, re-paired by seed
each round when the league reseeds. Divisions aren't modeled: the league is one
table. Seeds, playoff and title odds are counts over
the runs. The noise is not yet calibrated against this season's results; the
constants are the prototype's.

The features service projects the league (the Rust port, `/v1/league/projection`, asked through
`league_projection_service.rust_answer`); "Facts in Python, processing in Rust" step 7c deleted the
Python `project` that answered before. What stays here is pure: the shapes a request is built from,
the calendar's weeks and the chance math other readers share.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Mapping, Optional, Sequence

from services.draft_congestion import SampleWeek
from services.live_projection import Run

# A full week's score varies by this share of a typical week (sd), the matchup's noise.
WEEK_SD = 0.08
# A roster's projection is off by this share for the whole season (sd), shared by all its weeks.
TEAM_SD = 0.03
SIMULATIONS = 10_000


# ------------------------------- inputs ------------------------------- #


@dataclass(frozen=True)
class ProjPlayer:
    """One rostered player as the projection sees him."""

    name: str
    team: Optional[str]                     # NBA tricode whose games he plays; None plays none
    value: float                            # points per game he plays, under the league's scoring
    slots: frozenset[str]                   # ESPN lineup slots he can start in
    timeline: tuple[Run, ...] = ()          # chance per game (live projection); empty = `chance`
    chance: float = 1.0                     # chance per game when there is no timeline
    player_id: Optional[int] = None         # NBA id
    projected: bool = True                  # False: valued off stored stats, no live projection
    slot: Optional[str] = None              # the ESPN lineup slot he's in now; None when not known
    unplayed: bool = False                  # True: hasn't played this season, so plays no games
    espn_id: Optional[int] = None           # ESPN id, which names him in a move


@dataclass(frozen=True)
class Roster:
    league_team_id: int
    team_name: str
    players: tuple[ProjPlayer, ...]


@dataclass(frozen=True)
class Standing:
    """A team's record before the current matchup, as ESPN reports it."""

    league_team_id: int
    team_name: str
    rank: int
    wins: int
    losses: int
    ties: int
    points_for: float
    points_against: float


@dataclass(frozen=True)
class Pairing:
    """One matchup of the schedule: its teams and, once scored, their scores."""

    matchup: int
    home: int
    away: Optional[int]                     # None: a bye
    home_score: Optional[float] = None
    away_score: Optional[float] = None
    winner: Optional[str] = None            # home | away | tie, once final


@dataclass(frozen=True)
class DatedWeek:
    """One calendar week: its number, first day, and per day the NBA teams that play."""

    number: int
    start: date
    days: tuple[frozenset[str], ...]

    def dates(self) -> list[date]:
        return [self.start + timedelta(days=i) for i in range(len(self.days))]

    @property
    def end(self) -> date:
        return self.start + timedelta(days=len(self.days) - 1)

    @classmethod
    def of(cls, start: date, week: SampleWeek) -> "DatedWeek":
        return cls(number=week.number, start=start, days=week.days)


@dataclass(frozen=True)
class League:
    """Everything `project` needs about the league, read once."""

    rosters: tuple[Roster, ...]
    standings: tuple[Standing, ...]
    schedule: tuple[Pairing, ...]
    periods: Mapping[int, tuple[int, ...]]  # matchup period -> calendar weeks
    current_matchup: int
    regular_season_matchups: int
    playoff_teams: int
    roster_slots: Mapping[str, int]         # ESPN slot name -> count, bench and IR included
    mine: Optional[int] = None
    reseed: bool = False                    # survivors re-paired by seed after each round
    # NBA team whose game today has started -> the share of it still to play (1 at the opening
    # tip, 0 once final), read with the live score the current matchup starts from; a team still
    # to tip isn't in it. None: the settled score, today whole
    today_left: Optional[Mapping[str, float]] = None


# ------------------------------- the calendar ------------------------------- #


def incomplete_weeks(weeks: Sequence[DatedWeek]) -> frozenset[int]:
    """Weeks with more days without a game than their span explains: one quiet day a
    week (Thanksgiving, Christmas Eve), and in a longer week its extra days (the
    All-Star break). The Cup's knockout window leaves three to five."""
    out = set()
    for w in weeks:
        empty = sum(1 for teams in w.days if not teams)
        if empty > 1 + max(0, len(w.days) - 7):
            out.add(w.number)
    return frozenset(out)


def matchup_weeks(periods: Mapping[int, Sequence[int]], matchup: int) -> tuple[int, ...]:
    """The calendar weeks a matchup is played over (its own number when ESPN maps none)."""
    weeks = periods.get(matchup)
    return tuple(int(w) for w in weeks) if weeks else (matchup,)


# ------------------------------- the noise ------------------------------- #


def score_sd(mean: float, typical_week: float) -> float:
    """The spread of a score still to come: `WEEK_SD` of a typical week for a typical
    week's points, growing with the square root of the points left (a score is a sum
    of many games, so its variance grows with them)."""
    if mean <= 0 or typical_week <= 0:
        return 0.0
    return WEEK_SD * math.sqrt(mean * typical_week)


def win_chance(my_base: float, my_mean: float, their_base: float, their_mean: float,
               typical_week: float) -> float:
    """The chance one side outscores the other: normal over both sides' noise and
    their season-long errors."""
    diff = (my_base + my_mean) - (their_base + their_mean)
    var = (score_sd(my_mean, typical_week) ** 2 + score_sd(their_mean, typical_week) ** 2
           + (TEAM_SD * my_mean) ** 2 + (TEAM_SD * their_mean) ** 2)
    if var <= 0:
        return 1.0 if diff > 0 else (0.0 if diff < 0 else 0.5)
    return 0.5 * (1 + math.erf(diff / math.sqrt(2 * var)))


# ------------------------------- the bracket ------------------------------- #


def playoff_rounds(playoff_teams: int) -> int:
    return math.ceil(math.log2(playoff_teams)) if playoff_teams > 1 else 0
