"""
The move ledger, as the backend reads it (the Dime autopilot plan, step 1): every add
and drop each team in a league made, and what it earned afterwards.

The rows (usr.move_outcomes) are written by the data platform's nightly `move_ledger`
pipeline (its services/ledger_rebuild.py reads the moves off usr.lineup_snapshots and who
made each off Court Vision's own writes; the features service scores what each earned).
The backend's own rebuild, its fallback since step 3b of "Facts in Python, processing in
Rust", was deleted at that plan's step 7. What is left here is the reading: a team's (or
its league's) moves for the AI desk's "How moves went", Dime's `get_move_outcomes` and
its timeline, each move's windows (the day, the rest of the matchup, two weeks) as stored.
ESPN only, like the snapshots.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from typing import Any, Iterable, Optional

from cv_core.db.models.lineup_snapshots import LineupSnapshot
from cv_core.db.models.move_outcomes import MoveOutcome
from cv_core.db.models.teams import Team
from services.scoring.resolver import ResolvedScoring, resolve_scoring


@dataclass(frozen=True, order=True)
class LeagueKey:
    provider: str
    provider_league_id: str
    season: int


def _league_rows(key: LeagueKey):
    return (
        (LineupSnapshot.provider == key.provider)
        & (LineupSnapshot.provider_league_id == key.provider_league_id)
        & (LineupSnapshot.season == key.season)
    )


def league_scoring(cv_teams: dict[int, int]) -> ResolvedScoring:
    """The league's own scoring, from the first saved team linked to it. Never a team's
    `scoring_preview`: the rows are shared by every team in the league, so one user's
    display override must not decide how everyone's moves are scored."""
    for team_id in sorted(cv_teams.values()):
        team = Team.get_or_none(Team.team_id == team_id)
        if team is not None and team.league_id is not None:
            return resolve_scoring(team.league)
    return resolve_scoring(None)


SCOPES = ("team", "league")


def league_key_of(info: Any) -> LeagueKey:
    provider = info.provider.value if hasattr(info.provider, "value") else str(info.provider)
    return LeagueKey(provider=provider, provider_league_id=str(info.league_id), season=int(info.year))


def own_provider_team_id(key: LeagueKey, info: Any) -> Optional[int]:
    """The team's id inside its league: the one it learned from ESPN, else the newest stored
    day's team of the same name."""
    if getattr(info, "espn_team_id", None) is not None:
        return int(info.espn_team_id)
    row = (
        LineupSnapshot.select(LineupSnapshot.provider_team_id)
        .where(_league_rows(key) & (LineupSnapshot.team_name == (info.team_name or "").strip()))
        .order_by(LineupSnapshot.scoring_period_id.desc())
        .first()
    )
    return row.provider_team_id if row else None


@dataclass(frozen=True)
class OutcomeQuery:
    team_id: int
    key: LeagueKey
    provider_team_id: Optional[int]
    scope: str = "team"                          # team | league
    sources: tuple[str, ...] = ()
    nba_player_id: Optional[int] = None
    since: Optional[date] = None
    limit: int = 20


def select_outcomes(q: OutcomeQuery) -> list[MoveOutcome]:
    """Every ledger row the query matches, newest first."""
    where = (
        (MoveOutcome.provider == q.key.provider)
        & (MoveOutcome.provider_league_id == q.key.provider_league_id)
        & (MoveOutcome.season == q.key.season)
    )
    from peewee import fn

    mine = fn.COALESCE(MoveOutcome.team_id, 0) == q.team_id
    if q.provider_team_id is not None:
        mine = mine | (MoveOutcome.provider_team_id == q.provider_team_id)
    if q.scope == "team":
        where = where & mine
    if q.sources:
        # By the source the asking team sees (`visible_source`): a rival's move is outside
        chosen = mine & MoveOutcome.source.in_(list(q.sources))
        where = where & ((chosen | ~mine) if "outside" in q.sources else chosen)
    if q.nba_player_id is not None:
        where = where & ((MoveOutcome.add_nba_id == q.nba_player_id) | (MoveOutcome.drop_nba_id == q.nba_player_id))
    if q.since is not None:
        where = where & (MoveOutcome.nba_date >= q.since)
    return list(MoveOutcome.select().where(where).order_by(MoveOutcome.nba_date.desc(), MoveOutcome.id.desc()))


