"""
Daily actions: today's recommended roster moves for a saved team, in one read.

    GET /teams/{id}/actions  ->  DailyActionsService.read

One ESPN board read (`LineupReadService.read`), the fill-only plan and IR housekeeping,
both planned on the engine's prices for the day by the features service (`services.moves.day_plan`;
a 503 when it can't), and a daily streamer swap over the free-agent pool
(`StreamerService.find_streamers`, daily mode; the swap is the features service's too,
`services.numbers.stream_rank.swap`) become one ordered list of rows,
each carrying exactly what the client stages: the lineup moves, or the pickup and
the player to drop. Every row is judged against the CURRENT board so each can be
staged on its own; the client re-reads after any write. Never writes.

The fill reads our availability verdicts for today (services/nba/availability_service.py)
in place of ESPN's status, so a starter we have ruled out or doubtful before ESPN says
so is benched for a bench player with a game: that row is a `scratch` ("ruled out,
swap available"), first in the list. IR stays on ESPN's injury flag, which is what
ESPN lets onto IR.

IR wins over a start: an injured player who sits today goes to IR
while it has an open seat, and the fill doesn't also start him, since the roster spot that frees
for a pickup is worth more than the slim chance he plays. With IR full there is no IR row, and the
fill starts him over a player without a game (free, in case he is cleared late). A player the fill
counts on today (a game, and healthy or questionable by our verdict or ESPN's) gets no IR row.

The pickup row is a streaming move, not an upgrade engine: the player to drop is
the lowest-value roster player with no game today, the pickup is the day's best
free agent, and the value comparison only checks that the two are comparable.
Two clocks say "today" — ESPN's scoring period for the board, the 3 AM ET rule
for the streamer pool — so the swap is offered only when both agree on the date.

No pickup is offered once the league's adds are used up (`acquisitions.budget_block`
for the board's day): the matchup's, counting the team's pickups still to be made in it
(a stream lane's, a scheduled one, Dime's), or the season's. The list says why
(`adds_blocked`) in place of the row, and the Act pass keeps an open spot open on it. Nor is one
offered after the day's first tip-off (`tipped`): ESPN counts an add made then from tomorrow, so it
wouldn't play the game it is for.

Each side is priced on the window its decision is about (the Live rankings plan,
step 8; the pricing engine's prices, `services.numbers.stream_rank`). A drop cannot be taken back, so the player given up
is weighed at his rest-of-season price: a slow fortnight or a week on the injury
report barely moves it. The pickup is here for tonight, so he is weighed at what he
is expected to score tonight, his role and his chance of playing included.

A player the engine doesn't price (not on an NBA roster, no game left this season) is never the
drop: no stored average or projection stands in for the price (Rust plan step 7e, `weigh_drop`).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import TYPE_CHECKING, Collection, Mapping, NamedTuple, Optional, Sequence

from cv_core.nba_calendar import EASTERN
from cv_core.notifications import VERDICT_SOURCES

from cv_core.logging import get_logger
from cv_core.sports import sport_of
from db.base import run_db
from schemas.common import ApiStatus, LeagueInfo
from schemas.daily_actions import (
    DailyAction,
    DailyActionPlayer,
    DailyActionTransaction,
    DailyActionsData,
    DailyActionsResp,
)
from schemas.availability import Verdict
from schemas.lineup_editor import LineupPlayer, LineupState
from schemas.streamer import StreamerData, StreamerMode, StreamerPlayerResp
from cv_core import schedule_service
from services.moves import day_plan, flagged_drops, roster_protection, steering
from services.leagues.acquisitions import budget_block
from services.nba.availability_service import SITS, AvailabilityService, planner_verdicts
from services.moves.lineup_editor_service import (
    _clock,
    _roster_slots,
    _slot_name,
    move_results,
    planner_players,
    slot_counts_of,
    unfilled_results,
)
from services.leagues.lineup_planner import IR_SLOT_ID, IrAction, Move, Plan
from services.sports import BASKETBALL, facts_of
from services.leagues.matchup_days import index_games
from services.leagues.providers import get_provider_adapter, unavailable_message
from services.numbers.streamer_service import StreamerService

if TYPE_CHECKING:
    from services.leagues.league_reader import LeagueNow

log = get_logger("daily_actions")
# The drop candidate is "streamable" only when the day's pool holds a comparable player.
# Why no pickup is offered once the day's first game has started, as `budget_block` says its own
TIPPED_ADDS = "Today's games have started, so an add made now counts from tomorrow"
STREAMABLE_RATIO = 0.85
DEFAULT_FA_COUNT = 100
# The features service's swap still takes a sample floor (`SwapAsk.min_games`); with no samples
# sent it never applies (step 7e).
MIN_SAMPLE_GAMES = 3
KIND_ORDER = {"scratch": -1, "ir_out": 0, "ir_in": 1, "start": 2, "add_drop": 3, "add": 3}
ROSTER_FULL_DETAIL = "Roster full — drop a player first"


# What a drop candidate's weighed value is (`DropValue.basis`)
AVERAGE = "average"                       # the board's per-game figure (the prices couldn't be read)
SEASON = "season"                         # his rest-of-season price off the pricing engine


@dataclass(frozen=True)
class DropEvidence:
    """The drop candidates' rest-of-season prices off the pricing engine, by ESPN id: expected
    points per game on his team's schedule (`services.numbers.stream_rank.season_prices`, the board's
    `live_season`); absent = not priced."""
    season: Mapping[int, float] = field(default_factory=dict)


class DropValue(NamedTuple):
    value: float
    season: bool = False                  # his rest-of-season price off the pricing engine

    @property
    def basis(self) -> str:
        return SEASON if self.season else AVERAGE

    @property
    def words(self) -> str:
        """The value as a row says it: "18.2 rest of season", "24.5"."""
        return f"{self.value:.1f}" + (" rest of season" if self.season else "")


@dataclass(frozen=True)
class TransactionSuggestion:
    pickup: StreamerPlayerResp
    drop: Optional[LineupPlayer]          # None when a roster seat is open
    drop_value: Optional[DropValue] = None


def pickup_words(s: StreamerPlayerResp) -> str:
    """The pickup's value as a row says it: "24.1 tonight", "21.3 avg", "—"."""
    if s.live_day is not None:
        return f"{s.live_day:.1f} tonight"
    return f"{s.avg_points_last_n:.1f} avg" if s.avg_points_last_n is not None else "—"


