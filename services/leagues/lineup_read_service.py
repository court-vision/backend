"""
A day's lineup as ESPN sees it: slots, eligibility, per-game locks, game times.

`parse_espn_lineup` is pure (payload in, dataclasses out). `LineupReadService.read`
does the one ESPN call (mTeam + mRoster + mSettings) and the small DB lookups
around it — today's games for lock times, NBA ids for navigation — and the
players' prices off the pricing engine (`services.numbers.stream_rank.roster_prices`: each
one's per-game figure and his price on the board's day), and returns the
`LineupState` every consumer shares:
the manual editor, the write proxy (before and after a write) and the pipeline
evaluate route.

"Today" here is ESPN's lineup day (services/sports): the board is for `scoringPeriodId`,
mapped to a date through the season's calendar, never `cv_core.nba_calendar.nba_date_et`
(the 6 AM game-date rule). In football it is the week's Tuesday, and each game has its own date.

A caller may ask for a later ESPN day (`scoring_period_id`): ESPN returns the
roster as set for that day, and edits to it go out as FUTURE_ROSTER
(`services.leagues.providers.writers`). ESPN carries an edit forward to later days until
the next day that has its own edit.

A caller that needs only the slots, the version and the locks (the write proxy's
read before a write) passes `with_values=False` and skips the prices (a call to the
features service). `add_values` gives such a board the prices a full read would have
carried, for when it is handed back to the client after all.

A caller that has read the league from our own copy (services/leagues/league_reader.py) passes it as
`league_now`: today's board is parsed from it, and a later day's when the copy can tell it, and ESPN isn't read.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Collection, Literal, Mapping, Optional

from cv_core.nba_calendar import EASTERN
from cv_core.errors import BadRequestError
from services.leagues.providers.capabilities import ProviderCapabilityMissing, espn_capabilities
from services.leagues.providers.vocab import espn_injury_status
from cv_core.logging import get_logger
from core.settings import settings
from db.base import run_db
from schemas.common import FantasyProvider, LeagueInfo
from schemas.lineup_editor import (
    AcquisitionState,
    LineupLimit,
    LineupPlayer,
    LineupSlotDef,
    LineupState,
    WriteBlockedReason,
)
from services.leagues.acquisitions import matchup_game_days, parse_acquisitions, with_game_days
from cv_core.espn_vocab import find_espn_team, normalize_swid
from services.leagues.espn_team_match import persist_espn_identity
from services.leagues.espn_service import EspnService
from services.leagues.lineup_planner import OUT_STATUSES
from services.leagues.matchup_days import game_date, index_games, opponent_of, starts_at
from services.scoring.limits import most_of, used_in
from services.sports import BASKETBALL, SportFacts, facts_of
from cv_core.sports import NBA, Sport
from services.leagues import espn_trim

if TYPE_CHECKING:
    from services.leagues.league_reader import LeagueNow

LINEUP_VIEWS = ["mTeam", "mRoster", "mSettings"]
OwnerCheck = Literal["ok", "not_owner", "unknown"]

log = get_logger("lineup_read")


# ------------------------------- pure parse ------------------------------- #


@dataclass(frozen=True)
class ParsedEntry:
    player_id: int
    name: str
    pro_team: str
    lineup_slot_id: int
    eligible_slot_ids: tuple[int, ...]
    injured: bool
    injury_status: Optional[str]
    lineup_locked: bool
    default_position_id: Optional[int] = None


@dataclass(frozen=True)
class ParsedLineup:
    espn_team_id: int
    team_name: str
    resolved_by: Literal["id", "name"]
    scoring_period_id: Optional[int]
    slot_counts: dict[int, int]
    lock_type: Optional[str]
    entries: tuple[ParsedEntry, ...]
    owner_check: OwnerCheck
    # Only the capped positions (ESPN sends -1 / 0 for the rest): defaultPositionId -> max players
    position_limits: dict[int, int] = field(default_factory=dict)
    # status.latestScoringPeriod / finalScoringPeriod: ESPN's today and last day, whatever day was read
    current_scoring_period_id: Optional[int] = None
    final_scoring_period_id: Optional[int] = None
    # acquisitionSettings + the team's transactionCounter (None when the league sends no settings)
    acquisitions: Optional[AcquisitionState] = None


def slot_counts_from_names(named: Optional[Mapping[str, int]], sport: Sport = NBA) -> dict[int, int]:
    """{"PG": 1, "UT": 3} (usr.leagues.roster_slots) -> {0: 1, 11: 3}."""
    out: dict[int, int] = {}
    for name, count in (named or {}).items():
        slot_id = sport.slot_ids.get(name)
        if slot_id is not None:
            out[slot_id] = int(count or 0)
    return out


def _entry_player(entry: dict) -> dict:
    pool = entry.get("playerPoolEntry") or {}
    return pool.get("player") or entry.get("player") or {}


def parse_espn_lineup(
    payload: dict,
    *,
    team_name: str,
    espn_team_id: Optional[int] = None,
    swid: Optional[str] = None,
    fallback_slot_counts: Optional[Mapping[str, int]] = None,
    sport: Sport = NBA,
) -> ParsedLineup:
    teams = payload.get("teams") or []
    target = find_espn_team(teams, team_name=team_name, espn_team_id=espn_team_id, swid=swid)
    resolved_by: Literal["id", "name"] = (
        "id" if target is not None and espn_team_id is not None and target.get("id") == espn_team_id else "name"
    )
    if target is None:
        raise BadRequestError("TEAM_NAME_NOT_IN_LEAGUE", f"Team '{team_name}' not found in league")

    owner_check: OwnerCheck = "unknown"
    owners = target.get("owners")
    if isinstance(owners, list) and owners:
        mine = normalize_swid(swid)
        owner_check = "ok" if mine and mine in {normalize_swid(o) for o in owners} else "not_owner"

    roster_settings = ((payload.get("settings") or {}).get("rosterSettings") or {})
    raw_counts = roster_settings.get("lineupSlotCounts") or {}
    slot_counts = {int(k): int(v or 0) for k, v in raw_counts.items()} if raw_counts \
        else slot_counts_from_names(fallback_slot_counts, sport)
    raw_limits = roster_settings.get("positionLimits") or {}
    position_limits = {int(k): int(v) for k, v in raw_limits.items() if int(v or 0) > 0}

    entries: list[ParsedEntry] = []
    for entry in (target.get("roster") or {}).get("entries") or []:
        player = _entry_player(entry)
        if not player:
            continue
        pool = entry.get("playerPoolEntry") or {}
        entries.append(ParsedEntry(
            player_id=int(player.get("id") or entry.get("playerId") or 0),
            name=player.get("fullName", "Unknown"),
            pro_team=sport.pro_teams.get(player.get("proTeamId", 0), "FA"),
            lineup_slot_id=int(entry.get("lineupSlotId", 0)),
            eligible_slot_ids=tuple(int(s) for s in player.get("eligibleSlots") or []),
            injured=bool(player.get("injured", False)),
            injury_status=espn_injury_status(player, entry),
            lineup_locked=bool(pool.get("lineupLocked", False)),
            default_position_id=int(player["defaultPositionId"]) if player.get("defaultPositionId") is not None else None,
        ))

    status = payload.get("status") or {}
    period = payload.get("scoringPeriodId") or status.get("latestScoringPeriod")
    current = status.get("latestScoringPeriod")    # never the top-level echo of a requested day
    final = status.get("finalScoringPeriod")
    return ParsedLineup(
        espn_team_id=int(target.get("id")),
        team_name=target.get("name") or team_name,
        resolved_by=resolved_by,
        scoring_period_id=int(period) if period else None,
        slot_counts=slot_counts,
        lock_type=roster_settings.get("lineupLocktimeType"),
        entries=tuple(entries),
        owner_check=owner_check,
        position_limits=position_limits,
        current_scoring_period_id=int(current) if current else None,
        final_scoring_period_id=int(final) if final else None,
        acquisitions=parse_acquisitions(payload, target),
    )


async def _with_matchup_dates(acq: Optional[AcquisitionState], payload: dict, year: int,
                              facts: SportFacts = BASKETBALL) -> Optional[AcquisitionState]:
    """The current matchup's first and last days, from the league's matchup periods and our
    calendar, and for a per-game-day limit the matchup's total (the limit for each of its days
    with games). The counts stand without them when the calendar can't say."""
    if acq is None or acq.matchup_period_id is None:
        return acq
    try:
        periods = ((payload.get("settings") or {}).get("scheduleSettings") or {}).get("matchupPeriods")
        latest = (payload.get("status") or {}).get("latestScoringPeriod")
        dates = facts.matchup_dates(periods, acq.matchup_period_id, latest)
    except Exception as exc:  # the calendar is a nicety here, never a reason to fail the read
        log.warning("lineup_matchup_dates_unavailable", matchup_period=acq.matchup_period_id, error=str(exc))
        return acq
    if not dates:
        return acq
    acq = acq.model_copy(update={"matchup_start": dates[0], "matchup_end": dates[1]})
    if acq.per != "game_day":
        return acq
    try:
        return with_game_days(acq, await matchup_game_days(year, dates[0], dates[1], facts.sport))
    except Exception as exc:  # no total: nothing is refused over it, ESPN still applies the limit
        log.warning("lineup_matchup_game_days_unavailable", matchup_period=acq.matchup_period_id, error=str(exc))
        return acq


