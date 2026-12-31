"""
League projections for one owned team (the Analysis desk plan, step 1): one ESPN
league read with every roster, the morning's live projection, the season calendar,
then the features service's league projection, priced by the pricing engine there
(`rust_answer`, `services.numbers.fantasy_client`). When the service can't answer, the desk shows
the error (`fantasy_client.unavailable`).

The read is the same one Dime's get_league makes with all rosters, and comes from our own
copy of the league when the caller has it (services/leagues/league_reader.py). Each rostered
player is priced by the engine under the league's own point weights: his line per game
and his chance to play each game. One it doesn't carry (not on an NBA roster, no
preseason projection) counts for no games, with no stored-stats value standing in (Rust
plan step 7e), and he is counted in `players_unprojected`.

The current matchup starts from the live score when today's games can be read
(`GamesService`, the same live overlay the schedule shows): ESPN's settled score
(`totalPoints`, through yesterday) plus tonight's points so far off our own box scores
under the league's weights, the players in a starting slot whose game has started
(`tonight_scored`, as the Week desk's live score counts them). Each NBA team whose game
has started goes to the projection with the share of it still to play (`today_left`),
so tonight counts once. ESPN's own `totalPointsLive` isn't in this read. A started game
whose box scores are missing or behind (`read_live`) reads whole, as if not started.
Without today's games it starts from the settled score and projects today whole.

ESPN points leagues only for now: a category league needs per-category projections
(the plan's step 6), and Yahoo has no standings read yet. Neither is an error of the
server, so both answer 400 with a code the desk can show.
"""

from __future__ import annotations

import asyncio
import re
import zlib
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping, Optional, Sequence

import pytz
from typestry import Route, features

from cv_core.nba_calendar import EASTERN
from cv_core.errors import BadRequestError, ProviderError, ServiceUnavailableError
from cv_core.logging import get_logger
from core.settings import settings
from db.base import run_db
from schemas.common import FantasyProvider, LeagueInfo
from services.numbers import fantasy_client, live_projection
from services.leagues import league_overview
from services.numbers import league_projection as lp
from services.leagues.league_overview import _int
from services.scoring.fantasy_weeks import NON_STARTING_SLOTS, week_from_calendar
from services.sports import BASKETBALL, SportFacts, facts_of
from cv_core.espn_vocab import POSITION_MAP
from cv_core.sports import NBA, Sport

if TYPE_CHECKING:
    from services.leagues.league_reader import LeagueNow

log = get_logger("league_projection")

REGULATION_SECONDS = 48 * 60
QUARTER_SECONDS = 12 * 60
# a game under way with no clock to read is guessed from its tip at this length
GAME_LENGTH = timedelta(hours=2, minutes=15)
# box scores of a game under way older than this are behind (the live pipeline writes every few seconds)
BOX_SCORE_FRESH = timedelta(minutes=10)
_CLOCK = re.compile(r"^PT(\d+)M(\d+(?:\.\d+)?)S$")


class LeagueProjectionUnavailable(BadRequestError):
    """The league can't be projected yet (not ESPN, not points)."""


def roster_slots(payload: Mapping[str, Any], sport: Sport = NBA) -> dict[str, int]:
    """The league's lineup slots by ESPN name, bench and IR included."""
    counts = (((payload.get("settings") or {}).get("rosterSettings") or {}).get("lineupSlotCounts") or {})
    out: dict[str, int] = {}
    for slot_id, count in counts.items():
        name = sport.slot_names.get(sid) if (sid := _int(slot_id)) is not None else None
        n = _int(count) or 0
        if name and n > 0:
            out[name] = out.get(name, 0) + n
    return out


def matchup_periods(payload: Mapping[str, Any]) -> dict[int, tuple[int, ...]]:
    raw = (((payload.get("settings") or {}).get("scheduleSettings") or {}).get("matchupPeriods") or {})
    out: dict[int, tuple[int, ...]] = {}
    for k, v in raw.items():
        m = _int(k)
        if m is None or not isinstance(v, (list, tuple)):
            continue
        weeks = tuple(w for w in (_int(x) for x in v) if w is not None)
        if weeks:
            out[m] = weeks
    return out


def dated_calendar(facts: SportFacts = BASKETBALL) -> Optional[tuple[lp.DatedWeek, ...]]:
    """The season's calendar weeks with their first day; None when the season has no
    calendar file (which is not a season with no games left)."""
    try:
        return tuple(
            lp.DatedWeek.of(w["start_date"], week_from_calendar(w["matchup_number"], w["game_span"], w["games"]))
            for w in facts.weeks()
        )
    except FileNotFoundError:
        return None


