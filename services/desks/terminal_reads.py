"""
What the terminal reads to manage a team day to day, one command each:

    today     what to do today: who to start, who to move to IR and off it, who to pick up
    matchup   the score, the chance to win, the categories and one day spot against spot
    fa        the free agents by what each adds to the week, or to a day they play
    roster    a side's players, their games this week, their health and what is up with them
    games     a night's games, and who of the matchup plays in each
    pickups   the pickups scheduled, what became of the last week's, and the adds left
    news      one player's verdict and latest items, or the latest on your roster
    log       the changes made to the roster and the lineups lately, and by what (`git log`)
    whereis   who in the league has a player

    GET /v1/internal/terminal/{team_id}/{command}      a team's
    GET /v1/terminal/games, /v1/terminal/news          outside a team
    POST /v1/week/sample/terminal/{command}            the demo's (services/desks/sample_week/desk.py)

Today's moves are the Week desk's own list (`daily_actions_service`), the changes made are the team's
activity log (`team_activity_service`), and the news and who has a player are read here. The rest is worked
out by the features service on the team's week as ESPN holds it
(`week_desk.terminal_read`, `typestry.features.TerminalRead`): the facts are read here. What an ask can't be
answered with is refused in the words the terminal prints. Times are in the reader's zone (`tz`).
"""
from __future__ import annotations

import asyncio
import re
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from cv_core.notifications import VERDICT_SOURCES
from typestry import features

from services.leagues.owned_teams import OwnedTeamContext, load_owned_league_info
from cv_core.errors import BadRequestError, NotFoundError, ServiceUnavailableError
from cv_core.logging import get_logger
from cv_core.nba_calendar import nba_date_et
from db.base import run_db
from cv_core.db.models.nba.players import Player
from schemas.common import ApiStatus, FantasyProvider
from schemas.daily_actions import DailyAction, DailyActionPlayer, DailyActionsData
from schemas.matchup import LiveMatchupData
from schemas.scheduled_pickup import ScheduledPickup, ScheduledPickupListData, ScheduledPickupPlayer
from schemas.team_activity import ActivityEntry, ActivityMove, TeamActivityData
from schemas.terminal_reads import (
    FaStatus,
    MoveCommand,
    TerminalFreeAgentsResp,
    TerminalGamesResp,
    TerminalLog,
    TerminalLogEntry,
    TerminalLogMove,
    TerminalLogResp,
    TerminalMatchup,
    TerminalMatchupResp,
    TerminalMove,
    TerminalMovePlayer,
    TerminalNews,
    TerminalNewsItem,
    TerminalNewsPlayer,
    TerminalNewsResp,
    TerminalPickupsResp,
    TerminalRosterResp,
    TerminalToday,
    TerminalTodayResp,
    TerminalVerdict,
    TerminalWhere,
    TerminalWhereResp,
)
from services.leagues import league_reader
from services.numbers import matchup_whatif
from services.nba import news_service
from services.desks import team_week, week_desk
from services.moves.daily_actions_service import DailyActionsService
from services.leagues.espn_service import EspnService
from services.numbers.fantasy_client import dumped
from services.nba.games_service import GamesService
from services.leagues.league_overview import team_name
from services.leagues.lineup_planner import BENCH_SLOT_ID
from services.moves.scheduled_pickup_service import ScheduledPickupService
from services.desks.team_activity_service import MAX_DAYS as LOG_DAYS
from services.desks.team_activity_service import IN_FLIGHT, TeamActivityService, is_change

log = get_logger("terminal_reads")

ET = "America/New_York"
# How far back the news goes: a player's items, a roster's, and the league's.
PLAYER_DAYS = 14
ROSTER_HOURS = 72
LEAGUE_HOURS = 24
NEWS_DEFAULT = 10
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


async def _read[Resp: (TerminalFreeAgentsResp, TerminalRosterResp, TerminalPickupsResp)](
        resp: type[Resp], team: OwnedTeamContext, ask: features.ReadAsk, tz: Optional[str], *, strict: bool = True,
        pool: bool = False, pickups: Sequence[features.StoredPickup] = ()) -> Resp:
    """One read of the week, today's lineup as it is now; without `strict`, the one held will do."""
    team_week.check_tz(tz)
    found = await week_desk.terminal_read(team, ask, strict=strict, tz=tz, pool=pool, pickups=pickups)
    if isinstance(found, week_desk.NoWeek):
        return resp(status=found.status, message=found.message, data=None)
    return resp.model_validate({"status": ApiStatus.SUCCESS, "message": "Read", "data": found[1]})


