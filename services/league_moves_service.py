"""
Moves tested against one owned team's league (the Analysis desk plan, step 5): a trade,
an add or a drop re-projected for both teams it touches (`services.league_moves.move_test`),
and the trades both teams gain from (`find_trades`). Nothing here sends a move.

The reads are the league projection's (`league_projection_service.read_league`: one ESPN
league read with every roster, the morning's live projection, the calendar and today's
games so far) and the values' free agents (`league_values_service`: ESPN's most-owned free
agents and waiver claims, valued the same way). The finder never offers or drops your
protected players (`roster_protection`), and says when they couldn't be read; it lists your
free-agent moves worth making before any trade, which every trade counts from. ESPN points
leagues only, as the projection, with the same 400 codes for anything else. The features
service answers both on the pricing engine's prices (`league_projection_service.rust_answer`):
the trade finder's search on the league request (`check_trades` reads its answer), and the move
tester. When it can't, its trade finder searches Python's prices (`optimizer_client.answer_trades`),
and Python's `league_moves.find_trades` and `move_test` are the last fallback.
"""

from __future__ import annotations

import asyncio
from datetime import date
from typing import Any, Mapping, Optional, Sequence

from core.compute import run_cpu
from core.errors import BadRequestError
from core.logging import get_logger
from db.base import run_db
from schemas.common import LeagueInfo
from schemas.league_moves import FoundTrade, FreeAgentMove, PartnerFreeAgentMove
from services import league_moves as lm
from services import optimizer_client
from services import league_projection as lp
from services import league_projection_service as lps
from services import league_values as lv
from services import league_values_service as lvs

log = get_logger("league_moves")

TRADES_WINDOW = "rest_of_season"


async def _read(league_info: LeagueInfo, today: date):
    """The league read for a move, its free agents valued, and whether ESPN's list loaded."""
    lps.ensure_espn(league_info)
    payload, listed = await asyncio.gather(lps.read_points_league(league_info), lvs.read_free_agents(league_info))
    read = await lps.read_league(league_info, today, payload=payload)
    if read.league.mine is None:
        raise BadRequestError("LEAGUE_MOVE_NO_TEAM", "Court Vision could not tell which team in this league is yours")
    rostered = {e.player_id for _, _, es in read.entries for e in es}
    pool = await run_db("league_moves.free_agents", lvs.value_free_agents, listed or [], league_info, read.snapshot,
                        rostered)
    return read, [p for _, p in pool], listed is not None


async def _protected(team_id: int) -> tuple[frozenset[int], bool]:
    """Your protected players, and whether they could be read. A failed read leaves none
    out but is said: the finder only suggests, yet nothing checks a keeper it offers again
    (a trade is sent on ESPN), so it can't pass for a team that protects nobody."""
    from services import roster_protection

    try:
        return await roster_protection.ids(team_id), True
    except Exception as exc:
        log.warning("league_trades_protections_unread", team_id=team_id, error=str(exc))
        return frozenset(), False


def _join(words: Sequence[str]) -> str:
    words = list(words)
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1]


def _names(rows: Sequence[dict]) -> str:
    return _join([r["name"] for r in rows])


def _sentence(text: str) -> str:
    """`text` ended with one full stop, a name ending in one (Jr.) not given a second."""
    return text if text.endswith(".") else text + "."


def _pickups(moves: Sequence[dict]) -> str:
    return _join([f"add {m['add']['name']} for {m['drop']['name']}" if m.get("drop")
                  else f"add {m['add']['name']} to your open spot" for m in moves])


def _common_notes(read: lps.LeagueRead, from_day: str, incomplete: Sequence[int]) -> list[str]:
    day = date.fromisoformat(from_day)
    notes = [f"The move counts from {day:%a %b} {day.day}: a trade waits on ESPN's review and a claim on the "
             "waiver clock, so until then every roster plays as it is."]
    if incomplete:
        weeks = _join([str(w) for w in sorted(incomplete)])
        notes.append(f"The calendar is missing games in week{'s' if len(incomplete) > 1 else ''} {weeks} that the "
                     "NBA hasn't scheduled yet, so every roster is undercounted there alike.")
    if read.snapshot is None:
        notes.append("No live projection this morning: players are valued off stored stats and expected to "
                     "play every game.")
    return notes


