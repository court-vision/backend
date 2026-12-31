"""
The matchup's what-if and win chance from the features service ("Facts in Python, processing in
Rust", step 4c): Dime's `project_matchup` (and the move proposals that quote it), Dime's
`get_matchup` win chance and the Home desk's where the league projection has none, priced by the
pricing engine (`POST /v1/matchup/whatif`, the features repo's
`fantasy/src/matchup.rs`).

A points matchup is the score so far plus each counting player's games left. The service counts
each game at the engine's expected points that night, his line under the league's weights times the
chance he plays, the price the streamer list and the day's lineup already use. A player it doesn't
price counts his per-game figure, the engine's own price or 0 (no stored average since step 7e).
Both sides are priced the same way, so the margin and the win chance compare like with like.

The backend keeps every rule that is a fact or a choice: the matchup read (the scores so far, both
rosters, who counts: off IR and not injured), the calendar's game days, each move's day, the drop
the rule picks, the protected players, and the words for a refused move. The moves are checked and
applied here first (`apply_moves`), so a move the service refuses never reaches it.

A category league (step 7b) sends its categories and each side's totals so far (the read's
`categories`: totals, and the makes and attempts behind the rates). Every counting player's games
add to his side's totals: the night's line times the chance he plays it where the engine prices
him; one it doesn't price adds nothing (no stored line since step 7e). The service answers each category's projected totals, the records
before and after, and the chance from the categories' races. A league that scores double-doubles
prices the line's chance of one.

- `what_if` answers Dime's what-if. When the service can't (not set up, no engine state, a failure:
  logged and a `failed` row on the Latency page) it raises `fantasy_client.unavailable()` and Dime
  says it couldn't price; the Python figures that answered before are gone (step 7c).
- `projection` answers a matchup with no moves the same way: both finals and the win chance, for
  Dime's `get_matchup` and the Home desk. None: no chance is shown (the guess from the matchup
  read's own projected scores, the stored averages, is gone since step 7d). On a live score a final
  game counts once (in the score, not again in the projection), and a game in progress counts for
  the share of it still to play (`tonight_left`, off its period and clock: what he has scored is in
  the score). Logged `matchup_chance`.
- A timeout pauses the asks for a minute, as `services.numbers.stream_rank` does.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Iterable, Mapping, Optional, Sequence

from typestry import features

from cv_core.logging import get_logger
from cv_core.sports import NBA, Sport
from db.base import run_db
from schemas.common import FantasyProvider
from schemas.matchup import MatchupLimit, MatchupMinimum
from services.numbers import fantasy_client
from services.numbers.matchup_projection import Move, SidePlayer
from services.scoring import limits
from services.scoring.models import StatLine
from services.sports import BASKETBALL, SportFacts, facts_of

log = get_logger("matchup_whatif")

KIND = features.MATCHUP_WHATIF.name


# ------------------------------- the inputs ------------------------------- #


def game_days(week: Mapping[str, Any], team: Optional[str], from_day: int) -> tuple[int, ...]:
    """The matchup days (0-based) from `from_day` on that `team` plays, off the calendar the
    projection reads."""
    from cv_core.espn_vocab import normalize_nba_abbrev

    if not team:
        return ()
    games = week["games"].get(team) or week["games"].get(normalize_nba_abbrev(team)) or {}
    return tuple(sorted(int(d) for d in games if int(d) >= from_day))


def _week_of(facts: SportFacts, md: Any, today: date) -> Optional[dict[str, Any]]:
    """A matchup read's days as `game_days` reads a week of the calendar, by the sport's own games: a
    rained out one isn't among them, and the one played in its place is. Blocking."""
    if not md.matchup_period_start or not md.matchup_period_end:
        return None
    start, end = date.fromisoformat(md.matchup_period_start), date.fromisoformat(md.matchup_period_end)
    if not start <= today <= end:
        return None
    games: dict[str, dict[str, bool]] = {}
    for day, on in facts.games(facts.days(start, end)).items():
        for game in on:
            for team in (game.home_team_id, game.away_team_id):
                games.setdefault(team, {})[str(facts.steps(start, day))] = True
    return {"start_date": start, "end_date": end, "games": games, "current_day_index": facts.steps(start, today)}


def counts(p: Any, provider: FantasyProvider, sport: Sport = NBA) -> bool:
    """Whether the projection counts a roster player: off IR and not injured (the provider builds' rule).
    Where a lineup is for the whole week, whoever is on its bench stays there."""
    if sport.lineup_period == "week":
        return sport.slot_ids.get(p.lineup_slot) in sport.active_slot_ids
    benched = ("IR", "IL", "IL+", "BE") if provider == FantasyProvider.YAHOO else ("IR", "")
    return p.lineup_slot not in benched and not p.injured


