"""
The matchup's what-if and win chance from the features service ("Facts in Python, processing in
Rust", step 4c): Dime's `project_matchup` (and the move proposals that quote it), Dime's
`get_matchup` win chance and the Home desk's guess at one where the league projection has none,
priced by the pricing engine (`POST /v1/matchup/whatif`, the features repo's
`fantasy/src/matchup.rs`).

A points matchup is the score so far plus each counting player's games left. Python counts each
game at the player's stored average (`services.matchup_projection.points_projection`, the matchup
read's own projection); the service counts each at the engine's expected points that night, his
line under the league's weights times the chance he plays, the price the streamer list and the
day's lineup already use. A player it doesn't price on every game day counts his stored average
for each, as before. Both sides are priced the same way, so the margin and the win chance
(`matchup_odds.points_chance`, ported) compare like with like.

The backend keeps every rule that is a fact or a choice: the matchup read (the scores so far, both
rosters, who counts: off IR and not injured), the calendar's game days, each move's day, the drop
the rule picks, the protected players, and the words for a refused move. The moves are checked and
applied in Python first (`apply_moves`), so a move the service refuses never reaches it.

A category league (step 7b) sends its categories, each side's totals so far (the read's
`categories`: totals, and the makes and attempts behind the rates) and each player's stored line
per game. Every counting player's games add to his side's totals: the night's line times the chance
he plays it where the engine prices every game day, his stored line a game otherwise, as
`category_projection` does. The service answers each category's projected totals, the records
before and after, and the chance from the categories' races (`matchup_odds.categories_chance`,
ported). A league that scores double-doubles prices the line's chance of one.

- `what_if` answers Dime's what-if, None when the service can't (not set up, no engine state, a
  failure: logged and a `failed` row on the Latency page): the caller keeps Python's figures. Each
  answer is logged `what_if_compared` beside Python's.
- `projection` answers a matchup with no moves the same way: both finals and the win chance, for
  Dime's `get_matchup` and the Home desk. None: Python's guess at the chance from the matchup read's
  own numbers (`team_overview_service.guessed_chance`). On a live score a final game counts once
  (in the score, not again in the projection); while any game on either roster is in progress the
  service isn't asked. Logged `matchup_chance_compared`.
- A timeout pauses the asks for a minute, as `services.stream_rank` does.
- The Python twins stay as the fallback until the plan's step 7.
"""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass
from datetime import date
from typing import Any, Iterable, Mapping, Optional, Sequence

import httpx

from core.errors import BadRequestError
from core.logging import get_logger
from db.base import run_db
from schemas.common import FantasyProvider
from services import fantasy_client, optimizer_client
from services.matchup_odds import points_chance
from services.matchup_projection import Move, SidePlayer, WhatIf as PythonWhatIf
from services.scoring.models import StatLine

log = get_logger("matchup_whatif")

KIND = "matchup_whatif"


# ------------------------------- the inputs ------------------------------- #


def game_days(week: Mapping[str, Any], team: Optional[str], from_day: int) -> tuple[int, ...]:
    """The matchup days (0-based) from `from_day` on that `team` plays, off the calendar the
    projection reads."""
    from utils.espn_helpers import normalize_nba_abbrev

    if not team:
        return ()
    games = week["games"].get(team) or week["games"].get(normalize_nba_abbrev(team)) or {}
    return tuple(sorted(int(d) for d in games if int(d) >= from_day))


def counts(p: Any, provider: FantasyProvider) -> bool:
    """Whether the projection counts a roster player: off IR and not injured (the provider builds' rule)."""
    benched = ("IR", "IL", "IL+", "BE") if provider == FantasyProvider.YAHOO else ("IR", "")
    return p.lineup_slot not in benched and not p.injured


# A box score's game status: 2 in progress, 3 final (`LiveMatchupPlayer.live.game_status`)
IN_PROGRESS, FINAL = 2, 3


