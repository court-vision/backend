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

- `what_if` answers Dime's what-if, None when the service can't (not set up, no engine state, a
  category league or one that scores game-only stats, a failure: logged and a `failed` row on the
  Latency page): the caller keeps Python's figures. Each answer is logged `what_if_compared`
  beside Python's.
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
        out.append(SidePlayer(p.nba_player_id, p.name, p.team, float(p.avg_points or 0.0), days, counts(p, provider)))
    return out


def _side(p: SidePlayer) -> dict[str, Any]:
    return {"player_id": p.player_id, "name": p.name, "value": float(p.value),
            "game_days": [int(d) for d in p.game_days], "counts": bool(p.counts)}


def request(*, start: date, today: date, last_day: int, weights: Mapping[str, float], current: tuple[float, float],
            you: Sequence[SidePlayer], opponent: Sequence[SidePlayer], moves: Sequence[Move] = ()) -> dict[str, Any]:
    """A matchup as the service takes it (`fantasy::matchup::MatchupRequest`): the moves' adds once
    each, by NBA id."""
    adds: dict[int, SidePlayer] = {}
    for m in moves:
        if m.add is not None and m.add.player_id is not None:
            adds.setdefault(m.add.player_id, m.add)
    return {
        "start": start.isoformat(), "today": today.isoformat(), "last_day": int(last_day),
        "weights": dict(weights), "current": [float(current[0]), float(current[1])],
        "you": [_side(p) for p in you], "opponent": [_side(p) for p in opponent],
        "adds": [_side(p) for p in adds.values()],
        "moves": [{"day": int(m.day), "add": m.add.player_id if m.add is not None else None, "drop": m.drop_id}
                  for m in moves],
    }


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
class WhatIf:
    before: float                      # your projected final as the roster stands
    after: float                       # and after the moves
    opponent: float                    # the opponent's, as its roster stands
    chance_before: Optional[float]
    chance_after: Optional[float]
    moves: tuple[Applied, ...]         # in day order, as applied
    priced: int                        # players the engine priced (both sides and the adds)
    players: int
    as_of: date                        # the engine's day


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
    return WhatIf(
        before=_number(you["before"], "your projection"), after=_number(you["after"], "your projection after"),
        opponent=_number(answer["opponent"], "the opponent's projection"),
        chance_before=_chance(chance["before"], "the win chance"),
        chance_after=_chance(chance["after"], "the win chance after"),
        moves=tuple(applied), priced=priced, players=players, as_of=date.fromisoformat(engine["as_of"]),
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


async def _weights(league_info: Any, team_id: int, ctx: Mapping[str, Any]) -> Optional[dict[str, float]]:
    """The league's points weights (the team's scoring preview honoured, as the matchup read values
    its players); None: a category league, one that scores game-only stats, or a failed read."""
    try:
        return await run_db("matchup_whatif.weights", fantasy_client.board_weights, league_info, team_id)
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
                  moves: Sequence[Move], python: PythonWhatIf, python_figures: Mapping[str, Optional[float]],
                  caller: str) -> Optional[WhatIf]:
    """Dime's what-if priced by the service (see the module docstring); None: keep Python's.
    `python` and `python_figures` (before, after, opponent) are Python's own, for the log."""
    if not _askable():
        return None
    ctx = {"team_id": team_id, "caller": caller, "moves": len(moves)}
    weights = await _weights(league_info, team_id, ctx)
    if weights is None:
        return None
    body = request(start=start, today=today, last_day=last_day, weights=weights, current=current,
                   you=you, opponent=opponent, moves=moves)
    found = await _ask(body, ctx)
    if found is None:
        return None
    games = [(a.add_games, a.drop_games) for a in python.moves]
    log.info("what_if_compared", team_id=team_id, caller=caller, moves=len(moves),
             games_same=games == [(a.add_games, a.drop_games) for a in found.moves],
             python_before=python_figures.get("before"), python_after=python_figures.get("after"),
             python_opponent=python_figures.get("opponent"), before=found.before, after=found.after,
             opponent=found.opponent, chance_before=found.chance_before, chance_after=found.chance_after,
             priced=found.priced, players=found.players, as_of=found.as_of.isoformat())
    return found


async def projection(md: Any, league_info: Any, team_id: int, *, caller: str, live: bool = False,
                     week: Optional[Mapping[str, Any]] = None, today: Optional[date] = None) -> Optional[WhatIf]:
    """A points matchup with both rosters priced by the service and no moves: each side's projected
    final and the chance it is won (`chance_before`). None: guess the chance from the matchup read's
    own numbers (`team_overview_service.guessed_chance`). `md` is a matchup read (`MatchupData`, or
    `LiveMatchupData` with `live`). Never raises."""
    try:
        if md is None or md.scoring_format == "categories" or not _askable():
            return None
        from services import schedule_service

        today = today or schedule_service.get_nba_today()
        week = week or schedule_service.get_current_matchup(today)
        # our calendar's week must be the read's matchup, or the game days are another week's
        if week is None or week["start_date"].isoformat() != md.matchup_period_start \
                or week["end_date"].isoformat() != md.matchup_period_end:
            return None
        ctx = {"team_id": team_id, "caller": caller, "moves": 0}
        weights = await _weights(league_info, team_id, ctx)
        if weights is None:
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
                       weights=weights, current=current, you=you, opponent=opponent)
        found = await _ask(body, ctx)
        if found is None or found.chance_before is None:
            return None
        guessed = points_chance(current[0], current[1], md.your_team.projected_score, md.opponent_team.projected_score)
        log.info("matchup_chance_compared", team_id=team_id, caller=caller, live=live,
                 python=round(guessed, 3) if guessed is not None else None, chance=round(found.chance_before, 3),
                 python_you=md.your_team.projected_score, python_opponent=md.opponent_team.projected_score,
                 you=found.before, opponent=found.opponent, priced=found.priced, players=found.players,
                 as_of=found.as_of.isoformat())
        return found
    except Exception as exc:          # the chance sharpens a read, never a reason to fail it
        log.warning("matchup_chance_failed", team_id=team_id, caller=caller, error=f"{type(exc).__name__}: {exc}")
        return None