# ------------------------------- pure ------------------------------- #


def chains_of(moves: Sequence[Move]) -> list[list[Move]]:
    """The flat fill plan as [start, shifts..., bench?] chains — exact, because
    the features service emits exactly that sequence per filler."""
    chains: list[list[Move]] = []
    for m in moves:
        if m.role == "start" or not chains:
            chains.append([m])
        else:
            chains[-1].append(m)
    return chains


def open_spots(state: LineupState) -> int:
    """Roster spots a pickup can take without a drop: the non-IR seats less the players off IR.
    An empty IR seat is not a seat for a healthy player, and the bench absorbs an add even when
    its own slot count is full (ESPN parks the pickup there rather than in an open active slot
    he is not eligible for)."""
    counts = slot_counts_of(state)
    seats = sum(v for k, v in counts.items() if k != IR_SLOT_ID)
    off_ir = sum(1 for p in state.players if p.lineup_slot_id != IR_SLOT_ID)
    return max(0, seats - off_ir)


def has_open_seat(state: LineupState) -> bool:
    """ESPN's roster limit as the add/drop needs it: the players off IR must number fewer
    than the non-IR seats (`open_spots`)."""
    return open_spots(state) > 0


def drop_candidates(state: LineupState, ir_eligible: Mapping[int, bool],
                    protected: Collection[int] = ()) -> list[LineupPlayer]:
    """Who the swap may drop: idle today, unlocked, off IR and not headed there, and not one the
    user protected (`protected`, ESPN ids: the roster lock)."""
    return [p for p in state.players
            if not p.locked and p.lineup_slot_id != IR_SLOT_ID and p.player_id not in protected
            and not ir_eligible.get(p.player_id, False) and not p.has_game_today]