def settled_scores(payload: Mapping[str, Any], facts: SportFacts = BASKETBALL) -> dict[int, float]:
    """Each team's current-matchup score before the lineup day under way: as ESPN settled it overnight
    (`totalPoints`, through yesterday), or as its scores by scoring period say (`facts.settled`).
    Tonight's points come from our box scores (`tonight_scored`), or those too (`facts.scored`)."""
    status = payload.get("status") or {}
    current, period = _int(status.get("currentMatchupPeriod")), _int(status.get("latestScoringPeriod"))
    out: dict[int, float] = {}
    for m in payload.get("schedule") or []:
        if current is None or _int(m.get("matchupPeriodId")) != current:
            continue
        for side in (m.get("home") or {}, m.get("away") or {}):
            tid, points = _int(side.get("teamId")), facts.settled(side, period)
            if points is None:
                points = side.get("totalPoints")
            if tid is not None and isinstance(points, (int, float)):
                out[tid] = round(float(points), facts.score_decimals)
    return out


def tonight_scored(rosters: list, league_info: LeagueInfo, today: date,
                   started: frozenset[str]) -> dict[int, float]:
    """Each league team's points tonight so far, off our live box scores under the
    league's weights: its players in a starting slot whose game is read live (`started`,
    NBA teams with fresh box scores, `games_left_today`), as the Week desk's live score
    counts them (`MatchupService.get_live_matchup_by_team_id`). Sync: runs through run_db."""
    from cv_core.db.models.nba.live_player_stats import LivePlayerStats
    from services.leagues.matchup_days import score_stat_row
    from services.scoring.player_value_service import PlayerValueService

    espn_ids = sorted({e.player_id for _, _, entries in rosters for e in entries})
    if not espn_ids:
        return {tid: 0.0 for tid, _, _ in rosters}
    rows = {r.player.espn_id: r for r in LivePlayerStats.get_live_stats_by_espn_ids(espn_ids, today)}
    scoring = PlayerValueService.scoring_for(league_info.model_copy(update={"scoring_preview": None}))
    out: dict[int, float] = {}
    for tid, _name, entries in rosters:
        total = 0.0
        for e in entries:
            row = rows.get(e.player_id)
            if e.pro_team not in started or row is None or (row.game_status or 1) < 2:
                continue
            if POSITION_MAP.get(e.lineup_slot_id) in NON_STARTING_SLOTS:
                continue
            total += score_stat_row(row, scoring)
        out[tid] = round(total, 1)
    return out


def scored_there(payload: Mapping[str, Any], facts: SportFacts) -> dict[int, float]:
    """`tonight_scored` in a sport whose live scores ESPN sends with the league: each team's points in the
    lineup day under way."""
    status = payload.get("status") or {}
    current, period = _int(status.get("currentMatchupPeriod")), _int(status.get("latestScoringPeriod"))
    out: dict[int, float] = {}
    for m in payload.get("schedule") or []:
        if current is not None and _int(m.get("matchupPeriodId")) == current:
            for side in (m.get("home") or {}, m.get("away") or {}):
                tid = _int(side.get("teamId"))
                if tid is not None:
                    out[tid] = facts.scored(side, period) or 0.0
    return out


def with_live_scores(pairings: list, live: Mapping[int, float], current: int) -> Optional[list]:
    """The pairings with the current matchup's live scores; None unless every side has one,
    so no team is read live while another is read settled."""
    out = []
    for p in pairings:
        if p.matchup == current:
            home, away = live.get(p.home), live.get(p.away) if p.away is not None else None
            if home is None or (p.away is not None and away is None):
                return None
            p = lp.Pairing(matchup=p.matchup, home=p.home, away=p.away, home_score=home,
                           away_score=away, winner=p.winner)
        out.append(p)
    return out


