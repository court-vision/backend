"""
A team's matchup week, worked out on the features service ("Facts in Python, processing in Rust";
the terminal's step 2a): the Week desk's week math, read once for the desk, the terminal and the
`cv` command line.

    POST /teams/{team_id}/week      -> week(team, ask)            the week's players and games
                                                                  (`source`) and every day's
                                                                  lineup, cells and totals (`grid`)
    GET  /terminal/{team_id}/week   -> terminal_week(team, tz)    the terminal's layout of it
                                                                  (`market`: with the week's free
                                                                  agents among its players)

The backend reads the facts (`read_facts`) as the Week desk reads them and the service works out
the rest (`typestry.features.TEAM_WEEK`); nothing is worked out here:

- an ESPN team's league from our own copy of it, read once (services/leagues/league_reader.py), and the
  matchup and the boards below are drawn from that. ESPN is read for them, as every other provider is,
  when the copy can't say how the league is now (for a few seconds after a move sent from here it is
  never asked), and for a later day it can't tell;
- the matchup, from the provider once: the week's days (`MatchupService.weekly_of`) and tonight's
  box scores laid over it (`get_live_matchup_by_team_id`, handed that read through
  services/leagues/matchup_hold.py). When the live overlay fails, the matchup read stands in for it, as
  the desk's /matchups/current read does;
- ESPN's board for today and for each later day of the week ESPN will answer for, up to the
  season's last day; other providers have no boards. A board that
  can't be read is missing, as on the desk;
- the players' prices ride on the matchup. A read without them (the features service didn't answer
  in time) would show every projection as 0 and fill a later day's lineup by it, so it is no week:
  `read_facts` and `with_live` raise 503 WEEK_UNAVAILABLE and a desk keeps the one it has;
- our verdicts on both rosters over the days left (at most MAX_DAYS
  dates and MAX_PLAYERS players). Verdicts that can't be read leave ESPN's statuses standing.

A later week of the season (`read_ahead`, ESPN teams) is the same facts for that matchup: its
opponent, both rosters as they are now, and ESPN's board for each of its days. It has no today and no
box scores. A player listed out tonight isn't out weeks from now for that: where we hold no verdict of
our own on a day, he is day-to-day once ESPN's injury list has him back, and questionable when it has
no day for that (`availability_service.returns`).

The facts go to the service apart from the ask (`typestry.features.WeekRequest`), so a caller that
holds them can ask again with new what-ifs. A team with no matchup now (a bye, the offseason)
answers SUCCESS with no data, as /matchups/week does.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, timedelta
from functools import partial
from typing import Any, Mapping, Optional, Sequence, TypedDict, Union, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from typestry import features

from services.leagues.owned_teams import OwnedTeamContext, load_owned_league_info
from cv_core.errors import BadRequestError, ServiceUnavailableError
from cv_core.logging import get_logger
from schemas.common import ApiStatus, FantasyProvider, LeagueInfo
from schemas.lineup_editor import LineupState
from schemas.matchup import LiveMatchupData, MatchupData
from schemas.team_week import TeamWeekData, TeamWeekResp, TerminalWeekResp, WeekAsk
from services.numbers import fantasy_client
from services.leagues import league_reader, matchup_hold
from services.nba.availability_service import MAX_DAYS, MAX_PLAYERS, AvailabilityService
from services.numbers.fantasy_client import dumped
from services.leagues.league_reader import LeagueNow
from services.moves.lineup_editor_service import LineupEditorService
from services.leagues.lineup_planner import OUT_STATUSES
from services.desks.matchup_service import MatchupService
from services.scoring.resolver import resolve_scoring
from services.sports import SportFacts, facts_for, facts_of

log = get_logger("team_week")

UNAVAILABLE = "WEEK_UNAVAILABLE"


@dataclass(frozen=True)
class Facts:
    """One read of a team's week. `body` is what the service reads as `facts` (`facts_in`), as our own
    models' JSON; None when the team has no week now, with `status` and `message` saying why. `unread`:
    ESPN wouldn't give today's board, so the days are the matchup's alone."""
    body: Optional[dict[str, Any]]
    status: ApiStatus
    message: str
    team_name: str
    unread: bool = False


def facts_in(body: Mapping[str, Any]) -> features.WeekFacts:
    """A week's facts (`Facts.body`) as the service's contract names them. They are our own matchup,
    boards and verdicts as the desk's reads answer them, with fields the contract doesn't have and
    the backend keeps for itself (`acquisitions`, `live_age_ms`); the service passes over those. So
    they are kept as plain JSON and only named the contract's where they are sent
    (`fantasy_client.dumped` says what holds them to it)."""
    return cast(features.WeekFacts, body)