# A box score's game status: 2 in progress, 3 final (`LiveMatchupPlayer.live.game_status`)
IN_PROGRESS, FINAL = 2, 3


def share_left(overlay: Any) -> float:
    """The share of a game in progress still to play, off its period and clock
    (`league_projection_service.game_left`: overtime counts as almost none, an unreadable clock as
    half)."""
    from services.numbers.league_projection_service import game_left

    left = game_left("in_progress", getattr(overlay, "period", None), getattr(overlay, "game_clock", None),
                     None, datetime.now(timezone.utc))
    return 0.5 if left is None else float(left)


def side_of(roster: Iterable[Any], week: Mapping[str, Any], today_index: int, provider: FantasyProvider, *,
            live: bool = False, sport: Sport = NBA) -> list[SidePlayer]:
    """A matchup read's roster as the projection sees it. `live`: the roster carries today's box
    scores (`LiveMatchupPlayer.live`), and the score so far counts them, so a player whose game is
    final doesn't count tonight again, and one whose game is in progress counts what is left of it
    (`share_left`, or what the sport says of it: `SportFacts.work_left`)."""
    out = []
    for p in roster:
        days = game_days(week, p.team, today_index)
        overlay = getattr(p, "live", None) if live else None
        tonight_left: Optional[float] = getattr(p, "_left", None) if live else None
        if tonight_left is not None:            # his sport says it, for one with no line yet too
            if tonight_left <= 0 or today_index not in days:
                days, tonight_left = tuple(d for d in days if d != today_index), None
        elif overlay is not None and overlay.game_status >= FINAL:
            days = tuple(d for d in days if d != today_index)
        elif overlay is not None and overlay.game_status == IN_PROGRESS and today_index in days:
            tonight_left = share_left(overlay)
        # `avg_points`: the engine's per-game price, 0 when it doesn't price him (step 7e); no line
        out.append(SidePlayer(p.nba_player_id, p.name, p.team, float(p.avg_points or 0.0), days,
                              counts(p, provider, sport), None, tonight_left))
    return out


def _line(line: Optional[StatLine]) -> Optional[dict[str, float]]:
    """A stored line per game as the service takes it: every stat it carries."""
    if line is None:
        return None
    return {k: float(v) for k in StatLine.field_names() if k != "gp" and (v := getattr(line, k, 0.0))}


def _side(p: SidePlayer, categories: bool = False) -> features.SidePlayer:
    out: features.SidePlayer = {"player_id": p.player_id, "name": p.name, "value": float(p.value),
                                "game_days": [int(d) for d in p.game_days], "counts": bool(p.counts)}
    if categories:
        out["line"] = _line(p.line)
    if p.tonight_left is not None:
        out["tonight_left"] = round(min(max(float(p.tonight_left), 0.0), 1.0), 4)
    return out


def base_of(md: Any) -> Optional[list[features.SideTotals]]:
    """Each side's category totals so far, as a matchup read holds them (yours, the opponent's);
    None when the read has none for a side."""
    out: list[features.SideTotals] = []
    for side in (md.your_team, md.opponent_team):
        cat = getattr(side, "categories", None)
        if cat is None:
            return None
        out.append({"totals": {k: float(v) for k, v in (cat.totals or {}).items() if v is not None},
                    "raw": {k: float(v) for k, v in cat.raw.items() if v is not None} if cat.raw else None})
    return out


def request(*, start: date, today: date, last_day: int, scoring: fantasy_client.Scoring, current: tuple[float, float],
            you: Sequence[SidePlayer], opponent: Sequence[SidePlayer], moves: Sequence[Move] = (),
            base: Optional[Sequence[features.SideTotals]] = None, limit: Optional[MatchupLimit] = None,
            minimum: Optional[MatchupMinimum] = None) -> features.MatchupRequest:
    """A matchup as the service takes it: the moves' adds once each, by NBA id. A category league also
    sends `base`, each side's totals so far (`base_of`); no stored line since step 7e (the engine
    prices each night's line itself). `limit` and `minimum` are the read's own."""
    adds: dict[int, SidePlayer] = {}
    for m in moves:
        if m.add is not None and m.add.player_id is not None:
            adds.setdefault(m.add.player_id, m.add)
    categories = scoring.get("categories")
    cats = categories is not None
    body: features.MatchupRequest = {
        "start": start.isoformat(), "today": today.isoformat(), "last_day": int(last_day),
        "weights": dict(scoring["weights"]), "current": [float(current[0]), float(current[1])],
        "you": [_side(p, cats) for p in you], "opponent": [_side(p, cats) for p in opponent],
        "adds": [_side(p, cats) for p in adds.values()],
        "moves": [{"day": int(m.day), "add": m.add.player_id if m.add is not None else None, "drop": m.drop_id}
                  for m in moves],
    }
    if "sport" in scoring:
        body["sport"] = scoring["sport"]
    if "position_weights" in scoring:
        body["position_weights"] = scoring["position_weights"]
    if categories is not None:
        body["categories"] = categories
        body["base"] = list(base) if base is not None else None
    if limit is not None:
        body["limit"] = limits.both_sides(limit)
    if minimum is not None:
        body["minimum"] = limits.minimum(minimum)
    return body


