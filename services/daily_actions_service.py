"""
Daily actions: today's recommended roster moves for a saved team, in one read.

    GET /teams/{id}/actions  ->  DailyActionsService.read

One ESPN board read (`LineupReadService.read`), the fill-only plan (`plan_fill`),
IR housekeeping (`plan_ir`), both planned on the engine's prices for the day by the
features service (`services.day_plan`, the Python planner when it can't), and a daily
streamer swap over the free-agent pool
(`StreamerService.find_streamers`, daily mode) become one ordered list of rows,
each carrying exactly what the client stages: the lineup moves, or the pickup and
the player to drop. Every row is judged against the CURRENT board so each can be
staged on its own; the client re-reads after any write. Never writes.

The fill reads our availability verdicts for today (services/availability_service.py)
in place of ESPN's status, so a starter we have ruled out or doubtful before ESPN says
so is benched for a bench player with a game: that row is a `scratch` ("ruled out,
swap available"), first in the list. IR stays on ESPN's injury flag, which is what
ESPN lets onto IR.

IR wins over a start (`lineup_planner.ir_first`): an injured player who sits today goes to IR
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
(`adds_blocked`) in place of the row, and the Act pass keeps an open spot open on it.

Each side is priced on the window its decision is about (the Live rankings plan,
step 8; `services.live_prices`). A drop cannot be taken back, so the player given up
is weighed at his rest-of-season price: a slow fortnight or a week on the injury
report barely moves it. The pickup is here for tonight, so he is weighed at what he
is expected to score tonight, his role and his chance of playing included.

Where the live projection has no price (a category league, a player it does not
carry, a morning it did not run) the rule is the one it was. A drop candidate's
value is then the board's recent average only when that average rests on a real
sample; a player with no games behind it (back from a lost season, a rookie before
his debut) or only a couple is weighed at his season projection instead
(`drop_value`), and one we know nothing about is never the drop. The pickup is the
first the daily search lists, at his recent average.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Collection, Mapping, NamedTuple, Optional, Sequence

from core.logging import get_logger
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
from services import day_plan, live_price_service, roster_protection, schedule_service, steering
from services.acquisitions import budget_block
from services.availability_service import SITS, SOURCE_WORDS, AvailabilityService, planner_verdicts
from services.espn_service import EspnService
from services.lineup_editor_service import (
    _clock,
    _roster_slots,
    _slot_name,
    move_results,
    planner_players,
    slot_counts_of,
    unfilled_results,
)
from services.lineup_planner import IR_SLOT_ID, IrAction, Move, Plan
from services.lineup_read_service import LineupReadService, _games_on  # noqa: F401  (tests stand in for its read here)
from services.matchup_days import index_games
from services.player_value_service import PlayerValueService
from services.providers import get_provider_adapter, unavailable_message
from services.streamer_service import StreamerService

log = get_logger("daily_actions")
# The drop candidate is "streamable" only when the day's pool holds a comparable player.
STREAMABLE_RATIO = 0.85
DEFAULT_FA_COUNT = 100
# A recent average on fewer games than this is no reason to drop a player.
MIN_SAMPLE_GAMES = 3
# The rolling window the board's values come from (`PlayerValueService.avg_points_for`'s default).
BOARD_WINDOW_DAYS = 14
KIND_ORDER = {"scratch": -1, "ir_out": 0, "ir_in": 1, "start": 2, "add_drop": 3, "add": 3}
ROSTER_FULL_DETAIL = "Roster full — drop a player first"


# What a drop candidate's weighed value is (`DropValue.basis`)
AVERAGE = "average"                       # the board's recent average
PROJECTION = "projection"                 # his preseason projection (a thin sample)
SEASON = "season"                         # his rest-of-season price off the live projection


@dataclass(frozen=True)
class DropEvidence:
    """What stands behind the drop candidates' board values, by ESPN id."""
    games: Mapping[int, int]              # games in the board's rolling window (absent = none)
    projected: Mapping[int, float]        # season projection, on the board's value scale
    # rest-of-season price off the live projection: expected points per game on his team's
    # schedule (`services.live_prices`); absent = not priced
    season: Mapping[int, float] = field(default_factory=dict)


class DropValue(NamedTuple):
    value: float
    projected: bool                       # the season projection, not the board's average
    season: bool = False                  # his rest-of-season price off the live projection

    @property
    def basis(self) -> str:
        return SEASON if self.season else PROJECTION if self.projected else AVERAGE

    @property
    def words(self) -> str:
        """The value as a row says it: "18.2 rest of season", "21.0 projected", "24.5"."""
        return f"{self.value:.1f}" + {SEASON: " rest of season", PROJECTION: " projected"}.get(self.basis, "")


