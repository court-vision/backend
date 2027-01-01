"""
Value over a window for one owned team's league (the Analysis desk plan, step 2):
every rostered player and the league's best free agents priced for a run of its
matchups (`services.numbers.league_values`).

The reads are the league projection's (`services.numbers.league_projection_service`): one ESPN
league read with every roster, the morning's live projection, the season calendar, and
today's games so far. Beside them, ESPN's free agents and waiver claims for the league,
most-owned first (the Week desk market's read), priced the same way: by the engine,
and one it doesn't carry counts for no games (no stored-stats value stands in since Rust
plan step 7e). Every player is valued under the league's own point weights, never the
team's display preview.

A free agent list that doesn't load prices the rosters alone, and says so. ESPN points
leagues only, as the league projection: the same 400 codes for anything else.

The features service prices the window (`league_projection_service.rust_answer`): every player's
nights from the pricing engine's newest state. When it can't, the desk shows the error.
"""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import date
from typing import TYPE_CHECKING, Any, Optional, Sequence

from typestry import features

from cv_core.db.models.nba.player_injuries import PlayerInjury
from cv_core.errors import BadRequestError, ProviderError, ServiceUnavailableError
from cv_core.logging import get_logger
from cv_core.sports import NBA, Sport
from db.base import run_db
from schemas.common import LeagueInfo
from services.nba.return_days import expected_back
from services.numbers import league_projection as lp
from services.numbers import league_projection_service as lps
from services.numbers import league_values as lv
from services.sports import BASKETBALL, SportFacts, facts_of

if TYPE_CHECKING:
    from services.leagues.league_reader import LeagueNow

log = get_logger("league_values")

# the free agents read and priced (they count in the ranks), and the most shown by default
FREE_AGENTS_READ = 150
FREE_AGENTS_SHOWN = 50


async def read_free_agents(league_info: LeagueInfo, count: int = FREE_AGENTS_READ, *,
                           league_now: Optional[LeagueNow] = None) -> Optional[list]:
    """ESPN's `count` most-owned free agents and waiver claims in the league (`league_now`'s, when
    it is given), or None when ESPN doesn't answer."""
    from services.leagues.espn_service import EspnService

    try:
        resp = await EspnService.get_free_agents(league_info.model_copy(update={"scoring_preview": None}), count,
                                                 league_now=league_now)
    except ProviderError as e:
        log.warning("league_values_free_agents_failed", league_id=league_info.league_id,
                    error_code=getattr(e, "error_code", None))
        return None
    return list(resp.data or [])


def value_free_agents(free_agents: list, snapshot, rostered: set[int], facts: SportFacts = BASKETBALL) -> list:
    """Each free agent ESPN listed (a rostered one left out) beside his ProjPlayer, built
    as `league_projection_service.value_players` builds a rostered player's. Sync: runs
    through run_db."""
    listed = [f for f in free_agents if f.player_id not in rostered]
    if not listed:
        return []
    nba_ids = facts.player_ids(sorted({f.player_id for f in listed}))
    live = snapshot.players if snapshot is not None else {}
    out = []
    for f in listed:
        slots = frozenset("UT" if s.startswith("UT") else s for s in f.valid_positions)
        team = f.team if f.team and f.team != "FA" else None
        nba = nba_ids.get(f.player_id)
        row = live.get(nba) if nba is not None else None
        if row is not None:
            p = lp.ProjPlayer(name=f.name, team=row.team or team, slots=slots, player_id=nba,
                              projected=True, espn_id=f.player_id)
        else:
            p = lp.ProjPlayer(name=f.name, team=team, slots=slots, player_id=nba,
                              projected=facts is not BASKETBALL, espn_id=f.player_id)
        out.append((f, p))
    return out


def expected_returns(hurt: set[int], facts: SportFacts = BASKETBALL) -> dict[int, str]:
    """NBA id -> the day he is expected back, of the hurt players somebody names one for. Sync: runs
    through run_db."""
    if facts is not BASKETBALL:
        return {}
    back = expected_back(r for r in PlayerInjury.get_injured_players() if r.player_id in hurt)
    return {pid: day.isoformat() for pid, day in back.items()}


def _row(p: lp.ProjPlayer, price: features.PlayerPrice, sport: Sport = NBA, **meta: Any) -> dict[str, Any]:
    return {
        "name": p.name, "player_id": p.player_id, "nba_team": p.team, "positions": lv.positions(p.slots, sport),
        "per_game": price["per_game"], "team_games": price["team_games"], "games": price["games"],
        "value": price["value"], "started": price["started"], "window_rank": price["window_rank"],
        "season_games": price["season_games"], "season_value": price["season_value"],
        "season_rank": price["season_rank"],
        "projected": p.projected, **meta,
    }