def later_periods(anchor: Optional[LineupState], dates: Sequence[str]) -> list[tuple[int, int]]:
    """(day index, ESPN scoring period) of each later lineup day ESPN will answer for: after its today
    and up to the season's last day."""
    if anchor is None or anchor.scoring_period_id is None or not anchor.nba_date:
        return []
    current = anchor.current_scoring_period_id if anchor.current_scoring_period_id is not None \
        else anchor.scoring_period_id
    final = anchor.final_scoring_period_id
    facts, at = facts_of(anchor), date.fromisoformat(anchor.nba_date)
    out = []
    for i, day in enumerate(dates):
        period = anchor.scoring_period_id + facts.steps(at, date.fromisoformat(day))
        if period > current and (final is None or period <= final):
            out.append((i, period))
    return out


def verdict_ask(days: Sequence[Mapping[str, Any]], boards: Sequence[Optional[Mapping[str, Any]]],
                matchups: Sequence[Optional[Mapping[str, Any]]]) -> Optional[tuple[list[int], date, date]]:
    """The players and dates to read verdicts for: everyone on a board,
    on either roster of the live or current matchup, or on either roster of a day not yet played;
    from the first day not played to the last, at most MAX_DAYS dates and MAX_PLAYERS players.
    `days` are sorted by their index. None when there is nothing to ask."""
    ahead = [d for d in days if d.get("day_type") != "past"]
    if not ahead:
        return None
    ids: set[int] = set()

    def add(rows: Optional[Sequence[Mapping[str, Any]]]) -> None:
        for p in rows or ():
            nba = p.get("nba_player_id")
            if isinstance(nba, int) and nba > 0:
                ids.add(nba)

    for board in boards:
        if board is not None:
            add(board.get("players"))
    for m in matchups:
        if m is not None:
            add((m.get("your_team") or {}).get("roster"))
            add((m.get("opponent_team") or {}).get("roster"))
    for d in ahead:
        add((d.get("your_team") or {}).get("roster"))
        add((d.get("opponent_team") or {}).get("roster"))
    if not ids:
        return None
    start = date.fromisoformat(ahead[0]["date"])
    last = date.fromisoformat(ahead[-1]["date"])
    end = min(last, start + timedelta(days=MAX_DAYS - 1))
    return sorted(ids)[:MAX_PLAYERS], start, end


async def _board(team: OwnedTeamContext, league_info: LeagueInfo, period: Optional[int],
                 league_now: Optional[LeagueNow]) -> Optional[LineupState]:
    """ESPN's board for a day (`period`; None: its today), or None when it can't be read."""
    try:
        resp = await LineupEditorService.read_state(team, league_info, period, league_now=league_now)
    except Exception as exc:
        log.warning("team_week_board_failed", team_id=team.team_id, scoring_period_id=period,
                    error=f"{type(exc).__name__}: {exc}")
        return None
    return resp.data if resp.status == ApiStatus.SUCCESS else None


async def _boards(team: OwnedTeamContext, league_info: LeagueInfo, periods: Sequence[Optional[int]],
                  league_now: Optional[LeagueNow]) -> list[Optional[LineupState]]:
    """ESPN's board for each of these later days, None for one without a period or that can't be read."""
    if league_now is not None:
        league_now = await league_now.with_days([p for p in periods if p is not None], league_info.espn_team_id)

    async def board(period: Optional[int]) -> Optional[LineupState]:
        return await _board(team, league_info, period, league_now) if period is not None else None

    return await asyncio.gather(*map(board, periods))


def _priced(matchup: Union[MatchupData, LiveMatchupData]) -> bool:
    """Whether the pricing engine priced the matchup's players (any of them: it leaves out one it
    doesn't know)."""
    rosters = [*matchup.your_team.roster, *matchup.opponent_team.roster]
    return not rosters or any(p._value_source == "engine" for p in rosters)


def _no_prices() -> ServiceUnavailableError:
    return ServiceUnavailableError(UNAVAILABLE, "The players couldn't be priced just now, so there are no "
                                                "projections. Try again in a minute.")