def roster_version(scoring_period_id: Optional[int], players: list[LineupPlayer]) -> str:
    pairs = sorted(f"{p.player_id}:{p.lineup_slot_id}" for p in players)
    return hashlib.sha1(f"{scoring_period_id}|{','.join(pairs)}".encode()).hexdigest()[:16]


def slot_rows(slot_counts: Mapping[int, int], sport: Sport = NBA) -> list[LineupSlotDef]:
    """The league's slots in the order a lineup is drawn; a combo slot is there only when it is used."""
    return [LineupSlotDef(slot_id=s.id, slot=s.name, count=int(slot_counts.get(s.id, 0)))
            for s in sport.slots if s.kind != "other" and int(slot_counts.get(s.id, 0) or 0) > 0]


# ------------------------------- DB helpers (run in the executor) ------------------------------- #


async def _lookup_prices(team_id: int, league_info: LeagueInfo, espn_ids: list[int],
                         day: Optional[date]) -> Any:
    """A board's players priced by the pricing engine (`services.numbers.stream_rank.roster_prices`, Rust plan
    steps 4b and 7e): each one's per-game figure over the rest of the season and his price on the
    board's day. When the features service can't answer, only the NBA ids and the league's scale
    (points, or a category league's category value): the board is read without figures, in its own
    units (the prices sharpen a choice, never a reason to fail the read)."""
    from services.numbers import stream_rank# here: it reads daily_actions_service, which reads this module

    try:
        return await stream_rank.roster_prices(
            league_info, espn_ids, team_id=team_id, days=[day] if day is not None else [],
            context={"team_id": team_id, "caller": "lineup_read"},
        )
    except Exception as exc:
        log.warning("lineup_prices_failed", team_id=team_id, error=f"{type(exc).__name__}: {exc}")
    try:
        nba_ids = await run_db("lineup.nba_ids", facts_of(league_info).player_ids, espn_ids)
    except Exception as exc:
        log.warning("lineup_nba_ids_failed", team_id=team_id, error=str(exc))
        nba_ids = {}
    try:
        scoring = await run_db("lineup.scoring", stream_rank._scoring, league_info, team_id)
        value_kind = "cat_value" if "categories" in scoring else "fpts"
    except Exception as exc:
        log.warning("lineup_scoring_failed", team_id=team_id, error=str(exc))
        value_kind = "fpts"
    return stream_rank.RosterPrices(value_kind, nba_ids, {})


