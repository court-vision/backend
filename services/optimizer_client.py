"""
The Rust optimizers on the features service (the "Rust stream planner and trade finder" plan):
the stream planner, the streaming line and the trade finder.

The features service runs Rust ports of `services.multi_stream_planner.plan_streams`,
`services.streaming_line.matchup_line` and `services.league_moves.find_trades`' search, built to
give the same answer for the same input (the planners solve the same programs with the same HiGHS
release; the trade finder adds up the same floats in the same order). Each ran in shadow first and
matched Python. Rust now answers all three, with Python as the fallback:

- `answer_plan` asks the service for the stream planner's plan (a lane's plan, Dime's
  plan_streams), waited for off the CPU pool so a slow service holds no CPU slot; `plan_streams`
  is the same with Python's plan when the service has none, for a caller with nothing to wait on.
- `answer_line` asks the service for a window's lines in one call (every matchup and lane count
  solved at once, on the service's CPUs). Rust's median was 1.3 s against Python's 3.3 s.
- `answer_trades` asks the service for a trade search and puts its answer in the finder's rows
  (`league_moves.trades_response`). The service values up to `RUST_VALUED` two-player trades in
  full, ten times Python's `VALUED`, which finished every recorded league's search in well under
  a second.
- A call that fails, or an answer that doesn't read back, is logged `optimizer_answer_failed` and
  recorded as a `failed` row in ops.optimizer_shadows (`services.optimizer_shadows`, the
  data-platform dashboard's Latency page), and the caller works the answer out in Python. A
  question goes back to Python alone by leaving `RUST_ANSWERS`.
- Nothing is sent unless the service's address (`FEATURES_SERVER_ENDPOINT`) and the shared token
  (`FEATURES_TOKEN`) are both set; without the token this module is Python alone.
- Every call is a `features` span (`core.tracing.timed`), so the Latency page counts the service's
  time as features, not as our own code.

The wire format (`plan_request`, `line_request`, `trades_request`) is the service's: mappings
travel as lists of pairs in the dicts' own order, because that order sets the order of the model's
rows.
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass
from datetime import date
from typing import Any, Callable, Mapping, Optional, Sequence

import httpx

from core.http_phases import sync_phase_hooks
from core.logging import get_logger
from core.request_timing import SERVICE_MS_ATTR
from core.settings import settings
from core.tracing import timed
from services import league_moves as lm
from services import league_projection as lp
from services import multi_stream_planner as msp
from services import optimizer_shadows as shadows
from services.stream_planner import DayPlayer, Stretch
from utils.constants import FEATURES_SERVER_ENDPOINT

log = get_logger("optimizer")

PLAN_PATH = "/v1/stream/plan"
LINE_PATH = "/v1/stream/line"
TRADES_PATH = "/v1/trades/find"
# A plan solves in well under a second; one at the planner's time limit (10 s) still comes back,
# so the wait is the limit plus the trip.
PLAN_MARGIN_S = 5.0
# A window's line is up to 4 matchups of up to 7 solves each, on the service's CPUs at once.
LINE_TIMEOUT = httpx.Timeout(60.0, connect=0.5)
TRADES_TIMEOUT = httpx.Timeout(30.0, connect=0.5)
# A user waits on these, and Python works the answer out after a call that fails.
LINE_ANSWER_TIMEOUT = httpx.Timeout(20.0, connect=0.5)
TRADES_ANSWER_TIMEOUT = httpx.Timeout(10.0, connect=0.5)
# The questions Rust answers.
RUST_ANSWERS = frozenset({"stream_plan", "stream_line", "trades_find"})
# The two-player trades the service values in full in one search.
RUST_VALUED = 4000

_client: Optional[httpx.Client] = None
_lock = threading.Lock()


def _token() -> Optional[str]:
    token = settings.features_token.get_secret_value() if settings.features_token else ""
    return token or None


def enabled() -> bool:
    """Whether the Rust service is asked at all: its address and the shared token are set."""
    return bool(FEATURES_SERVER_ENDPOINT) and _token() is not None


# ------------------------------- the wire format ------------------------------- #


def _streamer(s: msp.Streamer) -> dict[str, Any]:
    return {
        "player_id": int(s.player_id),
        "values": [float(v) for v in s.values],
        "eligible": sorted(int(x) for x in s.eligible),
        "available_from": int(s.available_from),
        "position": None if s.position is None else int(s.position),
        "no_add": sorted(int(d) for d in s.no_add),
        "kept": sorted(int(d) for d in s.kept),
    }


def plan_request(holders: Sequence[msp.Streamer], candidates: Sequence[msp.Streamer],
                 rest_by_day: Sequence[Sequence[DayPlayer]], slot_counts: Mapping[int, int], *,
                 adds: Optional[int], day_limits: Optional[Sequence[Optional[int]]] = None,
                 rehold_after: int = 2, position_room: Optional[Mapping[int, Sequence[int]]] = None,
                 time_limit: float = msp.TIME_LIMIT_S) -> dict[str, Any]:
    """`plan_streams`'s arguments as the service takes them."""
    return {
        "holders": [_streamer(h) for h in holders],
        "candidates": [_streamer(c) for c in candidates],
        "rest_by_day": [[{"player_id": int(r.player_id), "value": float(r.value),
                          "eligible": sorted(int(x) for x in r.eligible)} for r in day] for day in rest_by_day],
        "slot_counts": [[int(s), int(n or 0)] for s, n in slot_counts.items()],
        "adds": None if adds is None else int(adds),
        "day_limits": None if day_limits is None else [None if d is None else int(d) for d in day_limits],
        "rehold_after": int(rehold_after),
        "position_room": None if position_room is None else
        [[int(pos), [int(r) for r in days]] for pos, days in position_room.items()],
        "time_limit": float(time_limit),
    }