async def _matchup(team: OwnedTeamContext, league_now: Optional[LeagueNow]):
    """The provider's matchup read once, the week's days built from it and tonight's box scores
    laid over it. Returns (matchup resp, weekly resp, live data or None)."""
    user_id, team_id = team.user_id, team.team_id
    mark = await league_reader.mark(team_id) if league_now is None else league_now.mark
    matchup = await MatchupService.get_matchup_by_team_id(user_id, team_id, avg_window="season", league_now=league_now)
    if matchup.status != ApiStatus.SUCCESS or not matchup.data:
        return matchup, None, None
    if not _priced(matchup.data):
        raise _no_prices()
    kept = matchup_hold.keep(user_id, team_id, matchup, mark, as_of=league_now.checked_at if league_now else None)
    weekly, live = await asyncio.gather(
        MatchupService.weekly_of(team_id, matchup.data),
        MatchupService.get_live_matchup_by_team_id(user_id, team_id, kept=kept),
        return_exceptions=True,
    )
    if isinstance(weekly, BaseException):
        raise weekly
    if isinstance(live, BaseException):
        log.warning("team_week_live_failed", team_id=team_id, error=f"{type(live).__name__}: {live}")
        return matchup, weekly, None
    return matchup, weekly, live.data if live.status == ApiStatus.SUCCESS else None


async def read_facts(team: OwnedTeamContext) -> Facts:
    """A team's week as the provider, ESPN's boards and our verdicts have it now (see the module
    docstring). Raises the provider's errors for the matchup read, and WEEK_UNAVAILABLE when its
    players have no prices; a board or the verdicts that can't be read are left out."""
    league_info = await load_owned_league_info(team)
    espn = league_info.provider == FantasyProvider.ESPN
    league_now = await league_reader.read(team)

    async def no_board() -> None:
        return None

    (matchup, weekly, live), anchor = await asyncio.gather(
        _matchup(team, league_now), _board(team, league_info, None, league_now) if espn else no_board())
    if weekly is None:
        return Facts(None, matchup.status, matchup.message, league_info.team_name)
    if weekly.status != ApiStatus.SUCCESS or weekly.data is None or not weekly.data.days:
        return Facts(None, weekly.status, weekly.message, league_info.team_name)

    week = dumped(weekly.data)
    days = sorted(week["days"], key=lambda d: d["day_index"])
    dates = [d["date"] for d in days]
    today_day = dates.index(anchor.nba_date) if anchor is not None and anchor.nba_date in dates else None
    boards: list[Optional[LineupState]] = [None] * len(days)
    if today_day is not None:
        boards[today_day] = anchor
    later = later_periods(anchor, dates) if espn else []
    if later:
        read = await _boards(team, league_info, [period for _, period in later], league_now)
        for (i, _), board in zip(later, read):
            boards[i] = board

    current = None if live is not None else matchup.data
    body = {"week": week, "live": dumped(live), "matchup": dumped(current),
            "boards": [dumped(b) for b in boards], "today_day": today_day, "verdicts": []}
    return Facts(await _with_verdicts(team, body), ApiStatus.SUCCESS, "Week fetched", league_info.team_name,
                 unread=espn and anchor is None)


def _period_of(facts: SportFacts, day: date) -> Optional[int]:
    """ESPN's number for a lineup day of the regular season; None on one it has none for."""
    try:
        return facts.period_of(day)
    except FileNotFoundError:
        return None


async def read_ahead(team: OwnedTeamContext, matchup_period: int) -> Facts:
    """A later week of the team's season as ESPN has it now (see the module docstring). No facts for a
    week with no opponent yet (a playoff round before it is seeded). Raises the provider's errors for
    the matchup read, WEEK_NOT_AHEAD for a week that has started or the league doesn't play, and
    WEEK_UNAVAILABLE when its players have no prices."""
    league_info = await load_owned_league_info(team)
    league_now = await league_reader.read(team)
    matchup = await MatchupService.get_matchup_by_team_id(team.user_id, team.team_id, avg_window="season",
                                                          ahead=matchup_period, league_now=league_now)
    if matchup.status != ApiStatus.SUCCESS or not matchup.data:
        return Facts(None, matchup.status, matchup.message, league_info.team_name)
    if not _priced(matchup.data):
        raise _no_prices()
    weekly = await MatchupService.weekly_of(team.team_id, matchup.data)
    if weekly.status != ApiStatus.SUCCESS or weekly.data is None or not weekly.data.days:
        return Facts(None, weekly.status, weekly.message, league_info.team_name)

    week = dumped(weekly.data)
    dates = [date.fromisoformat(d["date"]) for d in sorted(week["days"], key=lambda d: d["day_index"])]
    boards = await _boards(team, league_info, [_period_of(facts_of(league_info), d) for d in dates], league_now)
    body = {"week": week, "live": None, "matchup": dumped(matchup.data),
            "boards": [dumped(b) for b in boards], "today_day": None, "verdicts": []}
    body = await _with_returns(team, await _with_verdicts(team, body))
    return Facts(body, ApiStatus.SUCCESS, "Week fetched", league_info.team_name)