def _value_fields(player_id: int, prices: Any) -> dict[str, Any]:
    """The LineupPlayer fields that come from the pricing engine, not from ESPN (`prices`: a
    `stream_rank.RosterPrices`; None on a board read `with_values=False`, which has none)."""
    if prices is None:
        return {"nba_player_id": None, "avg_points": 0.0, "value_kind": "fpts", "value_source": None,
                "live_season": None, "live_night": None}
    per_game = prices.per_game(player_id)
    return {
        "nba_player_id": prices.nba_ids.get(player_id),
        "avg_points": float(per_game) if per_game is not None else 0.0,
        "value_kind": prices.value_kind,
        "value_source": "engine" if per_game is not None else None,
        "live_season": per_game,
        "live_night": prices.night(player_id),
    }


def _games_and_starters(facts: SportFacts, day: date) -> tuple[list[Any], Collection[int]]:
    return facts.games_on(day), facts.starters([day]).get(day, ())


def _persist_espn_team_id(team_id: int, espn_team_id: int, team_name: Optional[str] = None) -> bool:
    """Record the provider's team id (and current name) on the STORED json."""
    return persist_espn_identity(team_id, espn_team_id, team_name)


# ------------------------------- the read ------------------------------- #


async def _ask_espn(team_id: int, league_info: LeagueInfo, scoring_period_id: Optional[int]) -> dict:
    # Only this team's roster once its ESPN id is known (services.leagues.espn_trim): the whole
    # league's was 1.3 MB for a 10-team league. Asked again in full when the id is no
    # longer in the league, so the name and SWID matches still find a renamed team.
    known = [league_info.espn_team_id] if league_info.espn_team_id is not None else None
    more = facts_of(league_info).lineup_views
    ask: dict[str, Any] = {"scoring_period_id": scoring_period_id}
    if more:
        ask["headers"] = espn_trim.current_schedule()
    views = [*LINEUP_VIEWS, *more]
    payload = await EspnService.fetch_league(league_info, views, roster_for=known, **ask)
    if known and not espn_trim.rosters_included(payload, known):
        log.info("lineup_roster_filter_missed", team_id=team_id, espn_team_id=known[0])
        payload = await EspnService.fetch_league(league_info, views, **ask)
    return payload