def plan_to_json(plan: msp.MultiStreamPlan) -> dict[str, Any]:
    """A plan as the service returns one."""
    return {
        "holder_ids": list(plan.holder_ids),
        "spots": [list(s) for s in plan.spots],
        "stretches": [[{"player_id": r.player_id, "start": r.start, "end": r.end, "value": r.value} for r in spot]
                      for spot in plan.stretches],
        "day_values": list(plan.day_values),
        "value": plan.value,
        "hold_value": plan.hold_value,
        "adds": plan.adds,
        "switches": [{"day": s.day, "spot": s.spot, "drop_id": s.drop_id, "add_id": s.add_id} for s in plan.switches],
        "optimal": plan.optimal,
        "marginals": [list(m) for m in plan.marginals],
        "hold_values": list(plan.hold_values),
        "considered": sorted(plan.considered),
    }


def plan_from_json(d: Mapping[str, Any]) -> msp.MultiStreamPlan:
    """The service's plan as the planner's own. ValueError when a number in it isn't one (serde_json
    writes a NaN as null), so the caller plans in Python instead."""
    num = lambda xs, name: tuple(_number(x, name) for x in xs)    # noqa: E731
    return msp.MultiStreamPlan(
        holder_ids=tuple(_count(x, "holder_ids") for x in d["holder_ids"]),
        spots=tuple(tuple(_count(x, "spots") for x in s) for s in d["spots"]),
        stretches=tuple(tuple(Stretch(_count(r["player_id"], "player_id"), _count(r["start"], "start"),
                                      _count(r["end"], "end"), _number(r["value"], "stretch value"))
                              for r in spot)
                        for spot in d["stretches"]),
        day_values=num(d["day_values"], "day_values"),
        value=_number(d["value"], "value"),
        hold_value=_number(d["hold_value"], "hold_value"),
        adds=_count(d["adds"], "adds"),
        switches=tuple(msp.Switch(_count(s["day"], "day"), _count(s["spot"], "spot"),
                                  _count(s["drop_id"], "drop_id"), _count(s["add_id"], "add_id"))
                       for s in d["switches"]),
        optimal=bool(d["optimal"]),
        marginals=tuple(num(m, "marginals") for m in d["marginals"]),
        hold_values=num(d["hold_values"], "hold_values"),
        considered=frozenset(_count(x, "considered") for x in d["considered"]),
    )


# ------------------------------- the streaming line ------------------------------- #

