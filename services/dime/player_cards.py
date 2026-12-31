"""
`get_players`: everything a call on a player turns on, for several players in one read.

Dime's playbook asks the same things of every player before a move: is he healthy, what
does the news say, how has he played lately and over the season, how does that compare
with his projection, his last season and where he was drafted. Each was its own tool, one
player at a time, so a check-in that weighed seven players made twenty or thirty lookups
(Dec 22 and 23, 2026: 271 tool calls behind 16 decisions). This read answers all of it
for up to `MAX_PLAYERS` players at once.

It is written to be small, because what a turn reads is most of what it costs: each stat
line and each game is a row of values under one list of column names, a line that would
repeat another is left out (no last ten games for a player with eight), and a field with
nothing to say is absent.

The stats are the read itself: when they fail, the tool fails. Everything beside them
(status, news, the market, prices) is soft: a part that can't be read is left out and
named in `notes`, so a missing status is never mistaken for a healthy player.
"""

from __future__ import annotations

import asyncio
import inspect
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Iterable, Mapping, Optional, Sequence

from peewee import Case, fn
from pydantic import BaseModel, ConfigDict, Field, field_validator

from cv_core.errors import AppError
from cv_core.logging import get_logger
from cv_core.nba_calendar import nba_date_et
from core.settings import settings
from cv_core.season import previous_season, start_year
from db.base import db_operation
from cv_core.db.models.nba.draft_market import DraftMarket
from cv_core.db.models.nba.player_game_stats import PlayerGameStats
from cv_core.db.models.nba.player_projections import PlayerProjection
from cv_core.db.models.nba.player_season_stats import PlayerSeasonStats
from cv_core.db.models.nba.players import Player
from services.nba import news_service
from services.dime import prices as ai_prices, signals
from services.nba.game_context import GameContext
from services.nba.public_market_service import _snapshot_date
from services.scoring import DEFAULT_POINTS
from services.scoring.models import StatLine

log = get_logger("ai.player_cards")

GET_PLAYERS_NAME = "get_players"
MAX_PLAYERS = 12
MAX_GAMES = 10
DEFAULT_GAMES = 5
NEWS_DAYS = 7
NEWS_CHARS = 280

_TOTALS = ("min", "fpts", "pts", "reb", "ast", "stl", "blk", "tov", "fg3m")
_SHOTS = ("fgm", "fga", "ftm", "fta")
LINE_COLUMNS = ("line", "games", *_TOTALS, "fg_pct", "ft_pct")
GAME_COLUMNS = ("date", "opponent", *_TOTALS, "fg", "ft")


class GetPlayersInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    player_ids: list[int] = Field(..., min_length=1, max_length=MAX_PLAYERS)
    games: int = Field(DEFAULT_GAMES, ge=0, le=MAX_GAMES)
    team_id: Optional[int] = Field(None, gt=0, lt=2**31)

    @field_validator("player_ids")
    @classmethod
    def _each_once(cls, value: list[int]) -> list[int]:
        if any(not 0 < pid < 2**31 for pid in value):
            raise ValueError("NBA player_ids are positive")
        return list(dict.fromkeys(value))


GET_PLAYERS: dict[str, Any] = {
    "name": GET_PLAYERS_NAME,
    "description": (
        "Everything a call on a player turns on, for several players in one read. Use it to weigh players: "
        "name everyone in question in one call instead of looking each up. For each: status (the verdict for "
        "his next game with its reason, and any current injury report; null means nothing is reported, not "
        "that he is healthy), news (his newest item of the past week), projection_note (what Court Vision's "
        "projection read about him this morning), roster_pct with its change over the past week, adp (where "
        "he went in drafts), and lines: per-game averages as rows under line_columns, for this season, his "
        "last ten and last five games, last season, and ESPN's projection for this one, each with the games "
        "it rests on. A line that would repeat another is left out. games are his latest box scores, newest "
        "first, under game_columns. With team_id, ros_per_game is his rest-of-season price in that team's "
        "points league, the measure a drop is weighed at. Shooting percentages are makes over attempts. "
        "get_player_stats, get_game_log, get_player_news and query_stats are for what this leaves out: "
        "another season, more games, a split, older news."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "player_ids": {"type": "array", "items": {"type": "integer"}, "minItems": 1, "maxItems": MAX_PLAYERS,
                           "description": "NBA player_ids, everyone in question at once"},
            "games": {"type": "integer", "minimum": 0, "maximum": MAX_GAMES,
                      "description": "Box scores per player (default 5; 0 for none)"},
            "team_id": {"type": "integer", "description": "One of the user's team_ids, to price them in its league"},
        },
        "required": ["player_ids"],
        "additionalProperties": False,
    },
}