@dataclass(frozen=True)
class TransactionSuggestion:
    pickup: StreamerPlayerResp
    drop: Optional[LineupPlayer]          # None when a roster seat is open
    drop_value: Optional[DropValue] = None


def pickup_value(s: StreamerPlayerResp) -> Optional[float]:
    """What a pickup for today is weighed at: what he is expected to score tonight off the
    live projection, else his recent average."""
    return s.live_day if s.live_day is not None else s.avg_points_last_n


def pickup_words(s: StreamerPlayerResp) -> str:
    """The pickup's value as a row says it: "24.1 tonight", "21.3 avg", "—"."""
    if s.live_day is not None:
        return f"{s.live_day:.1f} tonight"
    return f"{s.avg_points_last_n:.1f} avg" if s.avg_points_last_n is not None else "—"


def stream_value(s: StreamerPlayerResp, day: Optional[int]) -> Optional[float]:
    """What a priced free agent is expected to score over the nights one pickup today buys:
    tonight, and tomorrow too on a back-to-back (he is still on the roster then, and adds are
    counted). None when the live projection does not price him tonight."""
    if s.live_day is None:
        return None
    if day is None or not s.live_values or len(s.live_values) != len(s.game_days):
        return s.live_day
    by_day = dict(zip(s.game_days, s.live_values))
    return s.live_day + by_day.get(day + 1, 0.0)


# ------------------------------- pure ------------------------------- #