def _listed_out(body: Mapping[str, Any]) -> list[int]:
    """The NBA ids of everyone on a board or a roster of the week whom ESPN has out now."""
    rosters = [b["players"] for b in body["boards"] if b is not None]
    rosters += [d[side]["roster"] for d in body["week"]["days"] for side in ("your_team", "opponent_team")]
    return sorted({p["nba_player_id"] for players in rosters for p in players
                   if p.get("nba_player_id") and (p.get("injury_status") or "").upper() in OUT_STATUSES})


async def _with_returns(team: OwnedTeamContext, body: dict[str, Any]) -> dict[str, Any]:
    """A later week's facts with what being out now says about its days (`availability_service.returns`),
    where we hold no verdict on the day."""
    out, dates = _listed_out(body), sorted(date.fromisoformat(d["date"]) for d in body["week"]["days"])
    if not out or not facts_for(body["week"].get("sport")).verdicts:
        return body
    try:
        found = await AvailabilityService.returns(out, dates[0], dates[-1])
    except Exception as exc:
        log.warning("team_week_returns_failed", team_id=team.team_id, error=f"{type(exc).__name__}: {exc}")
        return body
    ruled = {(v["nba_player_id"], v["game_date"]) for v in body["verdicts"]}
    due = [dumped(v) for v in found if (v.nba_player_id, v.game_date) not in ruled]
    return {**body, "verdicts": [*body["verdicts"], *due]}


async def _with_verdicts(team: OwnedTeamContext, body: dict[str, Any]) -> dict[str, Any]:
    """The facts with our verdicts on both rosters as they are now; the ones they had when they
    can't be read (none, on a first read, and in a sport we hold none for)."""
    if not facts_for(body["week"].get("sport")).verdicts:
        return {**body, "verdicts": []}
    days = sorted(body["week"]["days"], key=lambda d: d["day_index"])
    ask = verdict_ask(days, body["boards"], [body["live"], body["matchup"]])
    if ask is None:
        return {**body, "verdicts": []}
    try:
        found = await AvailabilityService.for_team(*ask)
    except Exception as exc:
        log.warning("team_week_verdicts_failed", team_id=team.team_id, error=f"{type(exc).__name__}: {exc}")
        return body
    return {**body, "verdicts": [dumped(v) for v in (found.data.verdicts if found.data else [])]}