def weigh_drop(player_id: int, avg_points: float, value_source: Optional[str],
               evidence: Optional[DropEvidence]) -> Optional[DropValue]:
    """What a drop candidate is weighed at; None = unknown, so never the drop.

    His rest-of-season price off the pricing engine (`evidence.season`): a drop is priced on the
    season whatever the pickup is priced on. A player it doesn't price is unknown: no stored
    average or projection stands in (step 7e). Without the prices (`evidence` None, as on a Yahoo
    roster) the board's per-game figure stands, and it is the same rest-of-season price when the
    engine set it (`value_source` "engine"), so it weighs as one; a player with none is unknown.

    `player_id` is the key `evidence` is read by (the ESPN id on a board)."""
    if evidence is None:
        return DropValue(avg_points, value_source == "engine") if value_source is not None else None
    season = evidence.season.get(player_id)
    return DropValue(season, True) if season is not None else None


def _of_roster(p: LineupPlayer) -> DailyActionPlayer:
    return DailyActionPlayer(
        player_id=p.player_id, nba_player_id=p.nba_player_id, name=p.name, team=p.team,
        injury_status=p.injury_status, lineup_slot_id=p.lineup_slot_id, lineup_slot=p.lineup_slot,
        avg_points=p.avg_points,
    )


def _of_pickup(s: StreamerPlayerResp) -> DailyActionPlayer:
    return DailyActionPlayer(
        player_id=s.player_id, nba_player_id=s.nba_player_id, name=s.name, team=s.team,
        injury_status=s.injury_status, avg_points=s.avg_points_last_n,
    )