# ------------------------------- the answer ------------------------------- #


@dataclass(frozen=True)
class WhatIf:
    before: float                      # your projected final as the roster stands (category value in a category league)
    after: float                       # and after the moves
    opponent: float                    # the opponent's, as its roster stands
    chance_before: Optional[float]
    chance_after: Optional[float]
    moves: Sequence[features.WhatifMove]    # in day order, as applied
    priced: int                        # players the engine priced (both sides and the adds)
    players: int
    as_of: date                        # the engine's day
    categories: Optional[features.CategoryFigures] = None   # a category league's totals and records


def _chance(value: Optional[float], what: str) -> Optional[float]:
    if value is not None and not 0.0 <= value <= 1.0:
        raise ValueError(f"{what} is not a chance")
    return value


def read_answer(answer: features.MatchupAnswer, body: features.MatchupRequest) -> WhatIf:
    """The service's what-if. Raises ValueError unless it is the one asked: the moves sent, applied in
    day order, the players sent counted, and in a category league the categories sent."""
    sent = sorted(body.get("moves", []), key=lambda m: m["day"])          # stable, as both sides apply them
    moves = answer["moves"]
    if [(m["day"], m["add"], m["drop"]) for m in moves] != [(s["day"], s.get("add"), s.get("drop")) for s in sent]:
        raise ValueError("moves that aren't the ones sent, in day order")
    if answer["players"] != len(body["you"]) + len(body["opponent"]) + len(body.get("adds", [])) \
            or answer["priced"] > answer["players"]:
        raise ValueError("a count of players that isn't the ones sent")
    engine = answer["engine"]
    if engine is None:
        raise ValueError("a what-if without the engine state it was priced from")
    asked = body.get("categories")
    return WhatIf(
        before=answer["you"]["before"], after=answer["you"]["after"], opponent=answer["opponent"],
        chance_before=_chance(answer["win_chance"]["before"], "the win chance"),
        chance_after=_chance(answer["win_chance"]["after"], "the win chance after"),
        moves=moves, priced=answer["priced"], players=answer["players"], as_of=date.fromisoformat(engine["as_of"]),
        categories=_categories(answer["categories"], [c["key"] for c in asked]) if asked is not None else None,
    )


def _categories(found: Optional[features.CategoryFigures], keys: Sequence[str]) -> features.CategoryFigures:
    """A category league's figures. Raises unless they are the categories sent, in order, and each
    record counts them all."""
    if found is None or [r["key"] for r in found["rows"]] != list(keys):
        raise ValueError("category totals that aren't the categories sent")
    if any(r["wins"] + r["losses"] + r["ties"] != len(keys) for r in (found["before"], found["after"])):
        raise ValueError("a record that doesn't count every category")
    return found


# ------------------------------- asking ------------------------------- #


# A service that times out is not asked again for a while (Home asks for every team it shows); a
# refused what-if or any other failure doesn't pause the asks.
PAUSE_AFTER_TIMEOUT_S = 60.0
_paused_until = 0.0


def _pause_on_timeout(exc: Exception) -> None:
    global _paused_until
    if isinstance(exc, fantasy_client.TimedOut):
        _paused_until = time.monotonic() + PAUSE_AFTER_TIMEOUT_S
        log.warning("matchup_whatif_paused", seconds=PAUSE_AFTER_TIMEOUT_S, error=type(exc).__name__)


def _paused() -> bool:
    return time.monotonic() < _paused_until


async def _scoring(league_info: Any, team_id: int, ctx: Mapping[str, Any]) -> fantasy_client.Scoring:
    """The league's scoring as the service takes it (the team's scoring preview honoured, as the
    matchup read values its players). Raises `unavailable()` on a failed read (a failed call)."""
    try:
        return await run_db("matchup_whatif.scoring", fantasy_client.board_scoring, league_info, team_id)
    except Exception as exc:
        raise fantasy_client.failed_here(KIND, exc, ctx) from None


