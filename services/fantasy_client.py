"""
The league math on the features service ("Facts in Python, processing in Rust", step 2): the
Team desk's league projection (and Home's odds through it), values over a window, the move
tester, and (step 2b) the trade finder and the streaming line, priced by the pricing engine in
process (the features repo's `fantasy/` crate, and its `optimizer/` for the line's solves and the
trade search).

The backend reads the league as it did (ESPN with every roster, the calendar's weeks, today's games
so far, the morning's stored snapshot to know who it carries) and sends it as one league request
(`league_request`). The service prices every player from the engine's newest state: each of his
team's nights from `nba.games` at the engine's line under the league's weights, and its chance he
plays. One it doesn't carry plays no games: no stored-stats value goes with him (Rust plan step
7e). The answers carry the fields the desks read (the line's are each
matchup's `streaming_line.MatchupLine`, with your players' points per game beside them).

- `answer(kind, body)` asks the service. When the service isn't set up (`optimizer_client.enabled`),
  has no engine state (503) or the call fails, it raises `unavailable()` (503, `PRICING_UNAVAILABLE`):
  logged `optimizer_answer_failed` and a `failed` row in ops.optimizer_shadows. Nothing works it out
  in Python any more (step 7c): a desk shows the error, Dime says it couldn't price, a job skips the
  team. A move the league can't take comes back 422 with the league's own code and message, raised
  as the same `BadRequestError`. A caller's `check` reads the answer before it is used: one that
  doesn't read back counts as a failed call too.
- Blocks on the network: call it off the event loop (`asyncio.to_thread`).
- Step 4a adds the day's lineup (`day_plan`, asked by `services.day_plan`) and step 4b the
  streamer list and the day's swap (`streamers_rank`, asked by `services.stream_rank`), the kinds
  answered without engine state too (`ENGINE_OPTIONAL`): they then work on the values sent
  (a day plan only on a board the engine priced before, `day_plan.priced`, since step 7e).
- Step 4c adds the matchup's what-if and win chance (`matchup_whatif`, asked by
  `services.matchup_whatif`): it needs engine state, since without it the figures are Python's own.
- Step 7b prices every league (`board_scoring`): a category league sends its categories (the service
  prices a night at the category value of the engine's line, the scale of our stored category
  values), and a points league that scores double-doubles sends their weights (the service prices the
  line's chance of one).
- Step 7c deleted the Python twins: every one of these questions is the service's alone.
- Step 5a adds the Draft lab's board (`draft_board`, asked by `services.draft_board_engine`) and
  step 5b the draft recap (`draft_recap`, asked by `services.draft_recap_engine`) and the mock
  seats' picks (`draft_mock`, asked by `services.draft_mock_service`). Step 5c adds the category
  scores of a pool of stat lines (`stats_categories`, asked by `services.category_scores_engine`):
  the stats rankings, a category league's recent value and Dime's matchup-weighted values.
- Step 5d deleted their Python twins too: a board, a recap, a mock seat's pick or a pool's category
  scores the service can't answer is the same 503.
- The terminal's step 2a adds a team's matchup week (`team_week`, asked by `services.team_week`):
  the Week desk's week math on the facts sent, answered without engine state.
- The Week desk itself is drawn from two more (`services.week_desk`), also on the facts sent:
  `week_desk`, what a press leaves staged and everything the desk shows for it, and
  `week_desk_market`, the free agents weighed against that week.
- The terminal's step 2b adds its macros (`terminal_macro`, asked by `services.week_desk`): who
  `@fa:5`, `@worst`, `@out`, `@idle`, `@bench` and `@opp` name on the desk's week as ESPN holds it.
- What the terminal reads to manage a team day to day (`terminal_read`, asked by
  `services.terminal_reads`): the matchup spot against spot, the free agents by what each adds, the
  roster, a night's games and the scheduled pickups, on the same week.
- Step 2c adds its writes (`terminal_plan`, asked by `services.week_desk`): what `swap`, `start`,
  `bench`, `drop` and `add` would do on that week, and the write that makes it.
"""

from __future__ import annotations

import time
from datetime import date
from typing import Any, Callable, Mapping, Optional, Sequence

import httpx