def move_notes(result: dict[str, Any], read: lps.LeagueRead, free_agents_loaded: bool) -> list[str]:
    notes = _common_notes(read, result["from_day"], result["incomplete_weeks"])
    move = result["move"]
    if move["partner_drops"]:
        notes.append(f"{move['partner_name']} would be a player over, so the projection drops "
                     f"{_names(move['partner_drops'])}, the least worth to them over the rest of the season.")
    if move["partner_adds"]:
        notes.append(f"{move['partner_name']} would have an open spot, so the projection picks up "
                     f"{_names(move['partner_adds'])}, the best free agent left.")
    if move["open_spots"]:
        one = move["open_spots"] == 1
        notes.append(f"You'd have {move['open_spots']} open roster spot{'' if one else 's'}: add a free agent to "
                     f"the move to fill {'it' if one else 'them'}.")
    if not free_agents_loaded:
        notes.append("ESPN's free agent list didn't load, so no free agent can be added or picked up.")
    if result["in_playoffs"]:
        notes.append("The playoffs have started: odds are no longer simulated.")
    return notes


async def move_test(league_info: LeagueInfo, move: lm.Move, *, today: Optional[date] = None,
                    runs: int = lp.SIMULATIONS) -> dict[str, Any]:
    """The league projected with and without the move, for both teams it touches."""
    from services.matchup_days import fantasy_today

    today = today or fantasy_today()
    read, free_agents, loaded = await _read(league_info, today)
    # Rust prices the league from the engine (a move it can't take is refused with Python's own
    # code); Python tests it on the stored snapshot when the service can't answer
    result = await lps.rust_answer("league_move", read.league, read.weeks, today, league_info, seed=read.seed,
                                   runs=runs, free_agents=tuple(free_agents), move=move_body(move))
    if result is not None:
        as_of = result.pop("engine")["as_of"]
        result.pop("ms", None)
    else:
        try:
            result = await run_cpu("league_moves.test", lm.move_test, read.league, read.weeks, today, free_agents,
                                   move, runs=runs, seed=read.seed)
        except lm.MoveError as e:
            raise BadRequestError(e.code, e.message) from None
        as_of = read.snapshot.as_of.isoformat() if read.snapshot else None
    log.info("league_move_tested", league_id=league_info.league_id, give=len(move.give), get=len(move.get),
             add=len(move.add), drop=len(move.drop), partner=move.partner, live_as_of=as_of)
    return {
        "league_name": (read.payload.get("settings") or {}).get("name"),
        "format": "points",
        "today": today.isoformat(),
        "projection_as_of": as_of,
        **result,
        "notes": move_notes(result, read, loaded),
    }


_TRADE_FIELDS = {"from_day": str, "days": int, "trades": list, "free_agent_moves": list,
                 "partner_free_agent_moves": list, "tried": int, "valued": int, "both_gain": int, "complete": bool,
                 "lineups_valued": int}


def check_trades(answer: Mapping[str, Any]) -> None:
    """The service's trade search as `find_trades` answers one, or ValueError: the fields the service
    reads are there, and each trade and free-agent move reads as the response's own model (the old
    path built them in `trades_response`; this one passes the service's rows through)."""
    for key, kind in _TRADE_FIELDS.items():
        value = answer.get(key)
        if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
            raise ValueError(f"the trade search's {key} is {value!r}")
    date.fromisoformat(answer["from_day"])            # the notes name the day
    for key in ("start", "end"):                      # None when the window has no days left
        if key not in answer:
            raise ValueError(f"the trade search has no {key}")
        if answer[key] is not None and not isinstance(answer[key], str):
            raise ValueError(f"the trade search's {key} is {answer[key]!r}")
    for m in answer["free_agent_moves"]:
        if not isinstance(m, dict) or "gain_week" not in m:
            raise ValueError("a free-agent move without its gain a week")   # the notes add them up
    # a ValidationError is a ValueError
    for t in answer["trades"]:
        FoundTrade.model_validate(t)
    for m in answer["free_agent_moves"]:
        FreeAgentMove.model_validate(m)
    for m in answer["partner_free_agent_moves"]:
        PartnerFreeAgentMove.model_validate(m)


def move_body(move: lm.Move) -> dict[str, Any]:
    """A move as the service takes it (`fantasy::moves::MoveIn`), by ESPN ids."""
    return {"give": list(move.give), "get": list(move.get), "add": list(move.add), "drop": list(move.drop),
            "partner": move.partner}