def build_actions(
    state: LineupState,
    fill: Plan,
    ir: Sequence[IrAction],
    suggestion: Optional[TransactionSuggestion],
    *,
    pickup_game: Optional[tuple[str, Optional[str]]] = None,   # ("vs LAL · 7:30 PM", "19:30")
    drop_next: Optional[str] = None,                           # "next plays Thu"
    verdicts: Optional[Mapping[int, Verdict]] = None,          # today's, by NBA id
) -> list[DailyAction]:
    """Rows, copy and order: a starter we ruled out first, then IR housekeeping, then starts by
    tip-off, the pickup last."""
    by_id = {p.player_id: p for p in state.players}
    ruled, sport = verdicts or {}, sport_of(state)
    out: list[DailyAction] = []

    for action in ir:
        p = by_id[action.player_id]
        m = action.move
        if action.kind == "ir_in" and m is not None:
            out.append(DailyAction(
                id=f"ir_in:{p.player_id}", kind="ir_in", title=f"Move {p.name} to IR",
                detail=f"{m.note} · frees {p.lineup_slot}", player=_of_roster(p),
                moves=move_results([m], state), game_time_et=p.game_time_et, game_date=p.game_date,
            ))
        elif m is not None:
            out.append(DailyAction(
                id=f"ir_out:{p.player_id}", kind="ir_out", title=f"Move {p.name} off IR",
                detail=f"Healthy · to {_slot_name(m.to_slot_id, sport)}", player=_of_roster(p),
                moves=move_results([m], state), game_time_et=p.game_time_et, game_date=p.game_date,
            ))
        else:
            out.append(DailyAction(
                id=f"ir_out:{p.player_id}", kind="ir_out", title=f"Move {p.name} off IR",
                detail=ROSTER_FULL_DETAIL, player=_of_roster(p), blocked_reason="roster_full",
                game_time_et=p.game_time_et, game_date=p.game_date,
            ))

    for chain in chains_of(list(fill.moves)):
        start = chain[0]
        filler = by_id[start.player_id]
        bench = next((x for x in chain if x.role == "bench"), None)
        evicted = by_id.get(bench.player_id) if bench is not None else None
        detail = " · ".join(x for x in (start.note, _slot_name(start.to_slot_id, sport)) if x)
        verdict = ruled.get(evicted.nba_player_id) if evicted is not None and evicted.nba_player_id else None
        if evicted is not None and verdict is not None and verdict.verdict in SITS:
            why = ", ".join(x for x in (verdict.reason, f"per {VERDICT_SOURCES.get(verdict.decided_by or '', 'our sources')}")
                            if x)
            out.append(DailyAction(
                id=f"scratch:{filler.player_id}", kind="scratch",
                title=f"{evicted.name} ruled {verdict.verdict}: start {filler.name}",
                detail=" · ".join(x for x in (detail, why) if x) or None,
                player=_of_roster(filler), counterpart=_of_roster(evicted),
                moves=move_results(chain, state), game_time_et=filler.game_time_et, game_date=filler.game_date,
            ))
            continue
        if evicted is not None and bench is not None:
            detail += f" over {evicted.name} ({bench.note})"
        out.append(DailyAction(
            id=f"start:{filler.player_id}", kind="start", title=f"Start {filler.name}", detail=detail or None,
            player=_of_roster(filler), counterpart=_of_roster(evicted) if evicted is not None else None,
            moves=move_results(chain, state), game_time_et=filler.game_time_et, game_date=filler.game_date,
        ))

    if suggestion is not None:
        pick = suggestion.pickup
        label, tip = pickup_game or (None, None)
        plays = f"{pick.name} plays tonight" + (f" {label}" if label else "")
        if suggestion.drop is None:
            out.append(DailyAction(
                id=f"add:{pick.player_id}", kind="add", title=f"Pick up {pick.name}",
                detail=f"Open roster seat · {plays} · {pickup_words(pick)}", player=_of_pickup(pick),
                transaction=DailyActionTransaction(pickup=pick, drop_player_id=None), game_time_et=tip,
            ))
        else:
            drop = suggestion.drop
            idle = f"{drop.name} has no game today" + (f" ({drop_next})" if drop_next else "")
            weighed = suggestion.drop_value or DropValue(drop.avg_points)
            if pick.live_day is not None or weighed.season:
                # a live price on either side: say what each figure is
                dropped = weighed.words if weighed.basis != AVERAGE else f"{weighed.value:.1f} avg"
                value = pickup_words(pick)
            else:
                dropped = weighed.words
                value = f"{pick.avg_points_last_n:.1f}" if pick.avg_points_last_n is not None else "—"
            out.append(DailyAction(
                id=f"add_drop:{pick.player_id}:{drop.player_id}", kind="add_drop",
                title=f"Drop {drop.name}, pick up {pick.name}",
                detail=f"{idle} · {plays} · {dropped} vs {value}",
                player=_of_pickup(pick), counterpart=_of_roster(drop),
                transaction=DailyActionTransaction(pickup=pick, drop_player_id=drop.player_id), game_time_et=tip,
            ))

    out.sort(key=lambda a: (KIND_ORDER[a.kind], a.game_date or "", a.game_time_et or "99:99", a.player.name))
    return out


# ------------------------------- lookups (failure-tolerant) ------------------------------- #


async def _verdicts_for(team_id: int, state: LineupState, today: Optional[date]) -> dict[int, Verdict]:
    """Today's verdicts on the board's players, by NBA id; none when they can't be read (ESPN's
    statuses stand)."""
    ids = [p.nba_player_id for p in state.players if p.nba_player_id is not None]
    if today is None or not ids:
        return {}
    try:
        found = await AvailabilityService.today(ids, today)
    except Exception as exc:  # the verdicts sharpen the rows; without them the rows are ESPN's
        log.warning("daily_actions_verdicts_failed", team_id=team_id, error=f"{type(exc).__name__}: {exc}")
        return {}
    return {v.nba_player_id: v for v in found}