def _used_on(payload: Mapping[str, Any], espn_team_id: int, facts: SportFacts, day: date, stat: str) -> dict[int, float]:
    """What each of a team's players has used of a limited stat on the day this read of the league is of."""
    entries = next(t for t in payload["teams"] if t.get("id") == espn_team_id)["roster"]["entries"]
    rows = ((_entry_player(e), e.get("lineupSlotId")) for e in entries)
    used = {p["id"]: used_in([facts.line(facts.counted(row, slot))], stat) for p, slot in rows
            if slot in facts.sport.active_slot_ids and (row := facts.sent_by(p).get(day)) is not None}
    return {player_id: n for player_id, n in used.items() if n}


async def _board_limit(payload: Mapping[str, Any], espn_team_id: int, facts: SportFacts, day: Optional[date],
                       todays: Callable[[], Awaitable[Mapping[str, Any]]]) -> Optional[LineupLimit]:
    """What the league's limit has left on the board's day, and all of it in a later matchup. On a later day
    of the matchup under way today's starts are gone too: they are counted on `todays` read of the league,
    since a later day's has the slots of that day."""
    settings = payload.get("settings") or {}
    most = most_of(settings, facts.sport)
    found = facts.matchup_on((settings.get("scheduleSettings") or {}).get("matchupPeriods"), day) if most and day else None
    if most is None or found is None:
        return None
    period, first, last = found
    sides = [side for m in payload.get("schedule") or [] if m.get("matchupPeriodId") == period
             for side in (m.get("home"), m.get("away")) if side and side.get("teamId") == espn_team_id]
    before, now = most.used(sides[0]) if sides else 0.0, facts.today()
    today: dict[int, float] = {}
    if day == now:
        today = _used_on(payload, espn_team_id, facts, now, most.stat)
    elif first <= now <= last:
        before += sum(_used_on(await todays(), espn_team_id, facts, now, most.stat).values())
    return LineupLimit(stat=most.stat, label=facts.sport.stats[most.stat].label, most=most.over(len(facts.days(first, last))),
                       before=before, today=sum(today.values()), today_by=today, last_day=last)


