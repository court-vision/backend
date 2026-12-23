"""
The live projection, as the boards read it.

Every morning of the season the data platform reprices every player (its
`live_projection` pipeline: skill per minute, role by who is out, a chance for
every game left) and stores the answer in nba.player_projections under the
source `cv_live`: his line in a game he plays from here on, and in `raw` a
timeline of his team's remaining games, one run of alike games per entry:

    [first day, last day, games, chance he plays, minutes, share of the offense]

The timeline is dated, so a snapshot answers for any window that starts on or
after its morning: the games from today on, this week, the fantasy playoffs.

A reader takes the newest snapshot no older than `FRESH_DAYS` before its own
first day. The Draft lab's board no longer reads the lines here: the features
service prices an in-season board from the pricing engine's own state ("Facts
in Python, processing in Rust", steps 5a and 5d), and the backend only asks who
the snapshot carries (`carried`), to read their names.

`load` is the one read (`kept`: the same, kept a few minutes per process); everything else is
pure.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, fields
from datetime import date, timedelta
from typing import Mapping, Optional, Sequence

from core.sync_cache import SyncTTLCache
from services.scoring.models import StatLine

SOURCE = "cv_live"

# The stats the role part moves with his share of the offense (the data platform's
# `live_projection_model.USAGE_LINE_KEYS`); the rest move with his minutes alone
USAGE_KEYS = frozenset(("pts", "fgm", "fga", "fg3m", "fg3a", "ftm", "fta", "ast", "tov"))
_LINE_FIELDS = frozenset(f.name for f in fields(StatLine))

# How old a snapshot may be and still price a board. Yesterday's is what a
# board opened before this morning's run reads; past two days the job has been
# failing and the blend, which reads this season's games directly, is nearer.
FRESH_DAYS = 2


@dataclass(frozen=True)
class Run:
    """A stretch of his team's games he is expected to play alike."""

    first: date
    last: date
    games: int                              # his team's games in the run
    chance: float                           # that he plays each of them
    # His minutes in a game of the run and his share of the offense against his
    # usual one (1.0: as usual). None on a timeline stored without them.
    minutes: Optional[float] = None
    usage: float = 1.0


@dataclass(frozen=True)
class LivePlayer:
    """One player's row of a live snapshot."""

    player_id: int
    name: str
    espn_id: Optional[int]
    name_normalized: Optional[str]
    team: Optional[str]                     # the team the projection placed him on
    line: StatLine                          # per game, in a game he plays
    games: float                            # games expected from the snapshot's own morning
    timeline: tuple[Run, ...]
    # What each part of the projection read about him (`raw.parts`): an absence
    # and its return date, a note in force, his minutes lately. The reason a
    # board shows beside his rank is read from it (`services.draft_live`).
    parts: Mapping = field(default_factory=dict)
    # Per minute, at his usual share of the offense (`raw.rates`): with a run's
    # minutes and usage, his line in a game of that run (`line_on`)
    rates: Mapping[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class LiveSnapshot:
    """One morning's live projection."""

    as_of: date
    version: Optional[str]                  # the coefficients that built it
    players: dict[int, LivePlayer]
    # The data platform's run that stored it (`pipeline_run_id`): a rebuild the same morning
    # is another run.
    run_id: Optional[str] = None


def parse_timeline(raw: object) -> tuple[Run, ...]:
    """A stored timeline as runs, oldest first. An entry that cannot be read is
    left out: a board prices what it can rather than failing on one row."""
    runs: list[Run] = []
    for entry in raw if isinstance(raw, (list, tuple)) else ():
        try:
            first, last = date.fromisoformat(str(entry[0])), date.fromisoformat(str(entry[1]))
            games, chance = int(entry[2]), float(entry[3])
        except (IndexError, KeyError, TypeError, ValueError):
            continue
        if last < first or games <= 0:
            continue
        runs.append(Run(first=first, last=last, games=games, chance=min(max(chance, 0.0), 1.0),
                        minutes=_minutes(entry), usage=_usage(entry)))
    runs.sort(key=lambda r: r.first)
    return tuple(runs)


def _minutes(entry: Sequence) -> Optional[float]:
    try:
        minutes = float(entry[4])
    except (IndexError, KeyError, TypeError, ValueError):
        return None
    return minutes if minutes >= 0 else None


def _usage(entry: Sequence) -> float:
    try:
        usage = float(entry[5])
    except (IndexError, KeyError, TypeError, ValueError):
        return 1.0
    return usage if usage > 0 else 1.0


def run_on(timeline: Sequence[Run], day: date) -> Optional[Run]:
    """The run a game on `day` falls in.

    A game on a day no run covers (the schedule moved since the snapshot) takes
    the nearest earlier run, and the first run for a day before any of them:
    the data platform's own rule (`live_projection_model.expand`).
    """
    chosen: Optional[Run] = None
    for run in timeline:
        if run.first > day:
            break
        chosen = run
    if chosen is None:
        chosen = timeline[0] if timeline else None
    return chosen


def run_line(player: LivePlayer, run: Optional[Run]) -> StatLine:
    """His line in a game of `run`, if he plays it: his per-minute rates over the
    run's minutes, the stats that follow the ball scaled by its share of the
    offense (the data platform's `LiveProjection.game_line`). His line over the
    rest of the season stands in where the snapshot carries no rates or the run
    no minutes: one stored before either was read, or a player with no game left."""
    if run is None or run.minutes is None or not player.rates:
        return player.line
    out = {}
    for key, rate in player.rates.items():
        if key in _LINE_FIELDS and key != "min":
            out[key] = float(rate) * run.minutes * (run.usage if key in USAGE_KEYS else 1.0)
    return StatLine(min=run.minutes, gp=1.0, **out)


def line_on(player: LivePlayer, day: date) -> StatLine:
    """His line in a game on `day`, if he plays it (`run_line` of the day's run)."""
    return run_line(player, run_on(player.timeline, day))


def _rates(raw: object) -> dict[str, float]:
    """Stored per-minute rates, the ones that read as numbers (a finite one: "NaN" and "inf"
    read as floats and would carry through every price built on them)."""
    out: dict[str, float] = {}
    for key, value in (raw.items() if isinstance(raw, Mapping) else ()):
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number):
            out[str(key)] = number
    return out