def _named(names: Sequence[str], shown: int = 3) -> str:
    if len(names) > shown:
        return ", ".join(names[:shown]) + f" and {len(names) - shown} more"
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def notes_for(window: features.PricedWindow, snapshot_as_of: Optional[date], unprojected: int,
              free_agents_read: Optional[int], mine: Optional[int], unplayed: Sequence[str] = (),
              sport: Sport = NBA) -> list[str]:
    """`unprojected` counts the players the engine doesn't price; `unplayed` names those
    who haven't played this season, counted for no games."""
    notes = []
    gaps = window["incomplete_weeks"]
    if gaps:
        weeks = " and ".join(str(w) for w in gaps)
        notes.append(f"The calendar is missing games in week{'s' if len(gaps) > 1 else ''} {weeks} that the {sport.league} "
                     "hasn't scheduled yet, so every player is undercounted there alike.")
    if snapshot_as_of is None:
        notes.append("No live projection this morning, so no player is priced.")
    elif unprojected:
        one = unprojected == 1
        notes.append(f"{unprojected} player{'' if one else 's'} had no live projection, so "
                     f"{'he counts' if one else 'they count'} for no games.")
    if unplayed:
        one = len(unplayed) == 1
        notes.append(f"{_named(unplayed)} {'hasn' if one else 'haven'}'t played this season, so "
                     f"{'he counts' if one else 'they count'} for no games.")
    if free_agents_read is None:
        notes.append("ESPN's free agent list didn't load, so only rostered players are priced and ranked.")
    if mine is None:
        notes.append("Court Vision could not tell which team in this league is yours.")
    return notes