def game_left(status: Optional[str], period: Optional[int], clock: Optional[str],
              tip: Optional[datetime], now: datetime) -> Optional[float]:
    """The share of a game still to play: 1 before the tip, 0 once final, and under way
    the regulation time left on its period and clock (overtime counts as almost none).
    A game the live read hasn't caught up with is guessed from its tip time, so one long
    over never counts again. None when nothing tells: not final, not under way, and no
    tip time (the schedule file's games, which a live score can't be read beside)."""
    if status == "final":
        return 0.0
    if status == "in_progress":
        match = _CLOCK.match(clock) if isinstance(clock, str) else None
        if period and match:
            seconds = max(0, 4 - int(period)) * QUARTER_SECONDS + int(match[1]) * 60 + float(match[2])
            return min(max(seconds / REGULATION_SECONDS, 0.0), 1.0)
    if tip is None:
        return 0.5 if status == "in_progress" else None
    if tip > now:
        return 1.0 if status != "in_progress" else 0.5
    return min(max(1.0 - (now - tip) / GAME_LENGTH, 0.0), 1.0)


def today_left(games: Iterable[Any], now: datetime) -> Optional[dict[str, float]]:
    """Each NBA team whose game today has started -> the share of it still to play
    (`game_left`; 1 at the opening tip), off the day's games as
    `GamesService.get_games_on_date` reads them (ET tip times). A team still to tip is
    left out. None when any game's state can't be told, so the live score is never read
    beside a guess that could count tonight twice."""
    out: dict[str, float] = {}
    for g in games:
        tip = None
        if g.start_time_et:
            try:
                day = date.fromisoformat(g.game_date)
                hour, minute = (int(x) for x in g.start_time_et.split(":")[:2])
                tip = EASTERN.localize(datetime(day.year, day.month, day.day, hour, minute))
            except ValueError:
                tip = None
        share = game_left(g.status, g.period, g.game_clock, tip, now)
        if share is None:
            return None
        if g.status not in ("in_progress", "final") and (tip is None or tip > now):
            continue                        # still to tip: its players can still be moved
        for team in (g.home_team, g.away_team):
            if team:
                out[team] = min(out.get(team, 1.0), share)
    return out


def fresh_game_ids(rows: Iterable[Any], now_utc: datetime) -> set[str]:
    """The games whose box scores can be read live: final, or under way and written in the
    last `BOX_SCORE_FRESH` (rows: game_id, its highest status, its newest write, UTC)."""
    return {r.game_id for r in rows
            if (r.status or 1) >= 3 or (r.updated is not None and now_utc - r.updated <= BOX_SCORE_FRESH)}


def fresh_games(today: date, now_utc: datetime) -> set[str]:
    """`fresh_game_ids` off the live pipeline's box scores for the day. Sync: runs through run_db."""
    from peewee import fn
    from cv_core.db.models.nba.live_player_stats import LivePlayerStats as L

    rows = (L.select(L.game_id, fn.MAX(L.game_status).alias("status"), fn.MAX(L.last_updated).alias("updated"))
            .where(L.game_date == today).group_by(L.game_id))
    return fresh_game_ids(rows, now_utc)


def read_live(left: Mapping[str, float], games: Iterable[Any], fresh: set[str]) -> dict[str, float]:
    """`left` kept to the teams whose game has fresh box scores. A started game without
    them (the live pipeline stopped, or hasn't reached it) reads whole, as if not started:
    its points aren't counted and its players are projected for all of it."""
    live_teams = {t for g in games if g.game_id in fresh for t in (g.home_team, g.away_team) if t}
    return {t: v for t, v in left.items() if t in live_teams}


async def games_left_today(today: date, now: Optional[datetime] = None, *,
                           facts: SportFacts = BASKETBALL) -> Optional[dict[str, float]]:
    """`today_left` for the fantasy day, kept to the games with fresh box scores
    (`read_live`); None when the day's games can't be read. Another sport answers it itself."""
    if facts is not BASKETBALL:
        return await run_db("league_projection.games_left", facts.shares_left, today)
    from schemas.common import ApiStatus
    from services.nba.games_service import GamesService

    resp = await GamesService.get_games_on_date(today)
    if resp.status != ApiStatus.SUCCESS or resp.data is None:
        log.warning("league_projection_no_games_today", day=today.isoformat())
        return None
    now = now or datetime.now(EASTERN)
    left = today_left(resp.data.games, now.astimezone(EASTERN))
    if left is None:
        log.warning("league_projection_games_state_unknown", day=today.isoformat())
        return None
    if not left:
        return left
    fresh = await run_db("league_projection.box_scores", fresh_games, today,
                         now.astimezone(pytz.utc).replace(tzinfo=None))
    kept = read_live(left, resp.data.games, fresh)
    if len(kept) < len(left):
        log.warning("league_projection_box_scores_behind", day=today.isoformat(),
                    teams=sorted(set(left) - set(kept)))
    return kept


