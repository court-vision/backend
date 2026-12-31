"""
The live projection, as the boards read it.

Every morning of the season the data platform reprices every player (its
`live_projection` pipeline: skill per minute, role by who is out, a chance for
every game left) and stores the answer in nba.player_projections under the
source `cv_live`: his line in a game he plays from here on, and in `raw` a
timeline of his team's remaining games, one run of alike games per entry:

    [first day, last day, games, chance he plays, minutes, share of the offense]

A reader takes the newest snapshot no older than `FRESH_DAYS` before its own
first day. The Draft lab's board no longer reads the lines here: the features
service prices an in-season board from the pricing engine's own state ("Facts
in Python, processing in Rust", steps 5a and 5d), and the backend only asks who
the snapshot carries (`carried`), to read their names.

`load` is the one read (`kept`: the same, kept a few minutes per process); everything else is
pure.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Mapping, Optional

from core.sync_cache import SyncTTLCache

SOURCE = "cv_live"

# How old a snapshot may be and still price a board. Yesterday's is what a
# board opened before this morning's run reads; past two days the job has been
# failing and the blend, which reads this season's games directly, is nearer.
FRESH_DAYS = 2


@dataclass(frozen=True)
class LivePlayer:
    """One player's row of a live snapshot."""

    player_id: int
    name: str
    espn_id: Optional[int]
    name_normalized: Optional[str]
    team: Optional[str]                     # the team the projection placed him on
    # What each part of the projection read about him (`raw.parts`): an absence
    # and its return date, a note in force, his minutes lately. The reason a
    # board shows beside his rank is read from it (`services.drafts.draft_live`).
    parts: Mapping = field(default_factory=dict)


@dataclass(frozen=True)
class LiveSnapshot:
    """One morning's live projection."""

    as_of: date
    players: dict[int, LivePlayer]
    # The data platform's run that stored it (`pipeline_run_id`): a rebuild the same morning
    # is another run.
    run_id: Optional[str] = None


def _newest(season: str, day: date):
    """The filter for the season's rows, and its newest day a board counting from `day` may read."""
    from cv_core.db.models.nba.player_projections import PlayerProjection

    of_season = (PlayerProjection.season == season) & (PlayerProjection.source == SOURCE)
    latest = (
        PlayerProjection.select(PlayerProjection.as_of_date)
        .where(of_season
               & (PlayerProjection.as_of_date <= day)
               & (PlayerProjection.as_of_date >= day - timedelta(days=FRESH_DAYS)))
        .order_by(PlayerProjection.as_of_date.desc())
        .limit(1)
        .scalar()
    )
    return of_season, latest


def load(season: str, day: date) -> Optional[LiveSnapshot]:
    """The newest live snapshot a board counting from `day` may read, or None."""
    from cv_core.db.models.nba.player_projections import PlayerProjection
    from cv_core.db.models.nba.players import Player

    of_season, latest = _newest(season, day)
    if latest is None:
        return None
    players: dict[int, LivePlayer] = {}
    run_id: Optional[str] = None
    records = (
        PlayerProjection.select(PlayerProjection, Player)
        .join(Player)
        .where(of_season & (PlayerProjection.as_of_date == latest))
    )
    for rec in records:
        raw: Mapping = rec.raw if isinstance(rec.raw, Mapping) else {}
        run_id = run_id or (str(rec.pipeline_run_id) if rec.pipeline_run_id else None)
        players[rec.player_id] = LivePlayer(
            player_id=rec.player_id, name=rec.player.name, espn_id=rec.player.espn_id,
            name_normalized=rec.player.name_normalized,
            team=str(raw["team"]) if raw.get("team") else None,
            parts=raw["parts"] if isinstance(raw.get("parts"), Mapping) else {},
        )
    if not players:
        return None
    return LiveSnapshot(as_of=latest, players=players, run_id=run_id)


def carried(season: str, day: date) -> frozenset[int]:
    """The players the newest live snapshot a board counting from `day` may read carries: their
    ids alone. The Draft lab reads it to know who the pricing engine values before it asks the
    features service for a board (`services.drafts.draft_board_engine`): the engine's own state prices
    them there, so only their names and teams are wanted here."""
    from cv_core.db.models.nba.player_projections import PlayerProjection

    of_season, latest = _newest(season, day)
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