PLAYER_CARD_TOOLS: list[dict[str, Any]] = [GET_PLAYERS]
PLAYER_CARD_TOOL_NAMES = frozenset(t["name"] for t in PLAYER_CARD_TOOLS)


# ------------------------------- the lines ------------------------------- #


def _rate(made: Optional[float], attempted: Optional[float]) -> Optional[float]:
    return round(float(made) / float(attempted), 3) if made is not None and attempted else None


def line_of(label: str, games: int, totals: Mapping[str, Any]) -> list[Any]:
    """One row under LINE_COLUMNS, from a stretch's totals."""
    return [label, games, *(round(float(totals[k] or 0) / games, 1) for k in _TOTALS),
            _rate(totals["fgm"], totals["fga"]), _rate(totals["ftm"], totals["fta"])]


def _projected_line(row: Any) -> list[Any]:
    """ESPN's season projection as a line: already per game, its fantasy points worked out on the
    formula every stored fpts uses. A stat ESPN left out is null, and so is anything worked out from it."""
    value = {k: getattr(row, k, None) for k in (*_TOTALS, *_SHOTS)}
    if all(getattr(row, k, None) is not None for k in DEFAULT_POINTS.weights):
        value["fpts"] = DEFAULT_POINTS.score(StatLine.from_row(row))
    return ["projected", row.projected_gp,
            *(round(float(value[k]), 1) if value[k] is not None else None for k in _TOTALS),
            _rate(value["fgm"], value["fga"]), _rate(value["ftm"], value["fta"])]


def recent_lines(rows: Sequence[Any], season_games: int) -> list[list[Any]]:
    """The last ten and the last five games as lines, each only when he has played more than that."""
    out = []
    for n in (10, 5):
        if season_games > n and len(rows) >= n:
            part = rows[:n]
            out.append(line_of(f"last_{n}", n, {k: sum(getattr(r, k) for r in part) for k in (*_TOTALS, *_SHOTS)}))
    return out


def _game_row(row: Any, fixture: Mapping[str, Any]) -> list[Any]:
    opponent = fixture.get("opponent")
    where = None if opponent is None else (opponent if fixture.get("home") else f"@{opponent}")
    return [row.game_date.isoformat(), where, *(getattr(row, k) for k in _TOTALS),
            f"{row.fgm}/{row.fga}", f"{row.ftm}/{row.fta}"]