async def season_prices(league_info: LeagueInfo, espn_ids: Sequence[int], *,
                        context: Optional[Mapping[str, object]] = None) -> dict[int, float]:
    """Each player's rest-of-season price off the pricing engine, by ESPN id (`DropEvidence.season`,
    `services.numbers.stream_rank.season_prices`); {} when the features service can't answer (logged), and
    the drop is weighed on the board's values."""
    from services.numbers import stream_rank# here: it reads this module's rules
    from services.leagues.providers.identity import nba_ids_by_espn_id

    try:
        ids = sorted({int(e) for e in espn_ids})
        nba_ids = await run_db("drop.nba_ids", nba_ids_by_espn_id, ids) if ids else {}
        return await stream_rank.season_prices(league_info, nba_ids, context=context)
    except Exception as exc:
        log.warning("drop_season_prices_failed", error=f"{type(exc).__name__}: {exc}", **(context or {}))
        return {}


def drop_evidence(candidates: Sequence[LineupPlayer]) -> DropEvidence:
    """The candidates' rest-of-season prices: the board's own (`LineupPlayer.live_season`, the
    pricing engine's). A candidate the board couldn't price has none, so he is never the drop."""
    return DropEvidence(season={p.player_id: p.live_season for p in candidates if p.live_season is not None})


async def _pickup_game(pick: StreamerPlayerResp, nba_date: date) -> Optional[tuple[str, Optional[str]]]:
    """("vs LAL · 7:30 PM", "19:30") for the pickup's game today; None when unknown, never a failure."""
    try:
        games = await run_db("daily_actions.games", BASKETBALL.games_on, nba_date)
        _, by_team = index_games(games)
    except Exception as exc:
        log.warning("daily_actions_games_lookup_failed", error=str(exc))
        return None
    game = by_team.get(pick.team)
    if game is None:
        return None
    opponent = f"vs {game.away_team_id}" if game.home_team_id == pick.team else f"@ {game.home_team_id}"
    hhmm = game.start_time_et.strftime("%H:%M") if game.start_time_et else None
    when = _clock(hhmm)
    return (f"{opponent}{' · ' + when if when else ''}", hhmm)


def _next_game_label(team: str, pool: StreamerData, streamer_day: date) -> Optional[str]:
    """"next plays Thu" / "no more games this week" for the drop candidate; None when the calendar cannot say."""
    try:
        days = schedule_service.get_remaining_game_days(team, streamer_day)
    except Exception as exc:
        log.warning("daily_actions_calendar_failed", team=team, error=str(exc))
        return None
    today = pool.target_day or 0
    later = [d for d in days if d > today]
    if not later:
        return "no more games this week"
    return f"next plays {(pool.start_date + timedelta(days=min(later))).strftime('%a')}"


def _pending_days(team_id: int) -> list[date]:
    from db.models.scheduled_pickups import ScheduledPickup as Row
    return [r.nba_date for r in Row.select(Row.nba_date)
            .where((Row.team == team_id) & (Row.status == "pending"))]


async def _pending_pickup_days(team_id: int) -> list[date]:
    """The days of the team's pickups still to be made (each takes one of the league's adds on its
    day); none when they can't be read, so the counter alone decides."""
    try:
        return await run_db("daily_actions.pending_pickups", _pending_days, team_id)
    except Exception as exc:
        log.warning("daily_actions_pending_pickups_failed", team_id=team_id, error=str(exc))
        return []


async def _answer(value):
    """An awaitable of `value`, for a lookup a read skips inside an `asyncio.gather`."""
    return value


# ------------------------------- service ------------------------------- #


def _now() -> datetime:
    return datetime.now(timezone.utc)


def tipped(state: LineupState, now: datetime) -> bool:
    """The board's day has passed its first tip-off (no tip known: not tipped)."""
    if not state.nba_date or not state.first_game_time_et:
        return False
    tip = EASTERN.localize(datetime.combine(date.fromisoformat(state.nba_date),
                                            time.fromisoformat(state.first_game_time_et)))
    return now >= tip


