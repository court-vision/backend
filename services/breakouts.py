"""
Who gains minutes while a regular is out, read off the live projection.

The live projection already prices this: the minutes it gives a player in his
next game move with the regulars missing around him (its role part). So a
breakout candidate is a player it expects to play, on a team with a prominent
regular out, whose minutes in his next game are above his season's. The list
is those players, most minutes gained first.

It replaces the breakout detection's own formula (nba.breakout_candidates),
which a test of its 70 stored days found no better than a teammate picked at
random; ranked this way on the projection's stored mornings, the top ten
gained 3 fantasy points a game over their next three and the minutes shown
matched the minutes played (the "Breakout picks" doc).

Each candidate is listed beside one absent teammate. Where the pricing engine
says how many of his minutes are owed to each absence (`Next.owed`, its plan's
step 4a), it is the absent teammate owed the most. Until then it is the
team's absent regular who has supplied the most minutes a team game this
season, since teammates' season averages already hold the games a long
absence has cost.

Pure: the snapshot and each player's next game are handed in
(`services.breakout_service`, which reads the next game from the pricing
engine when it answers and from the stored snapshot when it does not).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Mapping, Optional, Sequence

from services.live_projection import LivePlayer, LiveSnapshot, run_on

# The chance he plays his next game, at or under which he is out of it. The
# projection's absences sit between 0 and 0.10 and an OUT or DOUBTFUL verdict
# caps at 0 and 0.05 (cv_core.availability); a questionable player is above it.
OUT_CHANCE = 0.10
# At or over which he is expected to play it. Day-to-day (0.5) and questionable
# players fall between the two: not counted on, and not counted out.
PLAY_CHANCE = 0.60
# The season minutes of an absent player prominent enough to open a list for his team
REGULAR_MINUTES = 28.0
# A candidate has played this much: fewer games and his season's minutes say little,
# fewer minutes and a few more do not make him worth a pickup
MIN_GAMES = 5
MIN_MINUTES = 10.0
# Minutes above his season's that make him a candidate (under it is the projection's noise)
MIN_GAIN = 1.5


@dataclass(frozen=True)
class Next:
    """A player's next game as the projection sees it."""

    day: Optional[date]                 # None: his team has no game ahead on the schedule read
    chance: float                       # that he plays it, under any verdict that limits it
    minutes: Optional[float]            # his minutes in it if he plays
    # (teammate, minutes): how many of those minutes are owed to each teammate's absence, as
    # the pricing engine splits them. Empty where it has not said.
    owed: tuple[tuple[int, float], ...] = ()


@dataclass(frozen=True)
class Absent:
    """The absent regular a team's candidates are listed beside."""

    player: LivePlayer
    season_minutes: float
    return_date: Optional[date]         # when the projection knows one, and it is still ahead


@dataclass(frozen=True)
class Candidate:
    player: LivePlayer
    team: str
    season_minutes: float
    minutes: float                      # projected in his next game
    gain: float                         # `minutes` above his season's
    rank: int                           # among his team's players expected to play, by season minutes
    absent: Absent


@dataclass(frozen=True)
class _Member:
    player: LivePlayer
    next: Next
    season: float
    games: int


def next_game(
    player: LivePlayer,
    game_days: Sequence[date],
    today: date,
    caps: Optional[Mapping[date, float]] = None,
) -> Next:
    """His next game: the first of `game_days` (his team's, from `today` on), the chance and
    minutes of the timeline's run it falls in, and the chance under `caps` (a verdict's limit
    on that game, `cv_core.availability.game_caps`)."""
    day = game_days[0] if game_days else None
    run = run_on(player.timeline, day or today)
    if run is None:
        return Next(day=day, chance=0.0, minutes=None)
    chance = run.chance
    if day is not None and caps and day in caps:
        chance = min(chance, caps[day])
    return Next(day=day, chance=chance, minutes=run.minutes)


def _number(value: object) -> Optional[float]:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _return_date(player: LivePlayer, today: date) -> Optional[date]:
    known = player.parts.get("known") if isinstance(player.parts, Mapping) else None
    raw = known.get("return_date") if isinstance(known, Mapping) else None
    try:
        back = date.fromisoformat(str(raw)) if raw else None
    except ValueError:
        return None
    return back if back is not None and back > today else None


def pick(
    snapshot: LiveSnapshot,
    nexts: Mapping[int, Next],
    today: date,
    limit: int,
    team: Optional[str] = None,
) -> list[Candidate]:
    """The candidates of `snapshot`, most minutes gained first, at most `limit` of them.
    `nexts` is each player's next game (`next_game`), `team` one team's abbreviation as the
    snapshot spells it. A player without a next game or a season's minutes is not read."""
    by_team: dict[str, list[_Member]] = {}
    for player in snapshot.players.values():
        if not player.team or (team is not None and player.team != team):
            continue
        parts = player.parts if isinstance(player.parts, Mapping) else {}
        season, games = _number(parts.get("season_minutes")), _number(parts.get("games_played"))
        nxt = nexts.get(player.player_id)
        # no game ahead (a finished schedule): there is no night to gain minutes on or to miss
        if season is None or nxt is None or nxt.day is None:
            continue
        by_team.setdefault(player.team, []).append(_Member(player, nxt, season, int(games or 0)))

    out: list[Candidate] = []
    for name, members in by_team.items():
        out_now = [m for m in members
                   if m.next.chance <= OUT_CHANCE and m.season >= REGULAR_MINUTES and m.games >= MIN_GAMES]
        if not out_now:
            continue
        # The team's games so far, by its most-used player: an absent regular's minutes a
        # team game are what his absence takes away that the season averages do not hold yet
        played = max(m.games for m in members) or 1
        main = max(out_now, key=lambda m: (m.season * m.games / played, m.season, -m.player.player_id))
        missing = {m.player.player_id: m for m in members if m.next.chance <= OUT_CHANCE}
        expected = sorted((m for m in members if m.next.chance >= PLAY_CHANCE),
                          key=lambda m: (-m.season, m.player.player_id))
        for rank, m in enumerate(expected, start=1):
            if m.games < MIN_GAMES or m.season < MIN_MINUTES or m.next.minutes is None:
                continue
            gain = m.next.minutes - m.season
            if gain < MIN_GAIN:
                continue
            # the absent teammate most of his minutes are owed to, where the engine has split them
            owed = max((o for o in m.next.owed if o[0] in missing and o[1] > 0),
                       key=lambda o: (o[1], -o[0]), default=None)
            beside = missing[owed[0]] if owed is not None else main
            absent = Absent(player=beside.player, season_minutes=beside.season,
                            return_date=_return_date(beside.player, today))
            out.append(Candidate(player=m.player, team=name, season_minutes=m.season, minutes=m.next.minutes,
                                 gain=gain, rank=rank, absent=absent))
    out.sort(key=lambda c: (-c.gain, c.player.player_id))
    return out[:max(limit, 0)]