@db_operation("ai.player_cards_stats")
def _stats(ids: list[int], games: int, season: str) -> dict[int, dict[str, Any]]:
    """Name, team, this season's and last season's lines, the recent ones, and the latest box scores."""
    last = previous_season(season)
    out: dict[int, dict[str, Any]] = {
        p.id: {"name": p.name, "team": None, "position": p.position, "lines": [], "games": []}
        for p in Player.select(Player.id, Player.name, Player.position).where(Player.id.in_(ids))}
    if not out:
        return out
    # Sub-minute appearances are left out, as get_game_log leaves them
    played = (PlayerGameStats.player.in_(list(out)) & (PlayerGameStats.min > 0) & PlayerGameStats.for_fantasy())
    # A box score stored before its game was on our schedule has no season yet, so its date says which
    # (August 1 on, `season_for_date`'s rule)
    unplaced = PlayerGameStats.season.is_null()
    turn, before_that = date(start_year(season), 8, 1), date(start_year(last), 8, 1)
    this_season = (PlayerGameStats.season == season) | (unplaced & (PlayerGameStats.game_date >= turn))
    last_season = (PlayerGameStats.season == last) | (unplaced & PlayerGameStats.game_date.between(
        before_that, turn - timedelta(days=1)))
    in_season = Case(None, [(this_season, season)], last)
    columns = [fn.SUM(getattr(PlayerGameStats, k)).alias(k) for k in (*_TOTALS, *_SHOTS)]
    totals = {(r["player"], r["in_season"]): r for r in
              PlayerGameStats.select(PlayerGameStats.player, in_season.alias("in_season"),
                                     fn.COUNT(PlayerGameStats.id).alias("gp"), *columns)
              .where(played & (this_season | last_season))
              .group_by(PlayerGameStats.player, in_season).dicts()}
    ranked = (PlayerGameStats
              .select(PlayerGameStats.id, fn.ROW_NUMBER().over(
                  partition_by=[PlayerGameStats.player], order_by=[PlayerGameStats.game_date.desc()]).alias("n"))
              .where(played & this_season)).alias("ranked")
    rows = list(PlayerGameStats.select().join(ranked, on=(PlayerGameStats.id == ranked.c.id))
                .where(ranked.c.n <= max(games, 10))
                .order_by(PlayerGameStats.game_date.desc()))
    recent: dict[int, list[Any]] = {}
    for r in rows:
        recent.setdefault(r.player_id, []).append(r)
    fixtures = GameContext.for_rows([r for mine in recent.values() for r in mine[:games]])
    for pid, card in out.items():
        mine = recent.get(pid, [])
        now, before = totals.get((pid, season)), totals.get((pid, last))
        if now:
            card["lines"].append(line_of("season", now["gp"], now))
            card["lines"] += recent_lines(mine, now["gp"])
        if before:
            card["lines"].append(line_of("last_season", before["gp"], before))
        card["games"] = [_game_row(r, fixtures.of(r)) for r in mine[:games]]
        card["team"] = mine[0].team_id if mine else None
    teamless = [pid for pid, card in out.items() if card["team"] is None]
    if teamless:
        # No game this season: his team off the season totals, which follow a trade
        latest = PlayerSeasonStats.latest_per_player(PlayerSeasonStats.available_season())
        for row in latest.where(PlayerSeasonStats.player.in_(teamless)):
            out[row.player_id]["team"] = row.team_id
    return out


# ------------------------------- what stands beside them ------------------------------- #


def status_view(verdict: Optional[Mapping[str, Any]], injury: Any) -> Optional[dict[str, Any]]:
    """The verdict and the injury report as one short object; None when neither says anything."""
    out: dict[str, Any] = {}
    if verdict:
        out = {k: verdict[k] for k in ("verdict", "game_date", "reason", "detail", "expected_return")
               if verdict.get(k) is not None}
        if verdict.get("final"):
            out["final"] = True
    if injury is not None:
        words = " ".join(str(w) for w in (injury.injury_type, injury.injury_detail) if w)
        out["injury"] = f"{injury.status}: {words}" if words else str(injury.status)
        out["reported"] = injury.report_date.isoformat()
        if injury.expected_return and "expected_return" not in out:
            out["expected_return"] = injury.expected_return.isoformat()
    return out or None


def news_view(item: Any) -> Optional[dict[str, Any]]:
    if item is None:
        return None
    full = item.view(body_chars=NEWS_CHARS)
    return {k: full[k] for k in ("published_at", "source", "headline", "body") if full.get(k)}


@db_operation("ai.player_cards_status")
def _statuses(ids: list[int], today: date) -> dict[int, Optional[dict[str, Any]]]:
    from cv_core.db.models.nba.player_injuries import PlayerInjury

    out: dict[int, Optional[dict[str, Any]]] = {}
    for pid in ids:
        row = news_service._verdict(pid, today)
        verdict = news_service.verdict_view(row) if row is not None else None
        out[pid] = status_view(verdict, PlayerInjury.get_current_status(pid, as_of=today))
    return out


@db_operation("ai.player_cards_news")
def _news(ids: list[int], today: date, since: datetime) -> dict[int, dict[str, Any]]:
    """His newest item, and what the projection read about him: apart from the statuses, so a failure
    here never takes away who is out."""
    out: dict[int, dict[str, Any]] = {pid: {} for pid in ids}
    for pid in ids:
        news = news_view(news_service._latest(pid, since))
        if news is not None:
            out[pid]["news"] = news
        note = ai_prices._note(pid, today)
        if note is not None:
            out[pid]["projection_note"] = note["reason"]
    return out