def line_request(players: Sequence[Any], free_agents: Sequence[Any],
                 matchups: Sequence[tuple[Sequence[tuple[date, frozenset[str]]], Optional[int]]],
                 slots: Mapping[int, int], *, rehold_after: int = 2, max_lanes: Optional[int] = None,
                 time_limit: Optional[float] = None) -> dict[str, Any]:
    """`streaming_line.matchup_line`'s arguments for every matchup of a window, as the service takes
    them: `matchups` is each matchup's days and adds. The window's days are the matchups' days one
    after another; each player carries his expected points on each of them (`day_value`), and each
    free agent his expected games too (his chance to play, on the days his team plays), so the
    service needs no schedule or projection."""
    from services import streaming_line as sl

    window = [day for days, _ in matchups for day in days]

    def plays(p: Any, teams: frozenset[str]) -> bool:
        return p.proj.team is not None and p.proj.team in teams

    spans, at = [], 0
    for days, adds in matchups:
        spans.append({"start": at, "end": at + len(days), "adds": None if adds is None else int(adds)})
        at += len(days)
    return {
        "days": [d.toordinal() for d, _ in window],
        "players": [{"player_id": int(p.espn_id), "per_game": float(p.proj.value),
                     "eligible": sorted(int(s) for s in p.slots), "protected": bool(p.protected),
                     "on_ir": bool(p.on_ir), "values": [float(sl.day_value(p.proj, d, t)) for d, t in window]}
                    for p in players],
        "free_agents": [{"player_id": int(f.espn_id), "eligible": sorted(int(s) for s in f.slots),
                         "available_on": None if f.available_on is None else f.available_on.toordinal(),
                         "values": [float(sl.day_value(f.proj, d, t)) for d, t in window],
                         "games": [float(f.proj.chance_on(d)) if plays(f, t) else 0.0 for d, t in window]}
                        for f in free_agents],
        "matchups": spans,
        "slot_counts": [[int(s), int(n or 0)] for s, n in slots.items()],
        "rehold_after": int(rehold_after),
        "max_lanes": int(sl.MAX_LANES if max_lanes is None else max_lanes),
        "time_limit": None if time_limit is None else float(time_limit),
    }


def line_to_json(line: Any) -> dict[str, Any]:
    """A `MatchupLine` as the service returns one."""
    return {
        "days": line.days,
        "adds": line.adds,
        "base": line.base,
        "lanes": [{"lane": ln.lane, "holder": ln.holder, "total": ln.total, "gain": ln.gain, "adds": ln.adds,
                   "optimal": ln.optimal} for ln in line.lanes],
        "worth_running": line.worth_running,
        "line": line.line,
        "line_low": line.line_low,
        "games": line.games,
        "low_games": line.low_games,
        "streamed": list(line.streamed),
        "worth": [[k, v] for k, v in line.worth.items()],
    }


def _number(value: Any, name: str) -> float:
    """A finite number from an answer, or ValueError: serde_json writes a NaN or an infinity as
    null, and a null kept in a line would fail later, outside the fallback."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} is not a finite number: {value!r}")
    return value


def _count(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} is not a whole number: {value!r}")
    return value


def _maybe(read: Callable[[Any, str], Any], value: Any, name: str) -> Any:
    return None if value is None else read(value, name)


def _service_ms(answer: Mapping[str, Any]) -> Optional[float]:
    """The service's own time from an answer, for the log only: anything else than a finite
    number reads as None, so it never fails an answer."""
    ms = answer.get("ms")
    if isinstance(ms, bool) or not isinstance(ms, (int, float)) or not math.isfinite(ms):
        return None
    return round(float(ms), 1)


def line_from_json(d: Mapping[str, Any]) -> Any:
    """The service's answer for one matchup as the `MatchupLine` Python would have worked out.
    ValueError when a number in it isn't one (the caller then answers in Python)."""
    from services import streaming_line as sl

    return sl.MatchupLine(
        days=_count(d["days"], "days"),
        adds=_maybe(_count, d["adds"], "adds"),
        base=_number(d["base"], "base"),
        lanes=tuple(sl.Lane(_count(ln["lane"], "lane"), _count(ln["holder"], "holder"),
                            _number(ln["total"], "total"), _number(ln["gain"], "gain"),
                            _count(ln["adds"], "lane adds"), bool(ln["optimal"]))
                    for ln in d["lanes"]),
        worth_running=_count(d["worth_running"], "worth_running"),
        line=_maybe(_number, d["line"], "line"),
        line_low=_maybe(_number, d["line_low"], "line_low"),
        games=_number(d["games"], "games"),
        low_games=_number(d["low_games"], "low_games"),
        streamed=tuple(_count(k, "streamed") for k in d["streamed"]),
        worth={int(k): _number(v, "worth") for k, v in d["worth"]},
    )