async def league_values(league_info: LeagueInfo, *, window: Optional[str] = None,
                        first_matchup: Optional[int] = None, last_matchup: Optional[int] = None,
                        free_agents: int = FREE_AGENTS_SHOWN, today: Optional[date] = None,
                        league_now: Optional[LeagueNow] = None) -> dict[str, Any]:
    """The league's players priced over a window for one of the user's ESPN teams (see the
    module docstring)."""
    from services.leagues.espn_service import EspnService

    lps.ensure_espn(league_info)
    facts = facts_of(league_info)
    payload, listed = await asyncio.gather(lps.read_points_league(league_info, league_now=league_now),
                                           read_free_agents(league_info, league_now=league_now))
    today = today or facts.today()

    me = EspnService.resolve_team(league_info, payload.get("teams") or [])
    mine = lps._int(me.get("id")) if me else None
    sched = ((payload.get("settings") or {}).get("scheduleSettings") or {})
    current = lps._int((payload.get("status") or {}).get("currentMatchupPeriod")) or 1
    regular = lps._int(sched.get("matchupPeriodCount")) or current
    playoff_teams = lps._int(sched.get("playoffTeamCount")) or 0
    _standings, _pairings, entries = lps.parse_inputs(payload, mine, facts)
    final = lv.final_matchup(regular, playoff_teams, len(entries))
    try:
        first, last = lv.window_range(window, first_matchup, last_matchup, current=current, regular=regular,
                                      final=final)
    except lv.WindowError as e:
        raise BadRequestError(e.code, e.message) from None
    key = (window or lv.DEFAULT_WINDOW) if first_matchup is None and last_matchup is None else None

    rosters, snapshot = await run_db("league_values.rosters", lps.value_players, entries, today, facts)
    rostered = {e.player_id for _, _, es in entries for e in es}
    pool = await run_db("league_values.free_agents", value_free_agents, listed or [], snapshot, rostered, facts)
    weeks = await run_db("league_values.calendar", lps.dated_calendar, facts)
    if weeks is None:
        raise ServiceUnavailableError("LEAGUE_PROJECTION_NO_CALENDAR",
                                      "The season calendar isn't loaded, so the league can't be priced")
    league = lp.League(
        rosters=rosters, standings=(), schedule=(), periods=lps.matchup_periods(payload),
        current_matchup=current, regular_season_matchups=regular, playoff_teams=playoff_teams,
        roster_slots=lps.roster_slots(payload, facts.sport), mine=mine,
        today_left=await lps.games_left_today(today, facts=facts),
    )
    # Rust prices the league from the engine
    request = await lps.league_request(league, weeks, today, league_info, free_agents=[p for _, p in pool])
    result = await lps.rust_answer(
        features.LEAGUE_VALUES, {"league": request, "window": {"key": key, "first": first, "last": last}}, league_info,
        check=lambda answer: check_values(answer, rosters, len(pool)))
    as_of = result["engine"]["as_of"]
    rosters, pool = as_priced(result, rosters, pool)
    hurt = {p.player_id for (_, _, es), roster in zip(entries, rosters) for e, p in zip(es, roster.players)
            if e.injury_status != "ACTIVE" and p.player_id is not None}
    back = await run_db("league_values.returns", expected_returns, hurt, facts) if hurt else {}

    players = []
    for (tid, team_name, es), roster, prices in zip(entries, rosters, result["rostered"]):
        for e, p, price in zip(es, roster.players, prices):
            players.append(_row(p, price, facts.sport, espn_id=e.player_id, league_team_id=tid, team_name=team_name,
                                mine=tid == mine, slot=p.slot, availability=None,
                                injury_status=e.injury_status if e.injury_status != "ACTIVE" else None,
                                expected_return=back.get(p.player_id) if p.player_id is not None else None))
    free = [_row(p, price, facts.sport, espn_id=f.player_id, league_team_id=None, team_name=None, mine=False, slot=None,
                 availability=f.acquisition_status, injury_status=f.injury_status)
            for (f, p), price in zip(pool, result["free_agents"])]
    free.sort(key=lambda r: (r["window_rank"], r["season_rank"], r["name"]))
    players.extend(free[:max(free_agents, 0)])
    players.sort(key=lambda r: (r["window_rank"], r["season_rank"], r["name"]))

    priced = [p for r in rosters for p in r.players] + [p for _, p in pool]
    unplayed = [p.name for p in priced if p.unplayed]
    unprojected = sum(1 for p in priced if not p.projected and not p.unplayed)
    log.info("league_values_built", league_id=league_info.league_id, window=f"{first}-{last}",
             rostered=sum(len(r.players) for r in rosters), free_agents=len(pool), live_as_of=as_of,
             today_read_live=league.today_left is not None)
    return {
        "league_name": (payload.get("settings") or {}).get("name"),
        "format": "points",
        "today": today.isoformat(),
        "projection_as_of": as_of,
        "current_matchup": current,
        "regular_season_matchups": regular,
        "final_matchup": result["final_matchup"],
        "season_end": result["season_end"],
        "window": result["window"],
        "players": players,
        "free_agents_read": len(pool) if listed is not None else None,
        "ranked_players": len(result["free_agents"]) + sum(len(r.players) for r in rosters),
        "starters": result["starters"],
        "tiers": result["tiers"],
        "lineup_tiers": result["lineup_tiers"],
        "edge": result["edge"],
        "tracks": result["tracks"],
        "notes": notes_for(result["window"], date.fromisoformat(as_of), unprojected,
                           len(pool) if listed is not None else None, mine, unplayed, facts.sport),
    }


def check_values(answer: features.LeagueValues, rosters: Sequence[lp.Roster], free_agents: int) -> None:
    """ValueError unless the answer prices the league that was sent: a list of prices per roster and
    one per free agent, a price for each player. The prices name nobody, so the counts are all there
    is to tell another league's by."""
    if len(answer["rostered"]) != len(rosters) or len(answer["free_agents"]) != free_agents:
        raise ValueError("the service priced another league")
    for roster, prices in zip(rosters, answer["rostered"]):
        if len(prices) != len(roster.players):
            raise ValueError(f"{len(prices)} prices for {len(roster.players)} players")


def as_priced(answer: features.LeagueValues, rosters: Sequence[lp.Roster], pool: Sequence[tuple]
              ) -> tuple[tuple[lp.Roster, ...], list[tuple]]:
    """The rosters and the free agents as the service priced them: projected, unplayed and NBA team
    as the engine has them."""
    def priced(p: lp.ProjPlayer, price: features.PlayerPrice) -> lp.ProjPlayer:
        return dataclasses.replace(p, projected=price["projected"], unplayed=price["unplayed"],
                                   team=price["team"] or p.team)

    return (tuple(dataclasses.replace(r, players=tuple(priced(p, price) for p, price in zip(r.players, prices)))
                  for r, prices in zip(rosters, answer["rostered"])),
            [(f, priced(p, price)) for (f, p), price in zip(pool, answer["free_agents"])])