@db_operation("ai.player_cards_market")
def _market(ids: list[int], season: str) -> dict[int, dict[str, Any]]:
    """Where he was drafted and ESPN's projection for the season, off their latest snapshots."""
    out: dict[int, dict[str, Any]] = {pid: {} for pid in ids}
    for model, key in ((DraftMarket, "adp"), (PlayerProjection, "projected")):
        snapshot = _snapshot_date(model, season)
        if snapshot is None:
            continue
        for row in model.select().where((model.season == season) & (model.source == "espn")
                                        & (model.as_of_date == snapshot) & model.player.in_(ids)):
            if key == "projected":
                out[row.player_id][key] = _projected_line(row)
            elif row.adp is not None:
                out[row.player_id][key] = float(row.adp)
    return out


async def _soft(part: str, read: Awaitable[Any], notes: list[str], words: str) -> Any:
    """A part beside the stats: {} when it can't be read, said in `notes`."""
    try:
        return await read
    except Exception as exc:
        log.warning("ai_player_cards_part_failed", part=part, error=type(exc).__name__)
        notes.append(words)
        return {}


async def _nothing() -> None:
    return None


async def _prices(league_info: Any, team_id: int, ids: list[int]) -> Optional[ai_prices.RosterPrices]:
    league = await league_info if inspect.isawaitable(league_info) else league_info
    return await ai_prices.read_roster_prices(league, team_id, ids)


async def cards(ids: Iterable[int], *, games: int = DEFAULT_GAMES, league_info: Any = None,
                team_id: Optional[int] = None, now: Optional[datetime] = None) -> dict[str, Any]:
    """The players' cards, in the order asked for, priced in `team_id`'s league. `league_info` is that
    league's, or a read of it still to be awaited: only the prices need it, so it fails with them alone."""
    wanted = list(dict.fromkeys(ids))
    now = now or datetime.now(timezone.utc)
    season = settings.nba_season
    notes: list[str] = []
    today = nba_date_et()
    stats, statuses, news, market, pcts, prices = await asyncio.gather(
        _stats(wanted, games, season),
        _soft("status", _statuses(wanted, today), notes,
              "Status couldn't be read just now: that says nothing about anyone's health."),
        _soft("news", _news(wanted, today, now - timedelta(days=NEWS_DAYS)), notes,
              "News and projection notes couldn't be read just now."),
        _soft("market", _market(wanted, season), notes, "ADP and projections couldn't be read just now."),
        _soft("roster_pct", signals.read_roster_pcts(list(wanted)), notes, "Roster % couldn't be read just now."),
        _soft("prices", _prices(league_info, team_id, wanted), notes,
              "Rest-of-season prices couldn't be read just now.")
        if league_info is not None and team_id is not None else _nothing(),
    )
    if not stats:
        raise AppError("PLAYER_NOT_FOUND", f"No NBA players with ids {', '.join(map(str, wanted))}")
    players = []
    for pid in wanted:
        card = stats.get(pid)
        if card is None:
            continue
        beside = news.get(pid, {})
        extra = market.get(pid, {})
        lines = [*card["lines"], *([extra["projected"]] if "projected" in extra else [])]
        players.append(ai_prices.priced({
            "player_id": pid, "name": card["name"], "team": card["team"], "position": card["position"],
            **({"status": statuses[pid]} if pid in statuses else {}),
            **{k: beside[k] for k in ("news", "projection_note") if k in beside},
            **signals.roster_fields(pcts, pid),
            **({"adp": extra["adp"]} if "adp" in extra else {}),
            "lines": lines,
            **({"games": card["games"]} if card["games"] else {}),
        }, ros_per_game=ai_prices.ros_per_game(prices or None, pid)))
    missing = [pid for pid in wanted if pid not in stats]
    if missing:
        notes.append(f"No NBA player with id {', '.join(map(str, missing))}.")
    return {
        "season": season,
        "line_columns": list(LINE_COLUMNS),
        **({"game_columns": list(GAME_COLUMNS)} if any("games" in p for p in players) else {}),
        "players": players,
        **({"notes": notes} if notes else {}),
    }