class LineupReadService:

    @staticmethod
    async def read(
        team_id: int,
        league_info: LeagueInfo,
        *,
        fallback_slot_counts: Optional[Mapping[str, int]] = None,
        now: Optional[datetime] = None,
        scoring_period_id: Optional[int] = None,
        with_values: bool = True,
        league_now: Optional[LeagueNow] = None,
    ) -> LineupState:
        """The board for ESPN's current day, or for `scoring_period_id` (today or a
        later day of the season; anything else is 400 SCORING_PERIOD_OUT_OF_RANGE).
        `with_values=False` leaves every player at no value (see `add_values`)."""
        # This is ESPN's reader; every consumer reaches it through the adapter's
        # `read_lineup`, which is where another provider's board will come from.
        if league_info.provider != FantasyProvider.ESPN:
            raise ProviderCapabilityMissing(league_info.provider, "lineup_editing")

        payload = None
        if league_now is not None:
            payload = (league_now.payload if scoring_period_id is None
                       else await league_now.day(scoring_period_id, league_info.espn_team_id))
        if payload is None:
            league_now = None
            payload = await _ask_espn(team_id, league_info, scoring_period_id)
        facts = facts_of(league_info)
        sport = facts.sport
        parsed = parse_espn_lineup(
            payload,
            sport=sport,
            team_name=league_info.team_name,
            espn_team_id=league_info.espn_team_id,
            swid=league_info.swid,
            fallback_slot_counts=fallback_slot_counts,
        )
        if parsed.resolved_by == "name":
            log.info("lineup_team_resolved_by_name", team_id=team_id, espn_team_id=parsed.espn_team_id)

        now_et = (now or datetime.now(EASTERN)).astimezone(EASTERN)
        if scoring_period_id is None:
            period, source, nba_date = LineupReadService._resolve_period(parsed.scoring_period_id, facts)
            current = period
        else:
            # The payload's top-level period is the echo of our request; today is in `status`.
            current, source, today = LineupReadService._resolve_period(parsed.current_scoring_period_id, facts)
            period, nba_date = LineupReadService._requested_period(
                scoring_period_id, current, today, parsed.final_scoring_period_id, facts)

        team_game_map: dict[str, Any] = {}
        starters: Collection[int] = ()
        first_tip: Optional[datetime] = None
        if nba_date is not None:
            games, starters = await run_db("lineup.games", _games_and_starters, facts, nba_date)
            _, team_game_map = index_games(games)
            first_tip = min((tip for g in games if (tip := starts_at(g, nba_date)) is not None), default=None)

        prices = None
        if with_values:
            prices = await _lookup_prices(team_id, league_info, [e.player_id for e in parsed.entries], nba_date)

        players: list[LineupPlayer] = []
        for e in parsed.entries:
            game = team_game_map.get(e.pro_team)
            opponent = game_time = None
            started = False
            if game is not None:
                opponent = opponent_of(e.pro_team, game)
                if (tip := starts_at(game, nba_date)) is not None:
                    game_time = tip.strftime("%H:%M")
                    started = tip <= now_et
            is_out = (e.injury_status or "ACTIVE").upper() in OUT_STATUSES
            players.append(LineupPlayer(
                player_id=e.player_id,
                name=e.name,
                team=e.pro_team,
                lineup_slot_id=e.lineup_slot_id,
                lineup_slot=sport.slot_names.get(e.lineup_slot_id, str(e.lineup_slot_id)),
                eligible_slot_ids=list(e.eligible_slot_ids),
                eligible_slots=[sport.slot_names.get(s, str(s)) for s in e.eligible_slot_ids],
                injured=e.injured,
                injury_status=e.injury_status if e.injury_status and e.injury_status != "ACTIVE" else None,
                default_position_id=e.default_position_id,
                lineup_locked=e.lineup_locked,
                has_game_today=game is not None,
                opponent=opponent,
                game_time_et=game_time,
                game_date=game_date(e.pro_team, team_game_map, nba_date),
                starts=e.player_id in starters,         # a sport that names them knows a player by ESPN's id
                game_started=started,
                locked=e.lineup_locked or started,
                playable=game is not None and not is_out,
                **_value_fields(e.player_id, prices),
            ))

        can_write, reason = LineupReadService._write_gate(league_info, period, parsed)
        state = LineupState(
            provider=league_info.provider,
            sport=sport.key,
            team_name=parsed.team_name,
            espn_team_id=parsed.espn_team_id,
            nba_date=nba_date.isoformat() if nba_date else None,
            scoring_period_id=period,
            scoring_period_source=source,
            current_scoring_period_id=current,
            final_scoring_period_id=parsed.final_scoring_period_id,
            first_game_time_et=first_tip.strftime("%H:%M") if first_tip else None,
            first_game_date=first_tip.date().isoformat() if first_tip and first_tip.date() != nba_date else None,
            slot_counts={str(k): v for k, v in sorted(parsed.slot_counts.items())},
            slots=slot_rows(parsed.slot_counts, sport),
            position_limits={str(k): v for k, v in sorted(parsed.position_limits.items())},
            lock_type=parsed.lock_type,
            players=players,
            can_write=can_write,
            write_blocked_reason=reason,
            roster_version=roster_version(period, players),
            fetched_at=(league_now.checked_at.astimezone(EASTERN) if league_now is not None else now_et)
            .isoformat(timespec="seconds"),
            acquisitions=await _with_matchup_dates(parsed.acquisitions, payload, league_info.year, facts),
            limit=await _board_limit(payload, parsed.espn_team_id, facts, nba_date,
                                     lambda: _ask_espn(team_id, league_info, current)),
        )

        renamed = (league_info.team_name or "").strip() != (parsed.team_name or "").strip()
        if league_info.espn_team_id != parsed.espn_team_id or renamed:
            try:
                if await run_db("teams.persist_espn_team_id", _persist_espn_team_id, team_id, parsed.espn_team_id,
                                parsed.team_name):
                    log.info("lineup_espn_team_id_learned", team_id=team_id, espn_team_id=parsed.espn_team_id)
            except Exception as exc:
                log.warning("lineup_espn_team_id_persist_failed", team_id=team_id, error=str(exc))
        return state

    @staticmethod
    async def add_values(team_id: int, league_info: LeagueInfo, state: LineupState) -> LineupState:
        """A board read `with_values=False`, with the prices a full read gives it: the
        same lookup and the same fields; everything ESPN said is left as it was."""
        day = date.fromisoformat(state.nba_date) if state.nba_date else None
        prices = await _lookup_prices(team_id, league_info, [p.player_id for p in state.players], day)
        players = [p.model_copy(update=_value_fields(p.player_id, prices)) for p in state.players]
        return state.model_copy(update={"players": players})

    @staticmethod
    def _resolve_period(provider_period: Optional[int], facts: SportFacts = BASKETBALL):
        """(scoring_period_id, source, nba_date) — ESPN's period first, the calendar second."""
        fantasy_today = facts.today()
        calendar_period = facts.period_of(fantasy_today)
        if provider_period:
            if calendar_period and calendar_period != provider_period:
                log.info("lineup_period_mismatch", provider=provider_period, calendar=calendar_period)
            try:
                nba_date = facts.day_of(provider_period)
            except Exception:
                nba_date = fantasy_today
            return provider_period, "provider", nba_date
        if calendar_period:
            return calendar_period, "calendar", fantasy_today
        return None, "none", None

    @staticmethod
    def _requested_period(
        requested: int, current: Optional[int], today: Optional[date], final: Optional[int],
        facts: SportFacts = BASKETBALL,
    ) -> tuple[int, Optional[date]]:
        """(scoring_period_id, nba_date) for a day the caller asked for.

        ESPN answers 200 for any number (a past day's lineup, a full roster for
        days past the season), so the bounds are ours: today through `finalScoringPeriod`,
        and only today when ESPN does not report that last day.
        """
        if current is None:
            reason = "ESPN reports no current day for this league"
        elif requested < current:
            reason = f"ESPN day {requested} has passed; today is day {current}"
        elif final is None and requested > current:
            reason = f"ESPN did not report the season's last day, so only today (day {current}) can be read"
        elif final and requested > final:
            reason = f"ESPN day {requested} is after the season's last day ({final})"
        else:
            reason = None
        if reason:
            raise BadRequestError("SCORING_PERIOD_OUT_OF_RANGE", reason)
        try:
            nba_date = facts.day_of(requested)
        except Exception:
            nba_date = today + timedelta(days=requested - current) if today else None
        return requested, nba_date

    @staticmethod
    def _write_gate(league_info: LeagueInfo, period: Optional[int], parsed: ParsedLineup) -> tuple[bool, Optional[WriteBlockedReason]]:
        if league_info.provider != FantasyProvider.ESPN:
            return False, "provider_not_supported"
        if not espn_capabilities(league_info.sport).lineup_write:
            return False, "sport_not_supported"
        if not (league_info.espn_s2 and league_info.swid):
            return False, "no_credentials"
        if not settings.roster_writes_enabled:
            return False, "writes_disabled"
        if period is None:
            return False, "no_scoring_period"
        if parsed.owner_check == "not_owner":
            return False, "not_team_owner"
        if not parsed.espn_team_id:
            return False, "team_id_unresolved"
        return True, None