async def with_live(team: OwnedTeamContext, body: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Facts read before with tonight's box scores and our verdicts as they are now. The provider's
    matchup under them is read again unless it was in the last seconds (services/leagues/matchup_hold.py).
    None when the matchup is another one now, so the whole week has to be read. Raises when the
    matchup can't be read or its players have no prices."""
    live = await MatchupService.get_live_matchup_by_team_id(team.user_id, team.team_id, reuse_from=0,
                                                            read_league=partial(league_reader.read, team))
    if live.status != ApiStatus.SUCCESS or live.data is None \
            or live.data.matchup_period != body["week"]["matchup_period"]:
        return None
    if not _priced(live.data):
        raise _no_prices()
    return await _with_verdicts(team, {**body, "live": dumped(live.data), "matchup": None})


class LineupUnread(Exception):
    """ESPN's board for today couldn't be read now, and the ask needs it as it is now."""


async def with_today(team: OwnedTeamContext, body: dict[str, Any], *, strict: bool = False) -> Optional[dict[str, Any]]:
    """Facts read before with ESPN's board for today as it is now: who has locked, who is hurt. None
    when its day has turned (or had when the week was read, and the week still calls the day before
    today) or its lineup has changed, which can change every later day's, so the whole week has to
    be read; and when there was none for today. A board that can't be read now leaves the one held,
    unless `strict`: then it raises LineupUnread (the terminal names players and plans writes on
    today's lineup as it is now, never on one held from minutes ago)."""
    today = body["today_day"]
    if today is None:
        return None
    board = await _board(team, await load_owned_league_info(team), None, await league_reader.read(team))
    if board is None:
        if strict:
            raise LineupUnread()
        return body
    held = body["boards"][today]
    if any(held[k] != getattr(board, k) for k in ("nba_date", "scoring_period_id", "roster_version")):
        return None
    if any(d["day_type"] == "today" and d["date"] < held["nba_date"] for d in body["week"]["days"]):
        return None
    boards = [*body["boards"]]
    boards[today] = dumped(board)
    return await _with_verdicts(team, {**body, "boards": boards})


def _check_terminal(answer: features.WeekAnswer) -> None:
    """ValueError on an answer without the layout asked for: the contract lets a week be answered
    without one, as one that didn't ask is."""
    if not answer.get("terminal"):
        raise ValueError("an answer without its terminal")


class WeekScoring(TypedDict, total=False):
    """What a league scores, as a question about one of its weeks carries it."""

    categories: list[features.Category]
    weights: dict[str, float]
    position_weights: dict[str, dict[str, float]]


def scoring_of(team: OwnedTeamContext) -> WeekScoring:
    """What the league scores, which the service prices each game to come with: what a player scores in it if he
    plays, and the chance that he does. A points league's weights, or a category league's categories, each rate with
    its makes and attempts, from which a day and the week are worked out stat by stat."""
    scoring = resolve_scoring(team.league)
    if scoring.is_categories:
        return {"categories": fantasy_client.categories_of(scoring)}
    paid = fantasy_client.scoring_body(scoring)
    return {"weights": paid["weights"], "position_weights": paid.get("position_weights") or {}}


async def answer(facts: Mapping[str, Any], ask: WeekAsk, context: Mapping[str, Any],
                 terminal: Optional[features.TerminalAsk] = None,
                 pool: Optional[Sequence[features.MarketFreeAgent]] = None,
                 scoring: Optional[WeekScoring] = None) -> features.WeekAnswer:
    """The service's answer on `facts` (a `Facts.body`); with `pool` (the market's free agents), the
    terminal's layout names them too, and with `scoring` the games to come are priced by it. Its refusal
    of the ask (422 WEEK_BAD_ASK) is the caller's 400; a service that can't answer is 503
    WEEK_UNAVAILABLE (logged by the client)."""
    body: features.WeekRequest = {"facts": facts_in(facts), "ask": dumped(ask, by_alias=True), "terminal": terminal,
                                  **(scoring or {})}
    if pool is not None:
        body["pool"], body["market"] = list(pool), True
    try:
        return await asyncio.to_thread(fantasy_client.answer, features.TEAM_WEEK, body, dict(context),
                                       check=_check_terminal if terminal is not None else None)
    except ServiceUnavailableError:
        raise ServiceUnavailableError(UNAVAILABLE, "The week couldn't be worked out just now. "
                                                   "Try again in a minute.") from None


async def _answer(team: OwnedTeamContext, facts: Mapping[str, Any], ask: WeekAsk,
                  terminal: Optional[features.TerminalAsk] = None,
                  pool: Optional[Sequence[features.MarketFreeAgent]] = None) -> features.WeekAnswer:
    return await answer(facts, ask, {"team_id": team.team_id}, terminal, pool, scoring_of(team))


async def week(team: OwnedTeamContext, ask: WeekAsk) -> TeamWeekResp:
    """The team's week with the desk's what-ifs. An ask that names a day the week doesn't have is
    refused 400 WEEK_BAD_ASK."""
    facts = await read_facts(team)
    if facts.body is None:
        return TeamWeekResp(status=facts.status, message=facts.message, data=None)
    answer = await _answer(team, facts.body, ask)
    return TeamWeekResp(status=ApiStatus.SUCCESS, message=facts.message,
                        data=TeamWeekData(source=answer["source"], grid=answer["grid"]))


def check_tz(tz: Optional[str]) -> None:
    """Refuses a time zone that isn't an IANA name (the layout's tip times are in it)."""
    if tz is None:
        return
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        raise BadRequestError("TZ_INVALID", f"{tz!r} is not a time zone name like America/Chicago") from None


async def terminal_week(team: OwnedTeamContext, tz: Optional[str], *, market: bool = False) -> TerminalWeekResp:
    """The terminal's layout of the team's week as ESPN holds it (no what-ifs), tip times in `tz`
    (default ET). With `market`, the free agents the market lists for the week (its search, kept
    five minutes: services/desks/week_desk.py) are named among its players, for an `add`."""
    check_tz(tz)
    pool = None
    if market:
        from services.desks import week_desk# it reads its week through this module

        facts, found = await asyncio.gather(read_facts(team), week_desk._pool(team, None), return_exceptions=True)
        if isinstance(facts, BaseException):
            raise facts
        # A bye has no week to name free agents on, whatever the search said.
        if facts.body is not None and isinstance(found, BaseException):
            raise found
        pool = None if isinstance(found, BaseException) else found["rows"]
    else:
        facts = await read_facts(team)
    if facts.body is None:
        return TerminalWeekResp(status=facts.status, message=facts.message, data=None)
    answer = await _answer(team, facts.body, WeekAsk(),
                           {"team_id": team.team_id, "team_name": facts.team_name, "tz": tz}, pool)
    return TerminalWeekResp(status=ApiStatus.SUCCESS, message=facts.message, data=answer.get("terminal"))