def _underway(roster: Iterable[Any]) -> bool:
    """A player's game is in progress: the score so far holds part of it, and what is left of it
    isn't known here."""
    return any(getattr(getattr(p, "live", None), "game_status", None) == IN_PROGRESS for p in roster)


def side_of(roster: Iterable[Any], week: Mapping[str, Any], today_index: int, provider: FantasyProvider, *,
            live: bool = False) -> list[SidePlayer]:
    """A matchup read's roster as the projection sees it. `live`: the roster carries today's box
    scores (`LiveMatchupPlayer.live`), and the score so far counts them, so a player whose game is
    final doesn't count tonight again. (A game still in progress is never sent: `projection`.)"""
    out = []
    for p in roster:
        days = game_days(week, p.team, today_index)
        overlay = getattr(p, "live", None) if live else None
        if overlay is not None and overlay.game_status >= FINAL:
            days = tuple(d for d in days if d != today_index)
        out.append(SidePlayer(p.nba_player_id, p.name, p.team, float(p.avg_points or 0.0), days, counts(p, provider),
                              getattr(p, "_avg_line", None)))
    return out


def _line(line: Optional[StatLine]) -> Optional[dict[str, float]]:
    """A stored line per game as the service takes it: every stat it carries."""
    if line is None:
        return None
    return {k: float(v) for k in StatLine.field_names() if k != "gp" and (v := getattr(line, k, 0.0))}


def _side(p: SidePlayer, categories: bool = False) -> dict[str, Any]:
    out = {"player_id": p.player_id, "name": p.name, "value": float(p.value),
           "game_days": [int(d) for d in p.game_days], "counts": bool(p.counts)}
    if categories:
        out["line"] = _line(p.line)
    return out


def base_of(md: Any) -> Optional[list[dict[str, Any]]]:
    """Each side's category totals so far, as a matchup read holds them (yours, the opponent's);
    None when the read has none for a side."""
    out = []
    for side in (md.your_team, md.opponent_team):
        cat = getattr(side, "categories", None)
        if cat is None:
            return None
        out.append({"totals": {k: float(v) for k, v in (cat.totals or {}).items() if v is not None},
                    "raw": {k: float(v) for k, v in cat.raw.items() if v is not None} if cat.raw else None})
    return out


def request(*, start: date, today: date, last_day: int, scoring: Mapping[str, Any], current: tuple[float, float],
            you: Sequence[SidePlayer], opponent: Sequence[SidePlayer], moves: Sequence[Move] = (),
            base: Optional[Sequence[Mapping[str, Any]]] = None) -> dict[str, Any]:
    """A matchup as the service takes it (`fantasy::matchup::MatchupRequest`): the moves' adds once
    each, by NBA id. `scoring` is `fantasy_client.scoring_body`'s; a category league also sends `base`,
    each side's totals so far (`base_of`), and each player's stored line."""
    adds: dict[int, SidePlayer] = {}
    for m in moves:
        if m.add is not None and m.add.player_id is not None:
            adds.setdefault(m.add.player_id, m.add)
    cats = scoring.get("categories") is not None
    body = {
        "start": start.isoformat(), "today": today.isoformat(), "last_day": int(last_day),
        "weights": dict(scoring.get("weights") or {}), "current": [float(current[0]), float(current[1])],
        "you": [_side(p, cats) for p in you], "opponent": [_side(p, cats) for p in opponent],
        "adds": [_side(p, cats) for p in adds.values()],
        "moves": [{"day": int(m.day), "add": m.add.player_id if m.add is not None else None, "drop": m.drop_id}
                  for m in moves],
    }
    if cats:
        body["categories"] = [dict(c) for c in scoring["categories"]]
        body["base"] = [dict(b) for b in base] if base is not None else None
    return body


# ------------------------------- the answer ------------------------------- #


@dataclass(frozen=True)
class Applied:
    """A move as the service applied it, with the points its games are expected to score."""

    day: int
    add: Optional[int]
    add_games: int
    add_points: float
    drop: Optional[int]
    drop_games: int
    drop_points: float