async def _ask(body: features.MatchupRequest, ctx: Mapping[str, Any]) -> WhatIf:
    answer = await asyncio.to_thread(fantasy_client.answer, features.MATCHUP_WHATIF, body, ctx,
                                     check=lambda a: read_answer(a, body), on_failure=_pause_on_timeout)
    return read_answer(answer, body)


async def what_if(league_info: Any, team_id: int, *, start: date, today: date, last_day: int,
                  current: tuple[float, float], you: Sequence[SidePlayer], opponent: Sequence[SidePlayer],
                  moves: Sequence[Move], caller: str, base: Optional[Sequence[features.SideTotals]] = None,
                  scoring: Optional[fantasy_client.Scoring] = None) -> WhatIf:
    """Dime's what-if priced by the service (see the module docstring); raises `unavailable()` when
    it can't. A category league needs `base`, each side's totals so far (`base_of`). `scoring` is the
    scoring the caller's own figures are under (`fantasy_client.scoring_body`), so the service's
    answer and the caller's words name the same categories; read here when not given."""
    ctx = {"team_id": team_id, "caller": caller, "moves": len(moves)}
    if _paused():  # turned away unasked; recorded like any failure
        raise fantasy_client.failed(KIND, fantasy_client.Paused("a timeout within the last minute"), ctx)
    if scoring is None:
        scoring = await _scoring(league_info, team_id, ctx)
    if scoring.get("categories") is not None and base is None:
        raise fantasy_client.failed_here(KIND, ValueError("a category what-if without the totals so far"), ctx)
    body = request(start=start, today=today, last_day=last_day, scoring=scoring, current=current,
                   you=you, opponent=opponent, moves=moves, base=base)
    return await _ask(body, ctx)


async def projection(md: Any, league_info: Any, team_id: int, *, caller: str, live: bool = False,
                     week: Optional[Mapping[str, Any]] = None, today: Optional[date] = None) -> Optional[WhatIf]:
    """A matchup with both rosters priced by the service and no moves: each side's projected final
    (a category league's totals) and the chance it is won (`chance_before`). None: no chance to
    show (the service couldn't price it, or the read can't be priced: another week, another
    scoring, a live score knowably short). `md` is a matchup read (`MatchupData`, or
    `LiveMatchupData` with `live`). Never raises."""
    try:
        if md is None or _paused():
            return None
        facts = facts_of(md)
        today = today or facts.today()
        if week is None:
            week = (facts.week_of(today) if facts is BASKETBALL
                    else await run_db("matchup_whatif.games", _week_of, facts, md, today))
        # our calendar's week must be the read's matchup, or the game days are another week's
        if week is None or week["start_date"].isoformat() != md.matchup_period_start \
                or week["end_date"].isoformat() != md.matchup_period_end:
            return None
        ctx = {"team_id": team_id, "caller": caller, "moves": 0}
        scoring = await _scoring(league_info, team_id, ctx)
        categories = scoring.get("categories") is not None
        if categories != (md.scoring_format == "categories"):
            return None                 # the read is scored another way than the team's scoring
        base = base_of(md) if categories else None
        if categories and base is None:
            return None
        if getattr(md, "baseline_stale_days", 0) > 0:
            # the live score is knowably short (a day's games are missing from it) and the request
            # holds only the games left: no chance rather than one off a short score
            return None
        provider = league_info.provider
        today_index = int(week["current_day_index"])
        # today's box scores count in the score so far only when they are today's
        live = live and getattr(md, "game_date", None) == today.isoformat()
        you = side_of(md.your_team.roster, week, today_index, provider, live=live, sport=facts.sport)
        opponent = side_of(md.opponent_team.roster, week, today_index, provider, live=live, sport=facts.sport)
        current = (float(md.your_team.current_score or 0.0), float(md.opponent_team.current_score or 0.0))
        body = request(start=week["start_date"], today=today, last_day=facts.steps(week["start_date"], week["end_date"]),
                       scoring=scoring, current=current, you=you, opponent=opponent, base=base,
                       limit=getattr(md, "limit", None), minimum=getattr(md, "minimum", None))
        found = await _ask(body, ctx)
        if found.chance_before is None:
            return None
        underway = sum(1 for p in (*you, *opponent) if p.tonight_left is not None)
        log.info("matchup_chance", team_id=team_id, caller=caller, live=live, underway=underway,
                 chance=round(found.chance_before, 3), you=found.before, opponent=found.opponent,
                 priced=found.priced, players=found.players, as_of=found.as_of.isoformat())
        return found
    except Exception as exc:          # the chance sharpens a read, never a reason to fail it
        log.warning("matchup_chance_failed", team_id=team_id, caller=caller, error=f"{type(exc).__name__}: {exc}")
        return None