# ------------------------------- today's moves ------------------------------- #

_ET_CLOCK = re.compile(r"\b(\d{1,2}):(\d\d) ([AP])M\b")


def _local_clocks(text: Optional[str], on: Optional[date], tz: Optional[str]) -> Optional[str]:
    """A sentence's Eastern times ("7:30 PM") on the reader's clock, as the other commands write them ("6:30P")."""
    if text is None or on is None:
        return text

    def local(found: re.Match[str]) -> str:
        hour = int(found[1]) % 12 + (12 if found[3] == "P" else 0)
        at = datetime(on.year, on.month, on.day, hour, int(found[2]), tzinfo=ZoneInfo(ET))
        return _clock(at.astimezone(ZoneInfo(tz or ET)))
    return _ET_CLOCK.sub(local, text)


def _move_player(p: DailyActionPlayer) -> TerminalMovePlayer:
    return TerminalMovePlayer(name=p.name, nba_id=p.nba_player_id, espn_id=p.player_id)


def _write_of(a: DailyAction) -> Optional[MoveCommand]:
    """The command that makes a move: `start` for an open spot, `swap` for two players trading
    theirs, `add` for a pickup, `ir` for one to IR, and `auto` (with today's other lineup moves) for
    a longer chain. Off IR is a `start` or a `bench`. None when nothing can yet: a player to come off
    IR with no roster spot for him."""
    if a.transaction is not None:
        return "add"
    if not a.moves:
        return None
    if a.kind == "ir_in":
        return "ir"
    if len(a.moves) == 1:
        return "bench" if a.moves[0].to_slot_id == BENCH_SLOT_ID else "start"
    if len(a.moves) == 2 and a.counterpart is not None:
        one, two = a.moves
        if (one.from_slot_id, one.to_slot_id) == (two.to_slot_id, two.from_slot_id):
            return "swap"
    return "auto"


def todays_moves(found: DailyActionsData, tz: Optional[str]) -> TerminalToday:
    """The Week desk's moves for today, each with the command that makes it."""
    on = date.fromisoformat(found.nba_date) if found.nba_date else None
    moves = []
    for a in found.actions:
        write = _write_of(a)
        moves.append(TerminalMove(
            kind=a.kind, title=a.title, detail=_local_clocks(a.detail, on, tz), write=write,
            player=_move_player(a.player),
            other=_move_player(a.counterpart) if a.counterpart is not None and write in ("swap", "add") else None))
    return TerminalToday(day=_short(found.nba_date, weekday=True), moves=moves,
                         idle=[p.name for p in found.unfilled], adds_blocked=found.adds_blocked,
                         no_pool=found.streamers_error is not None)


async def today(team: OwnedTeamContext, tz: Optional[str]) -> TerminalTodayResp:
    team_week.check_tz(tz)
    found = await DailyActionsService.read(team, await load_owned_league_info(team),
                                           league_now=await league_reader.read(team))
    if found.data is None or found.data.lineup is None:         # a provider whose lineups aren't read
        return TerminalTodayResp(status=found.status, message=found.message, data=None)
    data = todays_moves(found.data, tz)
    return TerminalTodayResp(status=ApiStatus.SUCCESS, message=f"{len(data.moves)} moves", data=data)


# ------------------------------- the week ------------------------------- #


async def _chance(team: OwnedTeamContext, week: week_desk.Week) -> Optional[float]:
    """The chance you win the week, both rosters' games left priced by the engine; none when it
    can't be told."""
    live = week.body["live"]
    if live is None:
        return None
    found = await matchup_whatif.projection(LiveMatchupData(**live), await load_owned_league_info(team), team.team_id,
                                            caller="terminal", live=True)
    return None if found is None or found.chance_before is None else round(found.chance_before, 3)


async def matchup(team: OwnedTeamContext, day: Optional[int], tz: Optional[str]) -> TerminalMatchupResp:
    team_week.check_tz(tz)
    found = await week_desk.terminal_read(team, {"what": "matchup", "day": day}, strict=True, tz=tz)
    if isinstance(found, week_desk.NoWeek):
        return TerminalMatchupResp(status=found.status, message=found.message, data=None)
    week, answer = found
    data = TerminalMatchup(**answer, chance=await _chance(team, week), age=max(0, round(time.time() - week.read_at / 1000)))
    return TerminalMatchupResp(status=ApiStatus.SUCCESS, message="Matchup", data=data)