from core.errors import BadRequestError
from core.logging import get_logger
from services import league_projection as lp
from services import optimizer_client
from utils.espn_helpers import normalize_nba_abbrev

log = get_logger("optimizer")

PATHS = {
    "league_projection": "/v1/league/projection",
    "league_values": "/v1/league/values",
    "league_move": "/v1/league/move",
    "league_trades": "/v1/league/trades",
    "league_line": "/v1/league/line",
    "day_plan": "/v1/day/plan",
    "streamers_rank": "/v1/streamers/rank",
    "players_season": "/v1/players/season",
    "matchup_whatif": "/v1/matchup/whatif",
    "draft_board": "/v1/draft/board",
    "draft_recap": "/v1/draft/recap",
    "draft_mock": "/v1/draft/mock",
    "stats_categories": "/v1/stats/categories",
    "team_week": "/v1/week",
    "week_desk": "/v1/desk",
    "week_desk_market": "/v1/desk/pool",
    "terminal_macro": "/v1/terminal/macro",
    "terminal_read": "/v1/terminal/read",
    "terminal_plan": "/v1/terminal/plan",
}
# A projection plays 10,000 runs in tens of milliseconds; a move plays two. A user waits on these.
TIMEOUT = httpx.Timeout(10.0, connect=0.5)
# A window's line is up to 4 matchups of up to 7 solves each (`optimizer_client.LINE_ANSWER_TIMEOUT`).
TIMEOUTS = {"league_line": httpx.Timeout(20.0, connect=0.5),
            # One board plans in well under a millisecond; auto-lineup and the late scratches wait on
            # it, and a timeout pauses the asks for a while (`services.day_plan`)
            "day_plan": httpx.Timeout(2.0, connect=0.5),
            # A list of 300 free agents prices in about a millisecond; the Week desk's market waits on it
            "streamers_rank": httpx.Timeout(2.0, connect=0.5),
            # A board's players price in well under a millisecond; every lineup read waits on it
            "players_season": httpx.Timeout(2.0, connect=0.5),
            # Two rosters' games left price in well under a millisecond; Dime and the Home desk wait on it
            "matchup_whatif": httpx.Timeout(2.0, connect=0.5),
            # A room's board values in a few tens of milliseconds; the room refetches it on every pick
            # (`services.draft_board_engine`)
            "draft_board": httpx.Timeout(5.0, connect=0.5),
            # A recap values the same pool once and grades the picks (`services.draft_recap_engine`)
            "draft_recap": httpx.Timeout(5.0, connect=0.5),
            # The mock seats' picks are a few hundred draws; the room waits on them with nothing
            # written yet (`services.draft_mock_service`)
            "draft_mock": httpx.Timeout(3.0, connect=0.5),
            # A pool of some 500 lines scores in a few milliseconds; a rankings page, the streamer
            # list and Dime's plan wait on it (`services.category_scores_engine`)
            "stats_categories": httpx.Timeout(2.0, connect=0.5),
            # A team's week lays out in about a millisecond; the Week desk and the terminal wait on it
            "team_week": httpx.Timeout(2.0, connect=0.5),
            # A press on the Week desk is some 5 ms of work and a market of 120 free agents some 15; the
            # user waits on both
            "week_desk": httpx.Timeout(2.0, connect=0.5),
            "week_desk_market": httpx.Timeout(2.0, connect=0.5),
            # A macro is at most 40 weeks worked out (`@fa`), a few milliseconds; the terminal waits on it
            "terminal_macro": httpx.Timeout(2.0, connect=0.5),
            # A read is a week laid out once, or 150 times for the free agents; the terminal waits on it
            "terminal_read": httpx.Timeout(2.0, connect=0.5),
            # A write's plan is a few milliseconds of work; the terminal waits on it, and a send plans
            # it again before ESPN is asked
            "terminal_plan": httpx.Timeout(2.0, connect=0.5)}