@dataclass(frozen=True)
class TradesCall:
    """A trade search as the service takes it (`payload`), and what reading its answer back takes:
    the request's players by index, the search's inputs and each player's points over the window
    (`Lineups.raw`, by key) for the rows."""

    payload: dict[str, Any]
    players: list[lp.ProjPlayer]
    inputs: lm.TradeInputs
    raw: dict[int, float]


def trades_request(league: lp.League, weeks: Sequence[lp.DatedWeek], today: date,
                   free_agents: Sequence[lp.ProjPlayer], first: int, last: int, *,
                   protected: frozenset[int] = frozenset(), partner: Optional[int] = None,
                   from_day: Optional[date] = None, kept: int = lm.TRADES_KEPT,
                   valued: int = lm.VALUED) -> TradesCall:
    """`find_trades`' arguments as the service takes them: every player once (named by index from
    the rosters and the free agents), with the lineups `find_trades` gives him. The rosters are
    yours and the ones searched, in the league's order."""
    inputs = lm.trade_inputs(league, weeks, today, free_agents, first, last, from_day)
    mine = next(r for r in league.rosters if r.league_team_id == league.mine)
    searched = [r for r in league.rosters if r is mine
                or (r.league_team_id != league.mine and (partner is None or r.league_team_id == partner))]
    lu = lm.Lineups(inputs.window, inputs.slots)
    # registered in the search's order, since players sharing a key share the first one's lineups
    for p in (*lm.trade_pool(free_agents, inputs.value), *mine.players,
              *(p for r in searched if r is not mine for p in r.players)):
        lu.register(p)
    players: list[lp.ProjPlayer] = []
    index: dict[int, int] = {}

    def ref(p: lp.ProjPlayer) -> int:
        if id(p) not in index:
            index[id(p)] = len(players)
            players.append(p)
        return index[id(p)]

    rosters = [{"league_team_id": int(r.league_team_id), "players": [ref(p) for p in r.players]} for r in searched]
    free = [ref(p) for p in free_agents if p.espn_id is not None]

    def player(p: lp.ProjPlayer) -> dict[str, Any]:
        k = lm._key(p)
        return {"key": int(k), "espn_id": p.espn_id, "name": p.name, "value": float(p.value),
                "worth": float(inputs.value.get(p.espn_id, 0.0)), "ir": p.slot == "IR",
                "seats": [int(j) for j in lu.seats_of(k)], "ev": [[int(i), float(x)] for i, x in lu.ev[k].items()]}

    payload = {
        "days": len(lu.days),
        "seats": len(inputs.slots),
        "players": [player(p) for p in players],
        "rosters": rosters,
        "free_agents": free,
        "mine": int(league.mine),
        "partner": None if partner is None else int(partner),
        "protected": sorted(int(i) for i in protected),
        "limit": int(inputs.limit),
        "min_total": None if math.isinf(inputs.min_total) else float(inputs.min_total),
        "kept": int(kept),
        "valued": int(valued),
        "per_player": lm.PER_PLAYER,
        "pickups": lm.PICKUPS,
        # the finder's rules where they have changed: a partner's own moves are plain ones, and
        # plain on the rest-of-season price alone
        "plain_partners": True,
        "plain_worth_only": True,
    }
    return TradesCall(payload, players, inputs, {k: lu.raw(k) for k in lu.ev})