class DailyActionsService:

    @staticmethod
    async def _lineup_only(team, league_info: LeagueInfo, adapter, league_now: Optional[LeagueNow]) -> DailyActionsResp:
        """The list in a sport whose pickups, holds and verdicts are still to come: the lineup's moves
        and IR's, on ESPN's own statuses."""
        state: LineupState = await adapter.read_lineup(
            team.team_id, league_info, fallback_slot_counts=_roster_slots(team), league_now=league_now)
        fill, ir = Plan((), (), "no lineup day"), []
        if state.nba_date:
            planned = await day_plan.plan(state, league_info, fill="espn", ir_first_=True, ir="espn",
                                          context={"team_id": team.team_id, "caller": "daily_actions"})
            fill, ir = planned.fill, list(planned.ir or ())
        actions = build_actions(state, fill, ir, None)
        return DailyActionsResp(
            status=ApiStatus.SUCCESS, message=f"{len(actions)} action(s)" if actions else "All set",
            data=DailyActionsData(
                lineup=state, roster_version=state.roster_version, scoring_period_id=state.scoring_period_id,
                nba_date=state.nba_date, can_write=state.can_write, write_blocked_reason=state.write_blocked_reason,
                value_kind=state.players[0].value_kind if state.players else "fpts",
                unfilled=unfilled_results(fill, sport_of(state)), actions=actions))

    @staticmethod
    async def read(team, league_info: LeagueInfo, *, fa_count: int = DEFAULT_FA_COUNT,
                   ratio: float = STREAMABLE_RATIO, league_now: Optional[LeagueNow] = None) -> DailyActionsResp:
        """`league_now`: the league from our own copy (services/leagues/league_reader.py), for a caller that has read it."""
        adapter = get_provider_adapter(league_info.provider)
        if not adapter.capabilities(league_info).lineup_read:
            return DailyActionsResp(status=ApiStatus.SUCCESS,
                                    message=unavailable_message("daily_actions", league_info.provider),
                                    data=DailyActionsData(can_write=False, write_blocked_reason="provider_not_supported"))

        if facts_of(league_info) is not BASKETBALL:
            return await DailyActionsService._lineup_only(team, league_info, adapter, league_now)

        board, pool, pending = await asyncio.gather(
            adapter.read_lineup(team.team_id, league_info, fallback_slot_counts=_roster_slots(team), league_now=league_now),
            StreamerService.find_streamers(
                league_info, fa_count=fa_count, exclude_injured=True, b2b_only=False,
                mode=StreamerMode.DAILY, target_day=None, avg_days=7, team_id=team.team_id,
                league_now=league_now,
            ),
            _pending_pickup_days(team.team_id),
            return_exceptions=True,
        )
        if isinstance(board, BaseException):
            raise board
        state: LineupState = board

        pool_data: Optional[StreamerData] = None
        streamers_error: Optional[str] = None
        if isinstance(pool, BaseException):
            streamers_error = str(pool) or type(pool).__name__
            log.warning("daily_actions_streamers_failed", team_id=team.team_id, error=streamers_error)
        else:
            pool_data = pool.data   # None = no matchup on the calendar: an empty pool, not a failure

        players = planner_players(state)
        today = date.fromisoformat(state.nba_date) if state.nba_date else None
        value_kind = state.players[0].value_kind if state.players else "fpts"
        # No adds left for tonight (the matchup's or the season's, the pickups still to be made
        # counted): no pickup row, whatever the pool holds
        adds_blocked = (budget_block(state.acquisitions, today, pending=pending if isinstance(pending, list) else [])
                        if today is not None else None)
        if adds_blocked is None and tipped(state, _now()):
            adds_blocked = TIPPED_ADDS

        # The pool suggests a move only when it is for the board's day and in its value kind, and an add can count
        board_day = today
        pool_fits = False
        if pool_data is not None:
            streamer_day = pool_data.start_date + timedelta(days=pool_data.target_day or 0)
            if board_day != streamer_day:
                streamers_error = "day_mismatch"
                log.info("daily_actions_day_mismatch", team_id=team.team_id, board=state.nba_date,
                         streamers=streamer_day.isoformat())
            elif pool_data.value_kind != value_kind:
                streamers_error = "value_kind_mismatch"
            else:
                pool_fits = adds_blocked is None

        # Three independent lookups, none of which raises (each logs a failure and answers
        # empty): read them together rather than one after another
        verdicts, holds, protected = await asyncio.gather(
            _verdicts_for(team.team_id, state, today),
            steering.holds_for(team.team_id, today) if today else _answer([]),
            # Never a protected player as the drop (no drop of one is ever sent: services/moves/move_door.py)
            roster_protection.ids_soft(team.team_id) if pool_fits else _answer(frozenset()),
        )
        # The fill as auto-lineup will make it, with Dime's holds (services/moves/steering.py), over our
        # verdicts; IR on ESPN's own statuses, for the players who sit today. IR wins: the fill
        # doesn't start a bench player headed there. Planned on the engine's prices for the day
        # (services/moves/day_plan.py; the team waits for the next run when the features service can't)
        # A player a move made after today's tip drops stays where ESPN has him: no lineup move and
        # no suggested drop names him
        held = await flagged_drops.held_board(team.team_id, league_info, state, slots=_roster_slots(team),
                                               league_now=league_now)
        if today is None:
            # A board with no game day (ESPN names no scoring period, off the season): nothing to
            # plan, so it reads with no lineup actions
            fill, ir = Plan((), (), "no game day"), []
        else:
            planned = await day_plan.plan(
                held, league_info, day=today,
                verdicts=planner_verdicts(list(verdicts.values()), today) if verdicts else None,
                holds=holds, fill="verdicts", ir_first_=True, ir="verdicts",
                context={"team_id": team.team_id, "caller": "daily_actions"},
            )
            fill, ir = planned.fill, list(planned.ir or ())

        suggestion: Optional[TransactionSuggestion] = None
        pickup_game: Optional[tuple[str, Optional[str]]] = None
        drop_next: Optional[str] = None
        if pool_fits:
            ir_eligible = {p.player_id: p.ir_eligible for p in players}
            candidates = [] if has_open_seat(state) else drop_candidates(held, ir_eligible, protected)
            evidence = drop_evidence(candidates) if candidates else None
            # On the engine's prices (services/numbers/stream_rank.py: the pickup at tonight's expected
            # points, the drop at his rest-of-season price); raises when the service can't answer
            from services.numbers import stream_rank# here: it reads this module's rules

            suggestion = await stream_rank.swap(
                held, pool_data, league_info, team_id=team.team_id, ir_eligible=ir_eligible, evidence=evidence,
                protected=protected, ratio=ratio, context={"caller": "daily_actions"},
            )
            if suggestion is not None and board_day is not None:
                pickup_game = await _pickup_game(suggestion.pickup, board_day)
                if suggestion.drop is not None:
                    drop_next = _next_game_label(suggestion.drop.team, pool_data, streamer_day)

        actions = build_actions(state, fill, ir, suggestion, pickup_game=pickup_game, drop_next=drop_next,
                                verdicts=verdicts)
        message = f"{len(actions)} action(s) today" if actions else "All set for today"
        return DailyActionsResp(status=ApiStatus.SUCCESS, message=message, data=DailyActionsData(
            lineup=state, roster_version=state.roster_version, scoring_period_id=state.scoring_period_id,
            nba_date=state.nba_date, can_write=state.can_write, write_blocked_reason=state.write_blocked_reason,
            value_kind=value_kind, unfilled=unfilled_results(fill, sport_of(state)), actions=actions,
            streamers_error=streamers_error, adds_blocked=adds_blocked,
        ))