# Answered with or without engine state: the day's plan orders by the board's own values when the
# engine has none (`services.day_plan`), the streamer list by the stored averages (`services.stream_rank`).
# A draft board before opening night carries every fact itself, and one in season stands on the
# blend when the engine's state is too old to price the day (`services.draft_board_engine`). A recap
# values the same pool the same way, and the mock seats draft by the market's order, which needs no
# engine at all. The category scores of a pool of stat lines read only the lines sent. A team's week
# and its desk read only the facts sent: the prices are the ones the boards and the free agents carry.
# So do the terminal's macros, reads and writes, on the same week.
ENGINE_OPTIONAL = frozenset({"day_plan", "streamers_rank", "draft_board", "draft_recap", "draft_mock",
                             "stats_categories", "team_week", "week_desk", "week_desk_market",
                             "terminal_macro", "terminal_read", "terminal_plan"})
# The engine's stat keys and minutes, the stats its line carries, and the double-double and
# triple-double, which the service prices as the line's chance of one (`fantasy::scoring::tens`).
ENGINE_STATS = ("pts", "reb", "ast", "stl", "blk", "tov", "fgm", "fga", "fg3m", "fg3a", "ftm", "fta", "min",
                "dd", "td")


def points_weights(scoring: Any) -> dict[str, float]:
    """A points scoring's weights, kept to what the service prices: a weight on any other stat
    (offensive rebounds, fouls) scores nothing."""
    return {k: float(w) for k, w in scoring.points.weights.items() if k in ENGINE_STATS and w}


def league_weights(league_info: Any) -> dict[str, float]:
    """The league's own points per stat (never the team's display preview), as the service prices
    them (`points_weights`). Sync: runs through run_db."""
    from services.player_value_service import PlayerValueService

    return points_weights(PlayerValueService.scoring_for(league_info.model_copy(update={"scoring_preview": None})))


def categories_of(scoring: Any) -> list[dict[str, Any]]:
    """A category scoring's categories as the service takes them (`fantasy::valuation::Category`):
    each with whether more is better, a rate with the makes and attempts it is made of. The standard
    nine when the scoring names none (`category_value.rankable_categories`)."""
    from services.scoring.category_value import default_category_defs
    from services.scoring.vocab import STATS

    cats = scoring.categories.categories if scoring.categories is not None else []
    out = []
    for c in cats or default_category_defs():
        d = STATS.get(c.key)
        rate = d is not None and d.is_rate
        out.append({"key": c.key, "higher_is_better": bool(c.higher_is_better),
                    "numerator": d.numerator if rate else None, "denominator": d.denominator if rate else None})
    return out


def scoring_body(scoring: Any) -> dict[str, Any]:
    """A scoring as the service's requests carry it: a points league's `weights`, or a category
    league's `categories` with no weights."""
    if scoring.is_categories:
        return {"weights": {}, "categories": categories_of(scoring)}
    return {"weights": points_weights(scoring)}


def board_scoring(league_info: Any, team_id: Optional[int] = None) -> dict[str, Any]:
    """The scoring a lineup board's values are under (the team's scoring preview honoured, as the
    lineup read prices its players), as the service takes it (`scoring_body`). The day's plan
    (`services.day_plan`) mixes engine prices with the board's values for players the engine doesn't
    carry, so both must be on one scale: points under the same weights (double-doubles included), or
    category value. With `team_id`, the saved team's scoring, as the streamer list values its free
    agents. Sync: run_db."""
    from services.player_value_service import PlayerValueService

    return scoring_body(PlayerValueService.scoring_for(league_info, team_id))


def _team(team: Optional[str]) -> Optional[str]:
    return normalize_nba_abbrev(team) if team else None


def player_in(p: lp.ProjPlayer) -> dict[str, Any]:
    """A player as the league request names him: the engine prices him, or he plays no games."""
    return {
        "name": p.name, "espn_id": p.espn_id, "player_id": p.player_id, "team": _team(p.team),
        "slots": sorted(p.slots), "slot": p.slot,
    }