def parse_inputs(payload: Mapping[str, Any], mine: Optional[int],
                 facts: SportFacts = BASKETBALL) -> tuple[list, list, list]:
    """(standings, pairings, rosters as (league team id, name, entries)) off one league read."""
    from services.leagues.lineup_read_service import parse_espn_lineup

    rows = league_overview.standings(payload, mine, categories=False)
    current = _int((payload.get("status") or {}).get("currentMatchupPeriod"))
    settled = settled_scores(payload, facts)
    standings = [lp.Standing(
        league_team_id=r["league_team_id"], team_name=r["team_name"], rank=r["rank"],
        wins=r["wins"], losses=r["losses"], ties=r["ties"],
        points_for=r.get("points_for") or 0.0, points_against=r.get("points_against") or 0.0,
    ) for r in rows]
    pairings = []
    for g in league_overview.matchups(payload, categories=False):
        if g.home is None:
            continue
        home, away = g.home_score, g.away_score
        if g.matchup == current:
            # the settled score: `with_live_scores` adds tonight's beside today's games
            home, away = settled.get(g.home), settled.get(g.away) if g.away is not None else None
        pairings.append(lp.Pairing(matchup=g.matchup, home=g.home, away=g.away, home_score=home,
                                   away_score=away, winner=g.winner))
    rosters = []
    for r in rows:
        parsed = parse_espn_lineup(dict(payload), team_name="", espn_team_id=r["league_team_id"], sport=facts.sport)
        rosters.append((r["league_team_id"], r["team_name"], parsed.entries))
    return standings, pairings, rosters


def value_players(rosters: list, today: date, facts: SportFacts = BASKETBALL):
    """Every rostered player as a ProjPlayer: one the morning's snapshot doesn't carry plays no
    games (the engine prices whom it carries now, `projected` is the snapshot's word; the snapshot is
    basketball's, and in another sport the engine has the only word). Sync: runs through run_db."""
    espn_ids = sorted({e.player_id for _, _, entries in rosters for e in entries})
    nba_ids = facts.player_ids(espn_ids)
    names = facts.sport.slot_names
    snapshot = live_projection.load(settings.nba_season, today) if facts is BASKETBALL else None
    live = snapshot.players if snapshot is not None else {}

    out = []
    for tid, name, entries in rosters:
        players = []
        for e in entries:
            slots = frozenset(names[s] for s in e.eligible_slot_ids if names.get(s))
            nba = nba_ids.get(e.player_id)
            row = live.get(nba) if nba is not None else None
            espn_team = e.pro_team if e.pro_team and e.pro_team != "FA" else None
            slot = names.get(e.lineup_slot_id)
            if row is not None:
                players.append(lp.ProjPlayer(
                    name=e.name, team=row.team or espn_team, slots=slots, player_id=nba,
                    projected=True, slot=slot, espn_id=e.player_id,
                ))
            else:
                players.append(lp.ProjPlayer(
                    name=e.name, team=espn_team, slots=slots, player_id=nba,
                    projected=facts is not BASKETBALL, slot=slot, espn_id=e.player_id,
                ))
        out.append(lp.Roster(league_team_id=tid, team_name=name, players=tuple(players)))
    return tuple(out), snapshot


def notes_for(result: features.LeagueProjection, snapshot_as_of: Optional[date], mine: Optional[int],
              divisions: int = 1, tiebreaker: Optional[str] = None, sport: Sport = NBA) -> list[str]:
    notes = []
    gaps = [w for w in result["incomplete_weeks"]
            if any(w in m["weeks"] and m["status"] != "final" for m in result["matchups"])]
    if gaps:
        weeks = " and ".join(str(w) for w in gaps) if len(gaps) <= 2 else ", ".join(str(w) for w in gaps)
        notes.append(f"The calendar is missing games in week{'s' if len(gaps) > 1 else ''} {weeks} that the {sport.league} "
                     "hasn't scheduled yet, so every roster is undercounted there; the weekly averages leave "
                     "them out.")
    if snapshot_as_of is None:
        notes.append("No live projection this morning, so no player is priced.")
    unprojected = sum(len(t["players_unprojected"]) for t in result["teams"])
    if snapshot_as_of is not None and unprojected:
        one = unprojected == 1
        notes.append(f"{unprojected} rostered player{'' if one else 's'} had no live projection, so "
                     f"{'he counts' if one else 'they count'} for no games.")
    if mine is None:
        notes.append("Court Vision could not tell which team in this league is yours.")
    if tiebreaker == "head_to_head" and not result["in_playoffs"]:
        notes.append("This league breaks tied records head to head; the odds break them by points for.")
    if divisions > 1:
        notes.append(f"This league has {divisions} divisions, and the odds treat it as one table, so a division "
                     "winner's place in the playoffs isn't modeled.")
    if result["in_playoffs"]:
        notes.append("The playoffs have started: odds are no longer simulated.")
    return notes