def load(season: str, day: date, fresh_days: int = FRESH_DAYS, source: str = SOURCE) -> Optional[LiveSnapshot]:
    """The newest live snapshot a board counting from `day` may read, or None.
    `source` is whose: the live projection's unless the shadow one is asked for."""
    from cv_core.db.models.nba.player_projections import PlayerProjection
    from cv_core.db.models.nba.players import Player

    of_season = (PlayerProjection.season == season) & (PlayerProjection.source == source)
    latest = (
        PlayerProjection.select(PlayerProjection.as_of_date)
        .where(of_season
               & (PlayerProjection.as_of_date <= day)
               & (PlayerProjection.as_of_date >= day - timedelta(days=fresh_days)))
        .order_by(PlayerProjection.as_of_date.desc())
        .limit(1)
        .scalar()
    )
    if latest is None:
        return None
    players: dict[int, LivePlayer] = {}
    version: Optional[str] = None
    run_id: Optional[str] = None
    records = (
        PlayerProjection.select(PlayerProjection, Player)
        .join(Player)
        .where(of_season & (PlayerProjection.as_of_date == latest))
    )
    for rec in records:
        raw: Mapping = rec.raw if isinstance(rec.raw, Mapping) else {}
        version = version or (str(raw["version"]) if raw.get("version") else None)
        run_id = run_id or (str(rec.pipeline_run_id) if rec.pipeline_run_id else None)
        try:
            games = float(raw.get("games"))
        except (TypeError, ValueError):
            games = float(rec.projected_gp or 0)
        players[rec.player_id] = LivePlayer(
            player_id=rec.player_id, name=rec.player.name, espn_id=rec.player.espn_id,
            name_normalized=rec.player.name_normalized,
            team=str(raw["team"]) if raw.get("team") else None,
            line=StatLine.from_row(rec), games=games, timeline=parse_timeline(raw.get("timeline")),
            parts=raw["parts"] if isinstance(raw.get("parts"), Mapping) else {},
            rates=_rates(raw.get("rates")),
        )
    if not players:
        return None
    return LiveSnapshot(as_of=latest, version=version, players=players, run_id=run_id)


def carried(season: str, day: date, fresh_days: int = FRESH_DAYS, source: str = SOURCE) -> frozenset[int]:
    """The players the newest live snapshot a board counting from `day` may read carries: their
    ids alone. The Draft lab reads it to know who the pricing engine values before it asks the
    features service for a board (`services.draft_board_engine`): the engine's own state prices
    them there, so only their names and teams are wanted here."""
    from cv_core.db.models.nba.player_projections import PlayerProjection

    of_season = (PlayerProjection.season == season) & (PlayerProjection.source == source)
    latest = (
        PlayerProjection.select(PlayerProjection.as_of_date)
        .where(of_season
               & (PlayerProjection.as_of_date <= day)
               & (PlayerProjection.as_of_date >= day - timedelta(days=fresh_days)))
        .order_by(PlayerProjection.as_of_date.desc())
        .limit(1)
        .scalar()
    )
    if latest is None:
        return frozenset()
    rows = (PlayerProjection.select(PlayerProjection.player)
            .where(of_season & (PlayerProjection.as_of_date == latest)).tuples())
    return frozenset(int(pid) for (pid,) in rows)


# The snapshot is written once a morning (and once more when the analyst's notes land), so a few
# minutes is as stale as a reader may hold it
KEPT_SECONDS = 300.0
_KEPT = SyncTTLCache("live_projection", ttl_seconds=KEPT_SECONDS, max_entries=4)


def kept(season: str, day: date) -> Optional[LiveSnapshot]:
    """`load`, kept `KEPT_SECONDS` per process: the Breakouts list's players and Dime's projection
    notes. Sync: call through `run_db`."""
    return _KEPT.get_or_build((season, day), lambda: load(season, day))


def forget() -> None:
    """Drop the snapshots kept (tests)."""
    _KEPT.clear()