async def free_agents(team: OwnedTeamContext, *, day: Optional[int], pos: Optional[str], n: Optional[int],
                      status: Optional[FaStatus], tz: Optional[str]) -> TerminalFreeAgentsResp:
    return await _read(TerminalFreeAgentsResp, team,
                       {"what": "free_agents", "day": day, "pos": pos, "n": n, "status": status}, tz, pool=True)


async def roster(team: OwnedTeamContext, them: bool, tz: Optional[str]) -> TerminalRosterResp:
    return await _read(TerminalRosterResp, team, {"what": "roster", "them": them}, tz)


def pickup_rows(found: Optional[ScheduledPickupListData]) -> list[features.StoredPickup]:
    """The pickups as the service takes them: those still to be made, then the last week's."""
    return [dumped(p) for p in (*found.pending, *found.recent)] if found is not None else []


async def pickups(team: OwnedTeamContext, tz: Optional[str]) -> TerminalPickupsResp:
    listed = await ScheduledPickupService.list_for_team(team)
    return await _read(TerminalPickupsResp, team, {"what": "pickups"}, tz, strict=False, pickups=pickup_rows(listed.data))


# ------------------------------- a night's games ------------------------------- #


def night(when: Optional[str], today: date) -> date:
    """The date a word names: today (or tonight), yesterday, tomorrow, a weekday (the next one, today
    counted), 12/25 (the nearest one) or 2026-12-25. A 400 NIGHT_INVALID for anything else."""
    word = (when or "today").strip().lower()
    near = {"today": 0, "tonight": 0, "yesterday": -1, "tomorrow": 1, "tmrw": 1}
    if word in near:
        return today + timedelta(days=near[word])
    if len(word) >= 3:
        for i, name in enumerate(WEEKDAYS):
            if name.startswith(word):
                return today + timedelta(days=(i - today.weekday()) % 7)
    try:
        if found := re.fullmatch(r"(\d{1,2})[/-](\d{1,2})", word):
            month, day = int(found[1]), int(found[2])
            years = [_on(today.year + k, month, day) for k in (-1, 0, 1)]
            return min((d for d in years if d is not None), key=lambda d: abs((d - today).days))
        return date.fromisoformat(word)
    except ValueError:
        raise BadRequestError("NIGHT_INVALID", f"no night named {when}: today, tomorrow, yesterday, a weekday, "
                                               "12/25 or 2026-12-25") from None


def _on(year: int, month: int, day: int) -> Optional[date]:
    try:
        return date(year, month, day)
    except ValueError:
        return None


async def _slate(on: date) -> list[features.NbaGame]:
    found = await GamesService.get_games_on_date(on)
    if found.data is None:
        raise ServiceUnavailableError("GAMES_UNAVAILABLE", "The games couldn't be read just now. Try again in a minute.")
    return [dumped(g) for g in found.data.games]


async def games(team: Optional[OwnedTeamContext], when: Optional[str], tz: Optional[str]) -> TerminalGamesResp:
    """A night's games; in a team, with who of its matchup plays in each when the night is one of the
    week's. A week that can't be read leaves the games alone."""
    team_week.check_tz(tz)
    on = night(when, nba_date_et())
    slate = await _slate(on)
    ask: features.ReadAskGames = {"what": "games", "date": on.isoformat()}
    answer = None
    if team is not None:
        try:
            found = await week_desk.terminal_read(team, ask, read="live", tz=tz, games=slate)
        except Exception as exc:
            log.warning("terminal_games_team_failed", team_id=team.team_id, error=f"{type(exc).__name__}: {exc}")
        else:
            if not isinstance(found, week_desk.NoWeek):
                answer = found[1]
    if answer is None:
        answer = await week_desk.read_out(None, {}, ask, {}, tz=tz, games=slate)
    return TerminalGamesResp.model_validate({"status": ApiStatus.SUCCESS, "message": f"{len(slate)} games", "data": answer})


# ------------------------------- the news ------------------------------- #


def _clock(wall: datetime) -> str:
    return f"{wall.hour % 12 or 12}:{wall.minute:02}{'P' if wall.hour >= 12 else 'A'}"