def _player(nba_id: Optional[int], name: Optional[str]) -> Optional[dict[str, Any]]:
    if name is None and nba_id is None:
        return None
    return {"player_id": nba_id, "name": name}


def is_mine(row: Any, q: OutcomeQuery) -> bool:
    return row.team_id_id == q.team_id or (q.provider_team_id is not None and row.provider_team_id == q.provider_team_id)


def visible_source(row: Any, q: OutcomeQuery) -> str:
    """Who made the move, as the asking team may know it. A rival can use Court Vision too,
    and how they made a move (a lane, their own Dime, the desk) is theirs: to everyone else
    in the league it was made outside Court Vision, which is all ESPN shows them as well."""
    return row.source if is_mine(row, q) else "outside"


def outcome_view(row: Any, q: OutcomeQuery) -> dict[str, Any]:
    """One move as the agent and the desk read it. Player ids are NBA ids. A rival's move
    never carries its Court Vision source, forecast or reason (`visible_source`)."""
    mine = is_mine(row, q)
    view: dict[str, Any] = {
        "move_id": row.id,
        "date": row.nba_date.isoformat() if hasattr(row.nba_date, "isoformat") else str(row.nba_date),
        "team_name": row.team_name,
        "mine": mine,
        "source": visible_source(row, q),
        "add": _player(row.add_nba_id, row.add_name),
        "drop": _player(row.drop_nba_id, row.drop_name),
        "paired": bool(row.paired),
        "windows": row.windows,
    }
    if mine and (row.forecast is not None or row.reason):
        view["forecast"] = row.forecast
        view["reason"] = row.reason
    return view


def summarize(rows: Iterable[Any], fmt: str, q: Optional[OutcomeQuery] = None) -> list[dict[str, Any]]:
    """Per source: how many moves, how many have a complete two weeks, and how those went
    (points: the summed net and how many came out ahead or behind; categories: the
    categories the adds won and lost against the drops). With `q`, rivals' moves count
    as outside (`visible_source`)."""
    groups: dict[str, list[Any]] = defaultdict(list)
    for row in rows:
        groups[visible_source(row, q) if q is not None else row.source].append(row)
    out: list[dict[str, Any]] = []
    for source in sorted(groups, key=lambda s: SOURCE_ORDER.get(s, 99)):
        items = groups[source]
        settled = [r for r in items if ((r.windows or {}).get("two_weeks") or {}).get("complete")]
        entry: dict[str, Any] = {"source": source, "moves": len(items), "settled": len(settled)}
        if fmt == "categories":
            won = lost = 0
            for r in settled:
                edge = r.windows["two_weeks"].get("edge") or {}
                won += len(edge.get("won") or [])
                lost += len(edge.get("lost") or [])
            entry.update(categories_won=won, categories_lost=lost)
        else:
            nets = [float(r.windows["two_weeks"].get("net") or 0) for r in settled]
            entry.update(
                net_points=round(sum(nets), 1),
                ahead=sum(1 for n in nets if n > 0),
                behind=sum(1 for n in nets if n < 0),
            )
        out.append(entry)
    return out


SOURCE_ORDER = {"dime": 0, "lane": 1, "scheduled": 2, "you": 3, "outside": 4}


def read_outcomes(q: OutcomeQuery) -> dict[str, Any]:
    """The query's moves (up to its limit) and the per-source summary over all it matched."""
    rows = select_outcomes(q)
    fmt = rows[0].format if rows else league_scoring({0: q.team_id}).format
    return {
        "format": fmt,
        "moves": [outcome_view(r, q) for r in rows[: q.limit]],
        "total": len(rows),
        "summary": summarize(rows, fmt, q),
    }