def search_from_json(answer: Mapping[str, Any], players: Sequence[lp.ProjPlayer]) -> lm.TradeSearch:
    """The service's answer as the search's own, its players read back by index."""
    def ps(ns: Sequence[int]) -> tuple[lp.ProjPlayer, ...]:
        return tuple(players[n] for n in ns)

    def move(m: Mapping[str, Any]) -> tuple:
        return players[m["add"]], None if m["drop"] is None else players[m["drop"]], m["gain"]

    theirs: dict[int, list[tuple]] = {}
    for m in answer["partner_free_agent_moves"]:
        theirs.setdefault(m["league_team_id"], []).append(move(m))
    trades = [lm.Trade(t["partner"], ps(t["give"]), ps(t["get"]), add=ps(t["add"]), drop=ps(t["drop"]),
                       partner_adds=ps(t["partner_adds"]), partner_drops=ps(t["partner_drops"]),
                       you=t["you"], them=t["them"]) for t in answer["trades"]]
    return lm.TradeSearch(trades, [move(m) for m in answer["free_agent_moves"]], theirs, answer["tried"],
                          answer["valued"], answer["both_gain"], answer["complete"], answer["lineups_valued"])


def search_to_json(search: lm.TradeSearch, call: TradesCall) -> dict[str, Any]:
    """A search as the service answers one (the parity corpus' expected answers)."""
    index = {id(p): n for n, p in enumerate(call.players)}

    def ns(ps: Sequence[lp.ProjPlayer]) -> list[int]:
        return [index[id(p)] for p in ps]

    def move(tid: int, m: tuple) -> dict[str, Any]:
        f, d, gain = m
        return {"league_team_id": tid, "add": index[id(f)], "drop": None if d is None else index[id(d)], "gain": gain}

    return {
        "trades": [{"partner": c.partner, "give": ns(c.give), "get": ns(c.get), "add": ns(c.add), "drop": ns(c.drop),
                    "partner_adds": ns(c.partner_adds), "partner_drops": ns(c.partner_drops),
                    "you": c.you, "them": c.them} for c in search.trades],
        "free_agent_moves": [move(call.payload["mine"], m) for m in search.my_moves],
        "partner_free_agent_moves": [move(tid, m) for tid, mv in search.their_moves.items() for m in mv],
        "tried": search.tried,
        "valued": search.valued,
        "both_gain": search.both_gain,
        "complete": search.complete,
        "lineups_valued": search.lineups_valued,
    }


# ------------------------------- the calls ------------------------------- #


def _http() -> httpx.Client:
    global _client
    with _lock:
        if _client is None:
            _client = httpx.Client(base_url=FEATURES_SERVER_ENDPOINT, timeout=LINE_TIMEOUT,
                                   event_hooks=sync_phase_hooks())
        return _client


def post(path: str, payload: Mapping[str, Any], timeout: httpx.Timeout) -> dict[str, Any]:
    """POST `payload` to the service's `path` and return its answer (raises on any failure). The
    call is a `features` span, so a request's time on the service shows as features. The
    service's own time (`ms` in its answer) goes on the span, so the rest of the call reads as
    time on our own wire (core/request_timing.py)."""
    with timed("features", f"POST features {path}") as span:
        response = _http().post(path, json=payload, headers={"Authorization": f"Bearer {_token()}"},
                                timeout=timeout)
        response.raise_for_status()
        answer = response.json()
        own = _own_ms(answer)
        if own is not None:
            span.set_attribute(SERVICE_MS_ATTR, own)
        return answer


def _own_ms(answer: Any) -> Optional[float]:
    """The service's own time on a call: its work (`ms`) plus any wait for a CPU it reports
    (`waited_ms`); None when it reports no work time (a plan answer)."""
    if not isinstance(answer, Mapping):
        return None
    ms = _service_ms(answer)
    if ms is None:
        return None
    waited = _service_ms({"ms": answer.get("waited_ms")})
    return round(ms + (waited or 0.0), 1)


def get(path: str, timeout: httpx.Timeout) -> dict[str, Any]:
    """GET the service's `path` and return its answer (raises on any failure), a `features` span."""
    with timed("features", f"GET features {path}"):
        response = _http().get(path, headers={"Authorization": f"Bearer {_token()}"}, timeout=timeout)
        response.raise_for_status()
        return response.json()