def moment(at: Optional[datetime], tz: Optional[str], now: datetime) -> Optional[str]:
    """When something was, on the reader's clock: "3:12P" today, "Tue 3:12P" this week, "12/14" before."""
    if at is None:
        return None
    zone = ZoneInfo(tz or ET)
    wall, here = at.astimezone(zone), now.astimezone(zone)
    clock = _clock(wall)
    days = (here.date() - wall.date()).days
    if days == 0:
        return clock
    return f"{wall:%a} {clock}" if 0 < days < 7 else f"{wall.month}/{wall.day}"


def _short(day: Optional[str], weekday: bool = False) -> Optional[str]:
    if not day:
        return None
    on = date.fromisoformat(day)
    return f"{on:%a} {on.month}/{on.day}" if weekday else f"{on.month}/{on.day}"


def _verdict(found: Optional[Mapping[str, Any]], tz: Optional[str], now: datetime) -> Optional[TerminalVerdict]:
    if found is None:
        return None
    changed = found["changed_at"]
    return TerminalVerdict(
        word=found["verdict"].replace("_", " "), day=_short(found["game_date"], weekday=True) if found["has_game"] else None,
        # the box score's reason is a code (INACTIVE_INJURY), not an injury
        why=found["reason"] if found["decided_by"] != "nba_boxscore" else None,
        source=VERDICT_SOURCES.get(found["decided_by"], found["decided_by"]),
        back=_short(found["expected_return"]), since=moment(changed and datetime.fromisoformat(changed), tz, now))


def _item(item: news_service.Item, tz: Optional[str], now: datetime, *, body: bool) -> TerminalNewsItem:
    return TerminalNewsItem(
        at=moment(item.published_at, tz, now), source=item.source, kind=item.kind, headline=item.headline, url=item.url,
        body=item.view(body_chars=news_service.BODY_CHARS)["body"] if body else None,
        players=[TerminalNewsPlayer(name=name, nba_id=pid) for pid, name in item.players])


def _player(nba_id: Optional[int], espn_id: Optional[int]) -> Optional[Player]:
    return Player.get_or_none(Player.id == nba_id if nba_id is not None else Player.espn_id == espn_id)


def _rostered(week: week_desk.Week) -> list[int]:
    """The NBA ids of the players on your roster now."""
    now = week.body["live"] or week.body["matchup"]
    rows: Sequence[Mapping[str, Any]] = now["your_team"]["roster"] if now else []
    if not rows:
        ahead = [d for d in week.body["week"]["days"] if d["day_type"] != "past"] or week.body["week"]["days"][-1:]
        rows = ahead[0]["your_team"]["roster"] if ahead else []
    return [r["nba_player_id"] for r in rows if r.get("nba_player_id")]


async def news(team: Optional[OwnedTeamContext], *, player: Optional[int] = None, espn_id: Optional[int] = None,
               n: Optional[int] = None, tz: Optional[str] = None) -> TerminalNewsResp:
    """One player's verdict and latest items (`player` his NBA id, or `espn_id`); with neither, the
    latest on the team's roster, or outside a team the league's."""
    team_week.check_tz(tz)
    now, limit = datetime.now(timezone.utc), n or NEWS_DEFAULT
    if player is not None or espn_id is not None:
        row = await run_db("terminal.player", _player, player, espn_id)
        if row is None:
            raise NotFoundError("PLAYER_NOT_FOUND", "No such player")
        verdict, items = await asyncio.gather(
            news_service.verdict_for(row.id, nba_date_et(now)),
            news_service.player_news(row.id, days=PLAYER_DAYS, limit=limit, now=now))
        data = TerminalNews(player=TerminalNewsPlayer(name=row.name, nba_id=row.id), verdict=_verdict(verdict, tz, now),
                            items=[_item(i, tz, now, body=True) for i in items])
        return TerminalNewsResp(status=ApiStatus.SUCCESS, message=f"{len(items)} items", data=data)
    if team is not None:
        week = await week_desk.current_week(team, "live")
        if isinstance(week, week_desk.NoWeek):
            return TerminalNewsResp(status=week.status, message=week.message, data=None)
        items = await news_service.news_feed(hours=ROSTER_HOURS, player_ids=_rostered(week), limit=limit, now=now)
    else:
        items = await news_service.news_feed(hours=LEAGUE_HOURS, limit=limit, now=now)
    return TerminalNewsResp(status=ApiStatus.SUCCESS, message=f"{len(items)} items",
                            data=TerminalNews(items=[_item(i, tz, now, body=False) for i in items]))


# ------------------------------- the changes made ------------------------------- #