async def find_trades(team_id: int, league_info: LeagueInfo, *, window: Optional[str] = None,
                      first_matchup: Optional[int] = None, last_matchup: Optional[int] = None,
                      partner: Optional[int] = None, today: Optional[date] = None) -> dict[str, Any]:
    """The trades both teams gain from over a window of matchups (rest of the season by
    default), best for you first."""
    from services.matchup_days import fantasy_today

    today = today or fantasy_today()
    (read, free_agents, loaded), (protected, protections_read) = await asyncio.gather(
        _read(league_info, today), _protected(team_id))
    league = read.league
    final = lv.final_matchup(league.regular_season_matchups, league.playoff_teams, len(league.rosters))
    key = (window or TRADES_WINDOW) if first_matchup is None and last_matchup is None else None
    try:
        first, last = lv.window_range(key, first_matchup, last_matchup, current=league.current_matchup,
                                      regular=league.regular_season_matchups, final=final)
    except lv.WindowError as e:
        raise BadRequestError(e.code, e.message) from None
    try:
        lm.check_search(league, partner)
    except lm.MoveError as e:
        raise BadRequestError(e.code, e.message) from None
    # Rust prices the league from the engine and searches; when it can't, Rust searches Python's
    # prices, and Python searches when the service can't at all
    as_of = read.snapshot.as_of.isoformat() if read.snapshot else None
    result = await lps.rust_answer("league_trades", league, read.weeks, today, league_info,
                                   free_agents=tuple(free_agents), check=check_trades,
                                   context={"team_id": team_id}, window={"first": first, "last": last},
                                   search={"protected": sorted(protected), "partner": partner,
                                           "valued": optimizer_client.RUST_VALUED})
    engine = "engine"
    if result is not None:
        as_of = result.pop("engine")["as_of"]
        result.pop("ms", None)
    else:
        engine = "rust"
        result = await asyncio.to_thread(optimizer_client.answer_trades, league, read.weeks, today, free_agents,
                                         first, last, protected=protected, partner=partner,
                                         context={"league_id": league_info.league_id, "team_id": team_id})
    if result is None:
        engine = "python"
        try:
            result = await run_cpu("league_moves.trades", lm.find_trades, league, read.weeks, today, free_agents,
                                   first, last, protected=protected, partner=partner)
        except lm.MoveError as e:
            raise BadRequestError(e.code, e.message) from None

    mine = next(r for r in league.rosters if r.league_team_id == league.mine)
    kept_out = [p.name for p in mine.players if p.espn_id in protected]
    notes = _common_notes(read, result["from_day"],
                          [w for w in sorted(lp.incomplete_weeks(read.weeks))
                           if any(w in lp.matchup_weeks(league.periods, m) for m in range(first, last + 1))])
    moves = result["free_agent_moves"]
    if moves:
        week = sum(m["gain_week"] or 0.0 for m in moves)
        notes.append(f"Before any trade, your best free-agent move{'s' if len(moves) > 1 else ''}: "
                     f"{_pickups(moves)}, worth {week:+.1f} a week over the window by "
                     f"{'themselves' if len(moves) > 1 else 'itself'}. The trades count from there, so none "
                     "gets credit for a free agent you could add without it.")
    notes.append(f"Every trade listed gains both teams at least {lm.MIN_GAIN:g} point a week over the window, "
                 "each side valued as what its lineups gain after the free-agent moves it would gain from on "
                 "its own. A partner's moves drop only a player the free agent beats over the rest of the "
                 "season, and leave your free agents alone. A side the trade leaves a player over drops "
                 "its least worth over the rest of the season; one left a player short picks up the best free "
                 "agent neither side took.")
    if not result["days"]:
        notes.append("The window has no days left once the move counts, so no trade can gain in it.")
    if kept_out:
        notes.append(_sentence(f"Your protected players aren't offered: {_join(kept_out)}"))
    if not protections_read:
        notes.append("Your protected players couldn't be read just now, so any of your players may be "
                     "offered: pass over a trade that gives up one you keep.")
    if not result["complete"]:
        notes.append("The most promising two-for-one trades were valued in full and the rest only estimated, "
                     "so one further down the list could be missing.")
    if not loaded:
        notes.append("ESPN's free agent list didn't load, so no side picks anyone up.")
    log.info("league_trades_found", league_id=league_info.league_id, window=f"{first}-{last}",
             tried=result["tried"], valued=result["valued"], both_gain=result["both_gain"],
             pickups=len(result["free_agent_moves"]),
             complete=result["complete"], lineups=result["lineups_valued"], engine=engine)
    return {
        "league_name": (read.payload.get("settings") or {}).get("name"),
        "format": "points",
        "today": today.isoformat(),
        "projection_as_of": as_of,
        "from_day": result["from_day"],
        "window": {"key": key, "first_matchup": first, "last_matchup": last, "start": result["start"],
                   "end": result["end"], "days": result["days"],
                   "playoffs": last > league.regular_season_matchups},
        "trades": result["trades"],
        "free_agent_moves": result["free_agent_moves"],
        "partner_free_agent_moves": result["partner_free_agent_moves"],
        "tried": result["tried"],
        "valued": result["valued"],
        "both_gain": result["both_gain"],
        "complete": result["complete"],
        "min_gain_week": lm.MIN_GAIN,
        "protected": kept_out,
        "protections_read": protections_read,
        "notes": notes,
    }