def request_plan(payload: Mapping[str, Any], timeout: httpx.Timeout) -> dict[str, Any]:
    """POST a plan request to the service and return its plan (raises on any failure)."""
    return post(PLAN_PATH, payload, timeout)


def request_line(payload: Mapping[str, Any], timeout: httpx.Timeout = LINE_TIMEOUT) -> dict[str, Any]:
    """POST a window's line request to the service and return its answer (raises on any failure)."""
    return post(LINE_PATH, payload, timeout)


def request_trades(payload: Mapping[str, Any], timeout: httpx.Timeout = TRADES_TIMEOUT) -> dict[str, Any]:
    """POST a trade search to the service and return its answer (raises on any failure)."""
    return post(TRADES_PATH, payload, timeout)


# ------------------------------- Rust answers ------------------------------- #


def _answer_failed(endpoint: str, exc: Exception, context: dict[str, Any]) -> None:
    log.warning("optimizer_answer_failed", endpoint=endpoint, error=type(exc).__name__,
                detail=str(exc)[:200], **context)
    shadows.record(endpoint, "failed", error=type(exc).__name__, context=context,
                   detail={"message": str(exc)[:200], "fallback": "python"})


def answer_line(players: Sequence[Any], free_agents: Sequence[Any],
                matchups: Sequence[tuple[Sequence[tuple[date, frozenset[str]]], Optional[int]]],
                slots: Mapping[int, int], *, rehold_after: int = 2,
                context: Optional[Mapping[str, Any]] = None) -> Optional[list[Any]]:
    """A window's lines from the service, one `MatchupLine` per matchup of `matchups` (each its
    days and adds), as `streaming_line.matchup_line` would give them. None when Rust doesn't answer
    lines, the service isn't set up, or the call fails (logged and recorded): the caller then works
    them out in Python. Blocks on the network: call it off the event loop."""
    if "stream_line" not in RUST_ANSWERS or not enabled():
        return None
    ctx = dict(context or {})
    try:
        payload = line_request(players, free_agents, matchups, slots, rehold_after=rehold_after)
        started = time.perf_counter()
        answer = request_line(payload, timeout=LINE_ANSWER_TIMEOUT)
        rust_ms = (time.perf_counter() - started) * 1000
        lines = [line_from_json(m) for m in answer["matchups"]]
        if len(lines) != len(matchups):
            raise ValueError(f"{len(lines)} lines for {len(matchups)} matchups")
        service_ms = _service_ms(answer)
    except Exception as exc:
        _answer_failed("stream_line", exc, ctx)
        return None
    log.info("optimizer_answered", endpoint="stream_line", rust_ms=round(rust_ms, 1),
             service_ms=service_ms, solves=answer.get("solves"), matchups=len(lines),
             free_agents=len(payload["free_agents"]), days=len(payload["days"]), **ctx)
    return lines


def answer_trades(league: lp.League, weeks: Sequence[lp.DatedWeek], today: date,
                  free_agents: Sequence[lp.ProjPlayer], first: int, last: int, *,
                  protected: frozenset[int] = frozenset(), partner: Optional[int] = None,
                  context: Optional[Mapping[str, Any]] = None) -> Optional[dict[str, Any]]:
    """`league_moves.find_trades`' answer from the service, valuing up to `RUST_VALUED` two-player
    trades in full. The search must be one `league_moves.check_search` allows. None when Rust
    doesn't answer trades, the service isn't set up, or the call fails (logged and recorded): the
    caller then searches in Python. Blocks on the network: call it off the event loop."""
    if "trades_find" not in RUST_ANSWERS or not enabled():
        return None
    ctx = dict(context or {})
    try:
        started = time.perf_counter()
        call = trades_request(league, weeks, today, free_agents, first, last, protected=protected,
                              partner=partner, valued=RUST_VALUED)
        sent = time.perf_counter()
        answer = request_trades(call.payload, timeout=TRADES_ANSWER_TIMEOUT)
        rust_ms = (time.perf_counter() - sent) * 1000
        result = lm.trades_response(league, call.inputs, call.raw, search_from_json(answer, call.players))
        service_ms = _service_ms(answer)
    except Exception as exc:
        _answer_failed("trades_find", exc, ctx)
        return None
    log.info("optimizer_answered", endpoint="trades_find", build_ms=round((sent - started) * 1000, 1),
             rust_ms=round(rust_ms, 1), service_ms=service_ms,
             rosters=len(call.payload["rosters"]), players=len(call.payload["players"]),
             free_agents=len(call.payload["free_agents"]), days=call.payload["days"], tried=result["tried"],
             valued=result["valued"], complete=result["complete"], trades=len(result["trades"]), **ctx)
    return result