def ensure_espn(league_info: LeagueInfo) -> None:
    if league_info.provider != FantasyProvider.ESPN:
        raise LeagueProjectionUnavailable(
            "LEAGUE_PROJECTION_ESPN_ONLY", "League projections are for ESPN leagues for now")


async def read_points_league(league_info: LeagueInfo, *, league_now: Optional[LeagueNow] = None) -> dict[str, Any]:
    """The league read with every roster, for an ESPN points league; any other league is
    refused with the code the desk shows. With `league_now` it is our own copy's (services/leagues/league_reader.py)."""
    from services.leagues.espn_service import EspnService

    ensure_espn(league_info)
    payload = league_now.payload if league_now is not None else await EspnService.fetch_league(
        league_info, [*league_overview.LEAGUE_VIEWS, league_overview.ROSTER_VIEW, *facts_of(league_info).score_views])
    if league_overview.league_format(payload) != "points":
        raise LeagueProjectionUnavailable(
            "LEAGUE_PROJECTION_POINTS_ONLY", "League projections are for points leagues for now; "
                                             "category leagues come later")
    return payload


@dataclass(frozen=True)
class LeagueRead:
    """One read of an ESPN points league, ready to project: the league as `project` takes it,
    the calendar, the morning's snapshot, ESPN's roster entries (in the rosters' order), the
    seed of the day's runs and the payload the rest comes from."""

    payload: Mapping[str, Any]
    league: lp.League
    weeks: Sequence[lp.DatedWeek]
    snapshot: Any
    entries: list
    seed: int
    today: date
    tiebreaker: Optional[str]
    divisions: int
    facts: SportFacts = BASKETBALL


async def read_league(league_info: LeagueInfo, today: date, *,
                      payload: Optional[Mapping[str, Any]] = None) -> LeagueRead:
    """The league read and valued for `project` (see the module docstring); `payload` is a
    read already made with `read_points_league`."""
    from services.leagues.espn_service import EspnService

    facts = facts_of(league_info)
    payload = payload if payload is not None else await read_points_league(league_info)
    me = EspnService.resolve_team(league_info, payload.get("teams") or [])
    mine = _int(me.get("id")) if me else None
    sched = ((payload.get("settings") or {}).get("scheduleSettings") or {})
    status = payload.get("status") or {}
    current = _int(status.get("currentMatchupPeriod")) or 1
    regular = _int(sched.get("matchupPeriodCount")) or current
    playoff_teams = _int(sched.get("playoffTeamCount")) or 0

    rule = sched.get("playoffSeedingRule")
    tiebreaker = league_overview.TIEBREAKERS.get(str(rule), str(rule).lower()) if rule else None
    standings, pairings, entries = parse_inputs(payload, mine, facts)
    if any(p.matchup == current and (p.home_score is None or (p.away is not None and p.away_score is None))
           for p in pairings):
        # a side without its score so far would skew the matchup and the odds, so no projection
        raise ProviderError("espn", "ESPN didn't send this matchup's scores so far; try again in a minute",
                            error_code="LEAGUE_PROJECTION_NO_SETTLED_SCORE")
    rosters, snapshot = await run_db("league_projection.values", value_players, entries, today, facts)
    weeks = await run_db("league_projection.calendar", dated_calendar, facts)
    if weeks is None:
        raise ServiceUnavailableError("LEAGUE_PROJECTION_NO_CALENDAR",
                                      "The season calendar isn't loaded, so the league can't be projected")
    # tonight's points as scored, and today only what's left of each game; else the settled
    # score with today whole
    left = await games_left_today(today, facts=facts)
    tonight = None
    if left is not None and facts is not BASKETBALL:
        tonight = scored_there(payload, facts)
    elif left is not None:
        tonight = await run_db("league_projection.tonight", tonight_scored, entries, league_info, today,
                               frozenset(left)) if left else {}
    live = None
    if tonight is not None:
        settled = {s: v for p in pairings if p.matchup == current
                   for s, v in ((p.home, p.home_score), (p.away, p.away_score)) if s is not None}
        live = with_live_scores(pairings, {t: round(v + tonight.get(t, 0.0), facts.score_decimals)
                                           for t, v in settled.items() if v is not None}, current)
    if live is not None:
        pairings = live
    else:
        left = None
    league = lp.League(
        rosters=rosters, standings=tuple(standings), schedule=tuple(pairings),
        periods=matchup_periods(payload), current_matchup=current, regular_season_matchups=regular,
        playoff_teams=playoff_teams, roster_slots=roster_slots(payload, facts.sport),
        mine=mine, reseed=bool(sched.get("playoffReseed")), today_left=left,
    )
    # the same runs for the same league on the same day, so a reload doesn't move the odds
    seed = zlib.crc32(f"{league_info.league_id}:{league_info.year}:{today.isoformat()}".encode())
    return LeagueRead(payload=payload, league=league, weeks=weeks, snapshot=snapshot, entries=entries, seed=seed,
                      today=today, tiebreaker=tiebreaker, divisions=len(sched.get("divisions") or []) or 1, facts=facts)