def chains_of(moves: Sequence[Move]) -> list[list[Move]]:
    """The flat fill plan as [start, shifts..., bench?] chains — exact, because
    `_apply_path` emits exactly that sequence per filler."""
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

    His rest-of-season price when the live projection has one (`evidence.season`): a
    drop is priced on the season whatever the pickup is priced on. The rest is the
    rule for a player it does not price.

    Last season's line (`baseline`) already rests on a real sample. A recent
    average on fewer than MIN_SAMPLE_GAMES games counts at the higher of itself
    and the season projection: a drop is the move that cannot be taken back, so a
    couple of quiet games never make a player look worse than projected. No value
    at all (0.0 on the board) is the projection, and without one a thin or empty
    sample is unknown. If the lookup failed (`evidence` None) the board's averages
    stand, but an empty one still never makes a player the weakest.

    The rule the what-if projection's drop choice shares (`services.matchup_projection`);
    `player_id` is the key `evidence` is read by (the ESPN id on a board)."""
    season = evidence.season.get(player_id) if evidence is not None else None
    if season is not None:
        return DropValue(season, False, True)
    if value_source == "baseline":
        return DropValue(avg_points, False)
    if value_source is not None and (evidence is None or evidence.games.get(player_id, 0) >= MIN_SAMPLE_GAMES):
        return DropValue(avg_points, False)
    prior = evidence.projected.get(player_id) if evidence is not None else None
    if prior is None:
        return None
    if value_source is not None and avg_points >= prior:
        return DropValue(avg_points, False)
    return DropValue(prior, True)


def drop_value(p: LineupPlayer, evidence: Optional[DropEvidence]) -> Optional[DropValue]:
    """What the swap weighs a drop candidate at (`weigh_drop` over a board player)."""
    return weigh_drop(p.player_id, p.avg_points, p.value_source, evidence)


def suggest_transaction(
    state: LineupState,
    streamers: Sequence[StreamerPlayerResp],
    *,
    ir_eligible: Mapping[int, bool],
    ratio: float = STREAMABLE_RATIO,
    evidence: Optional[DropEvidence] = None,
    protected: Collection[int] = (),
    day: Optional[int] = None,
) -> Optional[TransactionSuggestion]:
    """The day's streamer swap, or None. `streamers` is the daily search in its own
    order (free agents with a game today, best first); `day` is the matchup day it
    searched. The drop is the candidate with the lowest `drop_value`. Pickups ESPN
    would refuse under `rosterSettings.positionLimits` are skipped — a swap that
    drops a player of the same default position frees that seat and still counts.

    The swap is offered when the pickup's value tonight (`pickup_value`) is at least
    `ratio` of the drop's. Among the free agents the live projection prices, the pickup
    is the one expected to score the most over the nights the add buys (`stream_value`)
    of those worth the drop tonight: a second night never carries a first one that is
    not. A free agent it does not price keeps the rule it was: with no priced one worth
    the drop, the first the search lists is offered when he is unpriced and his recent
    average is worth it."""
    roster_ids = {p.player_id for p in state.players}
    drop: Optional[LineupPlayer] = None
    weighed: Optional[DropValue] = None
    if not has_open_seat(state):
        valued = [(v, p) for p in drop_candidates(state, ir_eligible, protected)
                  if (v := drop_value(p, evidence)) is not None]
        if not valued:
            return None
        weighed, drop = min(valued, key=lambda vp: (vp[0].value, vp[1].name))

    limits = {int(k): int(v) for k, v in state.position_limits.items() if int(v) > 0}
    held = Counter(p.default_position_id for p in state.players if p.default_position_id is not None)

    def capped(s: StreamerPlayerResp) -> bool:
        pos = s.default_position_id
        if pos is None or pos not in limits:
            return False
        freed = 1 if drop is not None and drop.default_position_id == pos else 0
        return held[pos] - freed >= limits[pos]

    eligible = [s for s in streamers
                if s.acquisition_status == "free_agent" and pickup_value(s) is not None
                and s.player_id not in roster_ids and not capped(s)]
    if not eligible:
        return None
    floor = weighed.value * ratio if drop is not None and weighed is not None else None

    def worth(s: StreamerPlayerResp) -> bool:
        return floor is None or pickup_value(s) >= floor

    running = [(v, s) for s in eligible if (v := stream_value(s, day)) is not None and worth(s)]
    if running:
        # max keeps the first of equals, so the search's own order breaks a tie
        pickup = max(running, key=lambda vs: vs[0])[1]
    else:
        first = eligible[0]
        pickup = first if stream_value(first, day) is None and worth(first) else None
    if pickup is None:
        return None
    return TransactionSuggestion(pickup, drop, weighed) if floor is not None else TransactionSuggestion(pickup, None)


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
    ruled = verdicts or {}
    out: list[DailyAction] = []

    for action in ir:
        p = by_id[action.player_id]
        m = action.move
        if action.kind == "ir_in" and m is not None:
            out.append(DailyAction(
                id=f"ir_in:{p.player_id}", kind="ir_in", title=f"Move {p.name} to IR",
                detail=f"{m.note} · frees {p.lineup_slot}", player=_of_roster(p),
                moves=move_results([m], state), game_time_et=p.game_time_et,
            ))
        elif m is not None:
            out.append(DailyAction(
                id=f"ir_out:{p.player_id}", kind="ir_out", title=f"Move {p.name} off IR",
                detail=f"Healthy · to {_slot_name(m.to_slot_id)}", player=_of_roster(p),
                moves=move_results([m], state), game_time_et=p.game_time_et,
            ))
        else:
            out.append(DailyAction(
                id=f"ir_out:{p.player_id}", kind="ir_out", title=f"Move {p.name} off IR",
                detail=ROSTER_FULL_DETAIL, player=_of_roster(p), blocked_reason="roster_full",
                game_time_et=p.game_time_et,
            ))

    for chain in chains_of(list(fill.moves)):
        start = chain[0]
        filler = by_id[start.player_id]
        bench = next((x for x in chain if x.role == "bench"), None)
        evicted = by_id.get(bench.player_id) if bench is not None else None
        detail = " · ".join(x for x in (start.note, _slot_name(start.to_slot_id)) if x)
        verdict = ruled.get(evicted.nba_player_id) if evicted is not None and evicted.nba_player_id else None
        if evicted is not None and verdict is not None and verdict.verdict in SITS:
            why = ", ".join(x for x in (verdict.reason, f"per {SOURCE_WORDS.get(verdict.decided_by or '', 'our sources')}")
                            if x)
            out.append(DailyAction(
                id=f"scratch:{filler.player_id}", kind="scratch",
                title=f"{evicted.name} ruled {verdict.verdict}: start {filler.name}",
                detail=" · ".join(x for x in (detail, why) if x) or None,
                player=_of_roster(filler), counterpart=_of_roster(evicted),
                moves=move_results(chain, state), game_time_et=filler.game_time_et,
            ))
            continue
        if evicted is not None and bench is not None:
            detail += f" over {evicted.name} ({bench.note})"
        out.append(DailyAction(
            id=f"start:{filler.player_id}", kind="start", title=f"Start {filler.name}", detail=detail or None,
            player=_of_roster(filler), counterpart=_of_roster(evicted) if evicted is not None else None,
            moves=move_results(chain, state), game_time_et=filler.game_time_et,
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
            weighed = suggestion.drop_value or DropValue(drop.avg_points, False)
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

    out.sort(key=lambda a: (KIND_ORDER[a.kind], a.game_time_et or "99:99", a.player.name))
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



def season_prices(scoring, espn_ids: Sequence[int]) -> dict[int, float]:
    """Each player's rest-of-season price off the live projection, by ESPN id (`DropEvidence.season`);
    {} when there are none to read. Sync: inside `run_db`."""
    found = live_price_service.prices_soft(scoring, espn_ids=espn_ids)
    return found.season_by_espn_id() if found is not None else {}


def _drop_evidence(league_info: LeagueInfo, espn_ids: list[int]) -> DropEvidence:
    # The scoring the board's values were computed under (`lineup_read_service._values_for`).
    scoring = EspnService._scoring_for(league_info)
    return DropEvidence(
        games=PlayerValueService.rolling_games_by_espn_id(espn_ids, BOARD_WINDOW_DAYS),
        projected=PlayerValueService.projected_value_by_espn_id(scoring, espn_ids, days=BOARD_WINDOW_DAYS),
        season=season_prices(scoring, espn_ids),
    )


async def _drop_evidence_for(league_info: LeagueInfo, candidates: Sequence[LineupPlayer]) -> Optional[DropEvidence]:
    """The candidates' samples and projections; None when the lookup fails, never a failure."""
    try:
        return await run_db("daily_actions.drop_evidence", _drop_evidence, league_info,
                            [p.player_id for p in candidates])
    except Exception as exc:
        log.warning("daily_actions_drop_evidence_failed", error=str(exc))
        return None