# ------------------------------- the stream planner ------------------------------- #


def answer_plan(holders: Sequence[msp.Streamer], candidates: Sequence[msp.Streamer],
                rest_by_day: Sequence[Sequence[DayPlayer]], slot_counts: Mapping[int, int], *,
                adds: Optional[int], day_limits: Optional[Sequence[Optional[int]]] = None,
                rehold_after: int = 2, position_room: Optional[Mapping[int, Sequence[int]]] = None,
                time_limit: float = msp.TIME_LIMIT_S, context: Optional[Mapping[str, Any]] = None
                ) -> Optional[msp.MultiStreamPlan]:
    """`multi_stream_planner.plan_streams`' plan, from the service. None when Rust doesn't answer
    plans, the service isn't set up, or the call fails (logged and recorded with `context`, e.g.
    which caller): the caller then plans in Python. Blocks on the network: call it off the event
    loop, and off the CPU pool (`asyncio.to_thread`), so a slow service holds no CPU slot."""
    if "stream_plan" not in RUST_ANSWERS or not enabled():
        return None
    ctx = dict(context or {})
    try:
        payload = plan_request(holders, candidates, rest_by_day, slot_counts, adds=adds, day_limits=day_limits,
                               rehold_after=rehold_after, position_room=position_room, time_limit=time_limit)
        started = time.perf_counter()
        answer = request_plan(payload, httpx.Timeout(time_limit + PLAN_MARGIN_S, connect=0.5))
        rust_ms = (time.perf_counter() - started) * 1000
        plan = plan_from_json(answer)
        if len(plan.spots) != len(holders):
            raise ValueError(f"{len(plan.spots)} spots for {len(holders)} holders")
        if any(len(row) != len(rest_by_day) for row in plan.spots):
            raise ValueError(f"spot rows do not cover {len(rest_by_day)} days")
    except Exception as exc:
        _answer_failed("stream_plan", exc, ctx)
        return None
    log.info("optimizer_answered", endpoint="stream_plan", rust_ms=round(rust_ms, 1), spots=len(holders),
             candidates=len(candidates), days=len(rest_by_day), optimal=plan.optimal, adds=plan.adds, **ctx)
    return plan


def plan_streams(holders: Sequence[msp.Streamer], candidates: Sequence[msp.Streamer],
                 rest_by_day: Sequence[Sequence[DayPlayer]], slot_counts: Mapping[int, int], *,
                 adds: Optional[int], day_limits: Optional[Sequence[Optional[int]]] = None,
                 rehold_after: int = 2, position_room: Optional[Mapping[int, Sequence[int]]] = None,
                 time_limit: float = msp.TIME_LIMIT_S, context: Optional[Mapping[str, Any]] = None
                 ) -> msp.MultiStreamPlan:
    """`answer_plan`'s plan, or Python's when the service has none: one call for a caller with
    nothing to wait on. Where a request waits, ask `answer_plan` off the CPU pool and plan in
    Python on it (`stream_lane_service.solve_lanes`)."""
    kw = dict(adds=adds, day_limits=day_limits, rehold_after=rehold_after, position_room=position_room,
              time_limit=time_limit)
    plan = answer_plan(holders, candidates, rest_by_day, slot_counts, **kw, context=context)
    return plan if plan is not None else msp.plan_streams(holders, candidates, rest_by_day, slot_counts, **kw)