LOG_DEFAULT = 12
# Who made a change, as the terminal says it.
LOG_BY = {"you": "you", "auto_lineup": "auto-lineup", "late_scratch": "late scratch", "daily_actions": "daily actions",
          "scheduled_pickup": "scheduled pickup", "stream_lane": "stream lane", "dime": "Dime", "alerts": "alerts",
          "espn": "ESPN"}
UNVERIFIED = "sent; ESPN hadn't shown it yet"
NEVER_FINISHED = "it never finished"
# Why a scheduled pickup settled as it did, as the Week desk says it (`REASONS` in its pickups.ts).
PICKUP_WORDS = {
    "add_on_waivers": "he's on waivers", "add_locked": "his game has started",
    "drop_locked": "the player to drop was locked", "drop_missing": "the player to drop had already left the roster",
    "already_on_roster": "he was already on your roster",
    "already_rostered": "ESPN's answer was lost; he's on your roster",
    "unavailable": "he was no longer available", "roster_full": "your roster was full",
    "acquisition_limit": "your league's add limit", "locked_on_day": "his game had started",
    "deadline": "that day's games started first", "max_attempts": "too many tries",
    "auth_expired": "your ESPN connection expired", "writer_unavailable": "ESPN couldn't be reached",
    "provider_error": "ESPN couldn't be reached", "writes_disabled": "roster changes are paused",
    "espn_rejected": "ESPN refused it", "team_not_found": "the team is no longer connected",
    "drop_protected": "the player to drop is protected", "protections_unread": "your protected players couldn't be read",
    "unverified": UNVERIFIED, "dime_off": "Dime is switched off", "dime_paused": "Dime is paused on this team",
    "dime_not_allowed": "the account no longer has Dime", "dime_not_acting": "daily actions aren't at AI on this team any more",
    "dime_reserve": "it would have used the add Dime keeps for you",
    "claim_in": "your waiver claim is in", "claim_won": "on a waiver claim", "claim_lost": "another team's claim got him",
    "claim_canceled": "the waiver claim was taken back on ESPN", "claim_failed": "ESPN didn't grant the waiver claim",
    "claim_unseen": "ESPN hasn't said what became of the waiver claim",
}
# A pickup made as an add alone, into an open spot: why the player to drop stayed.
KEPT_DROP = ("drop_locked", "drop_missing", "drop_protected")
SEAT_WORDS = {"no_open_slot": "no open spot", "not_on_board": "ESPN hadn't listed him yet",
              "day_passed": "his day had passed"}


def _log_move(m: ActivityMove) -> TerminalLogMove:
    return TerminalLogMove(name=m.name, nba_id=m.nba_player_id, action=m.action, from_slot=m.from_slot,
                           to_slot=m.to_slot, why=m.note)


def _picked_up(p: ScheduledPickup) -> list[TerminalLogMove]:
    def move(who: ScheduledPickupPlayer, action: Literal["add", "drop"]) -> TerminalLogMove:
        return TerminalLogMove(name=who.name, nba_id=who.nba_player_id, action=action)

    kept = p.status == "executed" and p.reason in KEPT_DROP
    return [move(p.add, "add"), *([move(p.drop, "drop")] if p.drop is not None and not kept else [])]


def _settled(p: ScheduledPickup) -> Optional[str]:
    """Why a pickup wasn't made, or what fell short in one that was: nobody dropped, or left on the bench."""
    said = PICKUP_WORDS.get(p.reason, p.reason.replace("_", " ")) if p.reason else None
    if p.status == "failed":
        return p.detail or said or "ESPN refused it"
    if p.status != "executed":
        return said or p.status
    if p.reason in KEPT_DROP:
        said = f"nobody dropped: {said}"
    # His spot in that day's lineup, when he didn't get one: "seat:<code>[: ESPN's sentence]".
    code, _, sentence = (p.detail or "").partition("seat:")[2].partition(": ")
    seat = None
    if code == "unverified":
        seat = "ESPN hadn't shown him started yet"
    elif code:
        why = SEAT_WORDS.get(code) or (sentence if code != "error" else None) or "he couldn't be started"
        seat = f"left on the bench: {why}"
    return "; ".join(s for s in (said, seat) if s) or None