async def _pickup_game(pick: StreamerPlayerResp, nba_date: date) -> Optional[tuple[str, Optional[str]]]:
    """("vs LAL · 7:30 PM", "19:30") for the pickup's game today; None when unknown, never a failure."""
    try:
        games = await run_db("daily_actions.games", _games_on, nba_date)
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


class DailyActionsService:

    @staticmethod
    async def read(team, league_info: LeagueInfo, *, fa_count: int = DEFAULT_FA_COUNT,
                   ratio: float = STREAMABLE_RATIO) -> DailyActionsResp:
        adapter = get_provider_adapter(league_info.provider)
        if not adapter.capabilities(league_info).lineup_read:
            return DailyActionsResp(status=ApiStatus.SUCCESS,
                                    message=unavailable_message("daily_actions", league_info.provider),
                                    data=DailyActionsData(can_write=False, write_blocked_reason="provider_not_supported"))

        board, pool, pending = await asyncio.gather(
            adapter.read_lineup(team.team_id, league_info, fallback_slot_counts=_roster_slots(team)),
            StreamerService.find_streamers(
                league_info, fa_count=fa_count, exclude_injured=True, b2b_only=False,
                mode=StreamerMode.DAILY, target_day=None, avg_days=7, team_id=team.team_id,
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
            # Never a protected player as the drop (the write chain refuses one anyway)
            roster_protection.ids_soft(team.team_id) if pool_fits else _answer(frozenset()),
        )
        # The fill as auto-lineup will make it, with Dime's holds (services/steering.py), over our
        # verdicts; IR on ESPN's own statuses, for the players who sit today. IR wins: the fill
        # doesn't start a bench player headed there. Planned on the engine's prices for the day
        # (services/day_plan.py; the Python planner when the features service can't)
        planned = await day_plan.plan(
            state, league_info, day=today,
            verdicts=planner_verdicts(list(verdicts.values()), today) if verdicts and today else None,
            holds=holds, fill="verdicts", ir_first_=True, ir="verdicts",
            context={"team_id": team.team_id, "caller": "daily_actions"},
        )
        fill, ir = planned.fill, list(planned.ir or ())

        suggestion: Optional[TransactionSuggestion] = None
        pickup_game: Optional[tuple[str, Optional[str]]] = None
        drop_next: Optional[str] = None
        if pool_fits:
            ir_eligible = {p.player_id: p.ir_eligible for p in players}
            candidates = [] if has_open_seat(state) else drop_candidates(state, ir_eligible, protected)
            evidence = await _drop_evidence_for(league_info, candidates) if candidates else None
            # On the engine's prices (services/stream_rank.py: the pickup at tonight's expected
            # points, the drop at his rest-of-season price); `suggest_transaction` when it can't
            from services import stream_rank   # here: it reads this module's rules

            suggestion = await stream_rank.swap(
                state, pool_data, league_info, team_id=team.team_id, ir_eligible=ir_eligible, evidence=evidence,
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
            value_kind=value_kind, unfilled=unfilled_results(fill), actions=actions,
            streamers_error=streamers_error, adds_blocked=adds_blocked,
        ))