async def league_projection(league_info: LeagueInfo, *, today: Optional[date] = None,
                            runs: int = lp.SIMULATIONS, league_now: Optional[LeagueNow] = None) -> dict[str, Any]:
    """The league projected for one of the user's ESPN teams (see the module docstring)."""
    payload = await read_points_league(league_info, league_now=league_now)
    today = today or facts_of(league_info).today()
    read = await read_league(league_info, today, payload=payload)
    league, rosters = read.league, read.league.rosters
    left, mine, tiebreaker = league.today_left, league.mine, read.tiebreaker
    playoff_teams = league.playoff_teams
    # Rust prices the league from the engine
    result = await rust_answer(features.LEAGUE_PROJECTION,
                               await league_request(league, read.weeks, today, league_info, seed=read.seed, runs=runs),
                               league_info)
    as_of = result["engine"]["as_of"]

    log.info("league_projection_built", league_id=league_info.league_id, teams=len(rosters),
             runs=result["simulations"], live_as_of=as_of, live_score=left is not None)
    return {
        "league_name": (payload.get("settings") or {}).get("name"),
        "format": "points",
        "today": today.isoformat(),
        "projection_as_of": as_of,
        "teams_count": len(rosters),
        "playoff_teams": playoff_teams,
        "seed_tiebreaker": tiebreaker,
        "lineup_slots": {k: v for k, v in league.roster_slots.items() if k not in ("BE", "IR")},
        **shown(result),
        "notes": notes_for(result, date.fromisoformat(as_of), mine,
                           divisions=read.divisions, tiebreaker=tiebreaker, sport=read.facts.sport),
    }


async def league_request(league: lp.League, weeks: Sequence[lp.DatedWeek], today: date, league_info: LeagueInfo, *,
                         seed: int = 0, runs: int = lp.SIMULATIONS,
                         free_agents: Sequence[lp.ProjPlayer] = ()) -> features.LeagueRequest:
    """The league as the features service takes it, under its own weights (`fantasy_client.league_request`)."""
    weights = await run_db("league_projection.weights", fantasy_client.league_weights, league_info)
    paid = None if facts_of(league_info) is BASKETBALL else await run_db(
        "league_projection.paid", fantasy_client.league_paid, league_info)
    return fantasy_client.league_request(league, weeks, today, weights, seed=seed, runs=runs,
                                         free_agents=free_agents, paid=paid)


async def rust_answer[Takes, Answers](route: Route[Takes, Answers], body: Takes, league_info: LeagueInfo, *,
                                      check: Optional[Callable[[Answers], object]] = None,
                                      context: Optional[Mapping[str, Any]] = None) -> Answers:
    """The league math from the features service (`services.numbers.fantasy_client`); raises
    `fantasy_client.unavailable()` when it can't answer. `body` is the league (`league_request`), or
    the league beside what is asked of it: a values window, a move, a trade search, a line. `check`
    reads the answer before it is used (`fantasy_client.answer`)."""
    ctx = {"league_id": league_info.league_id, **(context or {})}
    return await asyncio.to_thread(fantasy_client.answer, route, body, ctx, check=check)


def shown(answer: Mapping[str, Any]) -> dict[str, Any]:
    """The answer's own fields for the desk, which already has the engine's day (`projection_as_of`)
    and no use for how long the service took."""
    return {k: v for k, v in answer.items() if k not in ("engine", "ms")}