def _change(e: ActivityEntry) -> Optional[tuple[list[TerminalLogMove], bool, Optional[str]]]:
    """What a change of the activity log did, whether ESPN has it, and why not or what fell short;
    None for an entry that is no change (`is_change`)."""
    if not is_change(e):
        return None
    if e.write is not None:
        moves = [_log_move(m) for m in e.write.moves]
        if e.write.status in ("applied", "applied_unverified"):
            return moves, True, None if e.write.status == "applied" else UNVERIFIED
        return moves, False, NEVER_FINISHED if e.write.error == IN_FLIGHT else e.write.error or e.write.status
    if e.pickup is not None:
        return _picked_up(e.pickup), e.pickup.status == "executed", _settled(e.pickup)
    if e.espn is not None:
        return [_log_move(m) for m in e.espn.moves], True, None
    return None


def log_of(found: TeamActivityData, tz: Optional[str], now: datetime) -> TerminalLog:
    """The team's changes as `git log` lists them, newest first."""
    zone = ZoneInfo(tz or ET)
    entries: list[TerminalLogEntry] = []
    for e in found.entries:
        change = _change(e)
        if change is None:
            continue
        moves, ok, why = change
        day = e.nba_date.isoformat() if e.nba_date is not None and e.nba_date != nba_date_et(e.at) else None
        entries.append(TerminalLogEntry(id=e.id.replace(":", "", 1), at=moment(e.at, tz, now), by=LOG_BY[e.by],
                                        day=_short(day, weekday=True), moves=moves, ok=ok, why=why))
    return TerminalLog(since=_short(found.since.astimezone(zone).date().isoformat()) or "", entries=entries,
                       more=found.more, espn_read=found.espn_read is not False)


async def changes(team: OwnedTeamContext, n: Optional[int], tz: Optional[str]) -> TerminalLogResp:
    """The changes made to the team lately, ours and those made on ESPN itself."""
    team_week.check_tz(tz)
    now = datetime.now(timezone.utc)
    found = await TeamActivityService.for_team(team, days=LOG_DAYS, limit=n or LOG_DEFAULT, espn=True, changes=True, now=now)
    data = None if found.data is None else log_of(found.data, tz, now)
    return TerminalLogResp(status=found.status, message=found.message, data=data)


# ------------------------------- who has a player ------------------------------- #


async def whereis(team: OwnedTeamContext, *, player: Optional[int] = None, espn_id: Optional[int] = None) -> TerminalWhereResp:
    """Who in the team's league has a player, as ESPN has it now: you, another team, or nobody (free
    to add, or on waivers)."""
    if player is None and espn_id is None:
        raise BadRequestError("PLAYER_MISSING", "name a player")
    league_info = await load_owned_league_info(team)
    if league_info.provider != FantasyProvider.ESPN:
        raise BadRequestError("LEAGUE_ESPN_ONLY", "who has a player is read for ESPN leagues only, and this is a Yahoo team")
    row = await run_db("terminal.player", _player, player, espn_id)
    # The player the row is of, whichever id named him; the ESPN id given stands in where he has none.
    wanted = (row.espn_id if row is not None else None) or espn_id
    if wanted is None:
        raise NotFoundError("PLAYER_NOT_FOUND", "No such player on ESPN")
    pool, league = await asyncio.gather(EspnService.get_player_pool_entries(league_info, [wanted]),
                                        EspnService.fetch_league(league_info, ["mTeam"]))
    entry = pool.get(int(wanted))
    if entry is None:
        raise NotFoundError("PLAYER_NOT_FOUND", "ESPN doesn't list him in this league")
    teams = league.get("teams") or []
    mine = EspnService.resolve_team(league_info, teams) or {}
    holder = next((t for t in teams if entry.on_team_id and t.get("id") == entry.on_team_id), None)
    if entry.on_team_id:
        place = "yours" if entry.on_team_id == mine.get("id") else "taken"
    elif entry.status == "WAIVERS":
        place = "waivers"
    elif entry.status == "FREEAGENT":
        place = "free"
    else:
        raise ServiceUnavailableError("PLAYER_PLACE_UNKNOWN", "ESPN didn't say who has him: try again in a moment")
    until = entry.waivers_until.isoformat() if place == "waivers" and entry.waivers_until else None
    return TerminalWhereResp(status=ApiStatus.SUCCESS, message=entry.name, data=TerminalWhere(
        player=TerminalMovePlayer(name=entry.name, nba_id=row.id if row is not None else None, espn_id=entry.player_id),
        nba_team=entry.pro_team, place=place, holder=team_name(holder) if holder else None,
        until=_short(until, weekday=True)))