@dataclass(frozen=True)
class CategoryRow:
    """One category's projected totals: yours before and after the moves, the opponent's."""

    key: str
    you_before: float
    you_after: float
    opponent: float


@dataclass(frozen=True)
class Record:
    wins: int
    losses: int
    ties: int


@dataclass(frozen=True)
class Categories:
    """A category league's projected totals (in the league's order) and records."""

    rows: tuple[CategoryRow, ...]
    before: Record
    after: Record


@dataclass(frozen=True)
class WhatIf:
    before: float                      # your projected final as the roster stands (category value in a category league)
    after: float                       # and after the moves
    opponent: float                    # the opponent's, as its roster stands
    chance_before: Optional[float]
    chance_after: Optional[float]
    moves: tuple[Applied, ...]         # in day order, as applied
    priced: int                        # players the engine priced (both sides and the adds)
    players: int
    as_of: date                        # the engine's day
    categories: Optional[Categories] = None   # a category league's totals and records


def _number(value: Any, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise TypeError(f"{what} is not a number")
    return float(value)


def _count(value: Any, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise TypeError(f"{what} is not a count")
    return value


def _chance(value: Any, what: str) -> Optional[float]:
    if value is None:
        return None
    chance = _number(value, what)
    if not 0.0 <= chance <= 1.0:
        raise ValueError(f"{what} is not a chance")
    return chance


def read_answer(answer: Mapping[str, Any], body: Mapping[str, Any]) -> WhatIf:
    """The service's what-if in the backend's types. Raises (ValueError, KeyError, TypeError) unless
    it applied the moves sent, in day order, and every figure reads back."""
    you = answer["you"]
    chance = answer["win_chance"]
    sent = sorted(body["moves"], key=lambda m: m["day"])          # stable, as both sides apply them
    moves = answer["moves"]
    if not isinstance(moves, list) or len(moves) != len(sent):
        raise ValueError("moves that aren't the ones sent")
    applied = []
    for m, s in zip(moves, sent):
        if (m["day"], m["add"], m["drop"]) != (s["day"], s["add"], s["drop"]):
            raise ValueError("a move applied out of order or changed")
        applied.append(Applied(s["day"], s["add"], _count(m["add_games"], "an add's games"),
                               _number(m["add_points"], "an add's points"), s["drop"],
                               _count(m["drop_games"], "a drop's games"), _number(m["drop_points"], "a drop's points")))
    players = _count(answer["players"], "the players")
    priced = _count(answer["priced"], "the players priced")
    if players != len(body["you"]) + len(body["opponent"]) + len(body["adds"]) or priced > players:
        raise ValueError("a count of players that isn't the ones sent")
    engine = answer.get("engine")
    if not isinstance(engine, dict) or not isinstance(engine.get("as_of"), str):
        raise ValueError("a what-if without the engine state it was priced from")
    categories = None
    if body.get("categories") is not None:
        categories = _categories(answer["categories"], [c["key"] for c in body["categories"]])
    return WhatIf(
        before=_number(you["before"], "your projection"), after=_number(you["after"], "your projection after"),
        opponent=_number(answer["opponent"], "the opponent's projection"),
        chance_before=_chance(chance["before"], "the win chance"),
        chance_after=_chance(chance["after"], "the win chance after"),
        moves=tuple(applied), priced=priced, players=players, as_of=date.fromisoformat(engine["as_of"]),
        categories=categories,
    )


def _record(value: Any, what: str, n: int) -> Record:
    r = Record(_count(value["wins"], what), _count(value["losses"], what), _count(value["ties"], what))
    if r.wins + r.losses + r.ties != n:
        raise ValueError(f"{what} that doesn't count every category")
    return r


def _categories(value: Any, keys: Sequence[str]) -> Categories:
    """A category league's figures. Raises unless they are the categories sent, in order."""
    rows = value["rows"]
    if not isinstance(rows, list) or [r["key"] for r in rows] != list(keys):
        raise ValueError("category totals that aren't the categories sent")
    return Categories(
        rows=tuple(CategoryRow(r["key"], _number(r["you_before"], "a category total"),
                               _number(r["you_after"], "a category total"), _number(r["opponent"], "a category total"))
                   for r in rows),
        before=_record(value["before"], "a record", len(keys)), after=_record(value["after"], "a record", len(keys)),
    )


# ------------------------------- asking ------------------------------- #


# A service that times out is not asked again for a while (Home asks for every team it shows); a
# refused what-if or any other failure doesn't pause the asks.
PAUSE_AFTER_TIMEOUT_S = 60.0
_paused_until = 0.0


def _pause_on_timeout(exc: Exception) -> None:
    global _paused_until
    if isinstance(exc, httpx.TimeoutException):
        _paused_until = time.monotonic() + PAUSE_AFTER_TIMEOUT_S
        log.warning("matchup_whatif_paused", seconds=PAUSE_AFTER_TIMEOUT_S, error=type(exc).__name__)


def _askable() -> bool:
    return KIND in fantasy_client.RUST_ANSWERS and optimizer_client.enabled() and time.monotonic() >= _paused_until


async def _scoring(league_info: Any, team_id: int, ctx: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """The league's scoring as the service takes it (the team's scoring preview honoured, as the
    matchup read values its players); None: a failed read."""
    try:
        return await run_db("matchup_whatif.scoring", fantasy_client.board_scoring, league_info, team_id)
    except Exception as exc:
        optimizer_client.answer_failed(KIND, exc, ctx)
        return None


async def _ask(body: Mapping[str, Any], ctx: Mapping[str, Any]) -> Optional[WhatIf]:
    try:
        answer = await asyncio.to_thread(fantasy_client.answer, KIND, body, ctx,
                                         check=lambda a: read_answer(a, body), on_failure=_pause_on_timeout)
    except BadRequestError as exc:   # a refusal with a code: Python answers it as before
        optimizer_client.answer_failed(KIND, exc, ctx)
        return None
    return read_answer(answer, body) if answer is not None else None


async def what_if(league_info: Any, team_id: int, *, start: date, today: date, last_day: int,
                  current: tuple[float, float], you: Sequence[SidePlayer], opponent: Sequence[SidePlayer],
                  moves: Sequence[Move], python: PythonWhatIf, python_figures: Mapping[str, Any],
                  caller: str, base: Optional[Sequence[Mapping[str, Any]]] = None,
                  scoring: Optional[Mapping[str, Any]] = None) -> Optional[WhatIf]:
    """Dime's what-if priced by the service (see the module docstring); None: keep Python's.
    `python` and `python_figures` (before, after, opponent; a category league's records) are Python's
    own, for the log. A category league needs `base`, each side's totals so far (`base_of`).
    `scoring` is the scoring the caller's own figures are under (`fantasy_client.scoring_body`), so the
    service's answer and the caller's comparison name the same categories; read here when not given."""
    if not _askable():
        return None
    ctx = {"team_id": team_id, "caller": caller, "moves": len(moves)}
    if scoring is None:
        scoring = await _scoring(league_info, team_id, ctx)
    if scoring is None:
        return None
    if scoring.get("categories") is not None and base is None:
        optimizer_client.answer_failed(KIND, ValueError("a category what-if without the totals so far"), ctx)
        return None
    body = request(start=start, today=today, last_day=last_day, scoring=scoring, current=current,
                   you=you, opponent=opponent, moves=moves, base=base)
    found = await _ask(body, ctx)
    if found is None:
        return None
    games = [(a.add_games, a.drop_games) for a in python.moves]
    records = {} if found.categories is None else {
        "record_before": _wlt(found.categories.before), "record_after": _wlt(found.categories.after)}
    log.info("what_if_compared", team_id=team_id, caller=caller, moves=len(moves),
             games_same=games == [(a.add_games, a.drop_games) for a in found.moves],
             **{f"python_{k}": v for k, v in python_figures.items()}, before=found.before, after=found.after,
             opponent=found.opponent, chance_before=found.chance_before, chance_after=found.chance_after,
             priced=found.priced, players=found.players, as_of=found.as_of.isoformat(), **records)
    return found


def _wlt(r: Record) -> str:
    return f"{r.wins}-{r.losses}-{r.ties}"


async def projection(md: Any, league_info: Any, team_id: int, *, caller: str, live: bool = False,
                     week: Optional[Mapping[str, Any]] = None, today: Optional[date] = None) -> Optional[WhatIf]:
    """A matchup with both rosters priced by the service and no moves: each side's projected final
    (a category league's totals) and the chance it is won (`chance_before`). None: guess the chance
    from the matchup read's own numbers (`team_overview_service.guessed_chance`). `md` is a matchup
    read (`MatchupData`, or `LiveMatchupData` with `live`). Never raises."""
    try:
        if md is None or not _askable():
            return None
        from services import schedule_service

        today = today or schedule_service.get_nba_today()
        week = week or schedule_service.get_current_matchup(today)
        # our calendar's week must be the read's matchup, or the game days are another week's
        if week is None or week["start_date"].isoformat() != md.matchup_period_start \
                or week["end_date"].isoformat() != md.matchup_period_end:
            return None
        ctx = {"team_id": team_id, "caller": caller, "moves": 0}
        scoring = await _scoring(league_info, team_id, ctx)
        if scoring is None:
            return None
        categories = scoring.get("categories") is not None
        if categories != (md.scoring_format == "categories"):
            return None                 # the read is scored another way than the team's scoring
        base = base_of(md) if categories else None
        if categories and base is None:
            return None
        if getattr(md, "baseline_stale_days", 0) > 0:
            # the live score is knowably short (a day's games are missing from it) and the request
            # holds only the games left: the guess from the read's own numbers stands
            return None
        provider = league_info.provider
        today_index = int(week["current_day_index"])
        # today's box scores count in the score so far only when they are today's
        live = live and getattr(md, "game_date", None) == today.isoformat()
        if live and (_underway(md.your_team.roster) or _underway(md.opponent_team.roster)):
            # part of a game is in the score and the rest is unknown: the guess from the read's own
            # numbers stands until it is final
            return None
        you = side_of(md.your_team.roster, week, today_index, provider, live=live)
        opponent = side_of(md.opponent_team.roster, week, today_index, provider, live=live)
        current = (float(md.your_team.current_score or 0.0), float(md.opponent_team.current_score or 0.0))
        body = request(start=week["start_date"], today=today, last_day=(week["end_date"] - week["start_date"]).days,
                       scoring=scoring, current=current, you=you, opponent=opponent, base=base)
        found = await _ask(body, ctx)
        if found is None or found.chance_before is None:
            return None
        if categories:
            from services.team_overview_service import guessed_chance

            guessed = guessed_chance(md, getattr(md, "projected_category_comparison", None))
        else:
            guessed = points_chance(current[0], current[1], md.your_team.projected_score,
                                    md.opponent_team.projected_score)
        log.info("matchup_chance_compared", team_id=team_id, caller=caller, live=live,
                 python=round(guessed, 3) if guessed is not None else None, chance=round(found.chance_before, 3),
                 python_you=md.your_team.projected_score, python_opponent=md.opponent_team.projected_score,
                 you=found.before, opponent=found.opponent, priced=found.priced, players=found.players,
                 as_of=found.as_of.isoformat())
        return found
    except Exception as exc:          # the chance sharpens a read, never a reason to fail it
        log.warning("matchup_chance_failed", team_id=team_id, caller=caller, error=f"{type(exc).__name__}: {exc}")
        return None