def league_request(league: lp.League, weeks: Sequence[lp.DatedWeek], today: date, weights: Mapping[str, float],
                   *, seed: int = 0, runs: int = lp.SIMULATIONS,
                   free_agents: Sequence[lp.ProjPlayer] = ()) -> dict[str, Any]:
    """One league as the service takes it (`fantasy::request::LeagueRequest`)."""
    left = None
    if league.today_left is not None:
        left = {}
        for team, share in league.today_left.items():
            code = _team(team)
            if code:
                left[code] = min(left.get(code, 1.0), float(share))
    return {
        "today": today.isoformat(),
        "weights": dict(weights),
        "weeks": [{"number": int(w.number), "start": w.start.isoformat(), "days": len(w.days)} for w in weeks],
        "periods": {str(m): [int(w) for w in ws] for m, ws in league.periods.items()},
        "current_matchup": int(league.current_matchup),
        "regular_season_matchups": int(league.regular_season_matchups),
        "playoff_teams": int(league.playoff_teams),
        "reseed": bool(league.reseed),
        "mine": league.mine,
        "roster_slots": {k: int(v) for k, v in league.roster_slots.items()},
        "today_left": left,
        "standings": [{"league_team_id": s.league_team_id, "team_name": s.team_name, "rank": s.rank,
                       "wins": s.wins, "losses": s.losses, "ties": s.ties,
                       "points_for": float(s.points_for or 0.0), "points_against": float(s.points_against or 0.0)}
                      for s in league.standings],
        "schedule": [{"matchup": p.matchup, "home": p.home, "away": p.away, "home_score": p.home_score,
                      "away_score": p.away_score, "winner": p.winner} for p in league.schedule],
        "rosters": [{"league_team_id": r.league_team_id, "team_name": r.team_name,
                     "players": [player_in(p) for p in r.players]} for r in league.rosters],
        "free_agents": [player_in(p) for p in free_agents],
        "seed": int(seed),
        "runs": int(runs),
    }


unavailable = optimizer_client.unavailable
failed = optimizer_client.failed
Paused = optimizer_client.Paused


def answer(kind: str, body: Mapping[str, Any], context: Optional[Mapping[str, Any]] = None, *,
           check: Optional[Callable[[Mapping[str, Any]], None]] = None,
           on_failure: Optional[Callable[[Exception], None]] = None) -> dict[str, Any]:
    """The service's answer to `kind` (`PATHS`), with `engine` (the state it priced from) and
    `ms`. Raises `unavailable()` when the service can't answer (see the module docstring). `check`
    raises ValueError (or KeyError, TypeError) on an answer the caller can't use. Raises
    `BadRequestError` with the league's own code when the service refuses the question (422).
    `on_failure` hears the exception of a call that failed (a timeout, say)."""
    ctx = dict(context or {})
    if not optimizer_client.enabled():
        raise failed(kind, RuntimeError("the features service isn't set up"), ctx)
    started = time.perf_counter()
    try:
        result = optimizer_client.post(PATHS[kind], body, TIMEOUTS.get(kind, TIMEOUT))
        if not isinstance(result, dict):
            raise ValueError("an answer that is not an object")
        engine = result.get("engine")
        if not (engine is None and kind in ENGINE_OPTIONAL):
            if not isinstance(engine, dict):
                raise ValueError("an answer without its engine state")
            as_of = engine.get("as_of")
            if not isinstance(as_of, str):
                raise ValueError("an answer without its engine morning")
            date.fromisoformat(as_of)                 # the callers stamp the answer with it
        if check is not None:
            check(result)
    except httpx.HTTPStatusError as exc:
        refused = _refused(exc.response)
        if refused is not None:
            raise BadRequestError(*refused) from None
        optimizer_client.answer_failed(kind, exc, ctx)
        if on_failure is not None:
            on_failure(exc)
        raise unavailable() from None
    except Exception as exc:
        optimizer_client.answer_failed(kind, exc, ctx)
        if on_failure is not None:
            on_failure(exc)
        raise unavailable() from None
    rust_ms = (time.perf_counter() - started) * 1000
    league = body.get("league", body)
    engine = result.get("engine") or {}
    log.info("optimizer_answered", endpoint=kind, rust_ms=round(rust_ms, 1), service_ms=result.get("ms"),
             teams=len(league.get("rosters") or ()), free_agents=len(league.get("free_agents") or ()),
             engine_as_of=engine.get("as_of"), engine_version=engine.get("version"), **ctx)
    return result


def _refused(response: httpx.Response) -> Optional[tuple[str, str]]:
    """(code, message) of a question the league can't take: a 422 with its code."""
    if response.status_code != 422:
        return None
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    code, message = body.get("code"), body.get("error")
    if not isinstance(code, str) or not isinstance(message, str):
        return None
    return code, message
