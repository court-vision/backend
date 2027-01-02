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
matchup's lanes, with your players' points per game beside them).

- `answer(route, body)` asks one of the service's routes (`typestry.features`: the route's constant
  carries its path, its body's type and its answer's, off the service's own contract). When the
  service isn't set up (`optimizer_client.enabled`), has no engine state (503) or the call fails, it
  raises `unavailable()` (503, `PRICING_UNAVAILABLE`): logged `optimizer_answer_failed` and a failed
  point of the metric `features.answer`, both under the route's name. An answer that isn't the
  contract's is a failed call. Nothing works it out in Python any more (step 7c): a desk shows the
  error, Dime says it couldn't price, a job skips the team. A move the league can't take comes back
  422 with the league's own code and message, raised as the same `BadRequestError`. A caller's
  `check` reads the answer before it is used, for what the contract can't say (that it is about the
  players sent, in their order): an answer it refuses counts as a failed call too.
- Blocks on the network: call it off the event loop (`asyncio.to_thread`).
- Step 4a adds the day's lineup (`day_plan`, asked by `services.moves.day_plan`) and step 4b the
  streamer list and the day's swap (`streamers_rank`, asked by `services.numbers.stream_rank`), answered
  without engine state too: they then work on the values sent (a day plan only on a board the
  engine priced before, `day_plan.priced`, since step 7e).
- Step 4c adds the matchup's what-if and win chance (`matchup_whatif`, asked by
  `services.numbers.matchup_whatif`): it needs engine state, since without it the figures are Python's own.
- Step 7b prices every league (`board_scoring`): a category league sends its categories (the service
  prices a night at the category value of the engine's line, the scale of our stored category
  values), and a points league that scores double-doubles sends their weights (the service prices the
  line's chance of one).
- Step 7c deleted the Python twins: every one of these questions is the service's alone.
- Step 5a adds the Draft lab's board (`draft_board`, asked by `services.drafts.draft_board_engine`) and
  step 5b the draft recap (`draft_recap`, asked by `services.drafts.draft_recap_engine`) and the mock
  seats' picks (`draft_mock`, asked by `services.drafts.draft_mock_service`). Step 5c adds the category
  scores of a pool of stat lines (`stats_categories`, asked by `services.numbers.category_scores_engine`):
  the stats rankings, a category league's recent value and Dime's matchup-weighted values.
- Step 5d deleted their Python twins too: a board, a recap, a mock seat's pick or a pool's category
  scores the service can't answer is the same 503.
- The terminal's step 2a adds a team's matchup week (`team_week`, asked by `services.desks.team_week`):
  the Week desk's week math on the facts sent, answered without engine state.
- The Week desk itself is drawn from two more (`services.desks.week_desk`), also on the facts sent:
  `week_desk`, what a press leaves staged and everything the desk shows for it, and
  `week_desk_market`, the free agents weighed against that week.
- The terminal's step 2b adds its macros (`terminal_macro`, asked by `services.desks.week_desk`): who
  `@fa:5`, `@worst`, `@out`, `@idle`, `@bench` and `@opp` name on the desk's week as ESPN holds it.
- Step 2c adds its writes (`terminal_plan`, asked by `services.desks.week_desk`): what `swap`, `start`,
  `bench`, `drop` and `add` would do on that week, and the write that makes it.
- What the terminal reads to manage a team day to day (`terminal_read`, asked by
  `services.desks.terminal_reads`): the matchup spot against spot, the free agents by what each adds, the
  roster, a night's games and the scheduled pickups, on the same week.
"""

from __future__ import annotations

import time
from datetime import date
from typing import Any, Callable, Mapping, NotRequired, Optional, Sequence, TypedDict, TypeVar, cast

import httpx  # noqa: TID251 features' client, its league half
from pydantic import BaseModel
from typestry import Route, features

from cv_core.errors import BadRequestError
from cv_core.league_scoring import CategorySpec
from cv_core.logging import get_logger
from cv_core.sports import NBA, Sport
from services.numbers import league_projection as lp
from services.numbers import optimizer_client
from cv_core.espn_vocab import normalize_nba_abbrev

log = get_logger("optimizer")

# A projection plays 10,000 runs in tens of milliseconds; a move plays two. A user waits on these.
TIMEOUT = httpx.Timeout(10.0, connect=0.5)
TIMEOUTS: Mapping[Route[Any, Any], httpx.Timeout] = {
    # A window's line is up to 4 matchups of up to 7 solves each
    features.LEAGUE_LINE: httpx.Timeout(20.0, connect=0.5),
    # One board plans in well under a millisecond; auto-lineup and the late scratches wait on
    # it, and a timeout pauses the asks for a while (`services.moves.day_plan`)
    features.DAY_PLAN: httpx.Timeout(2.0, connect=0.5),
    # A list of 300 free agents prices in about a millisecond; the Week desk's market waits on it
    features.STREAMERS_RANK: httpx.Timeout(2.0, connect=0.5),
    # A board's players price in well under a millisecond; every lineup read waits on it
    features.PLAYERS_SEASON: httpx.Timeout(2.0, connect=0.5),
    # Two rosters' games left price in well under a millisecond; Dime and the Home desk wait on it
    features.MATCHUP_WHATIF: httpx.Timeout(2.0, connect=0.5),
    # A room's board values in a few tens of milliseconds; the room refetches it on every pick
    # (`services.drafts.draft_board_engine`)
    features.DRAFT_BOARD: httpx.Timeout(5.0, connect=0.5),
    # A recap values the same pool once and grades the picks (`services.drafts.draft_recap_engine`)
    features.DRAFT_RECAP: httpx.Timeout(5.0, connect=0.5),
    # The mock seats' picks are a few hundred draws; the room waits on them with nothing
    # written yet (`services.drafts.draft_mock_service`)
    features.DRAFT_MOCK: httpx.Timeout(3.0, connect=0.5),
    # A pool of some 500 lines scores in a few milliseconds; a rankings page, the streamer
    # list and Dime's plan wait on it (`services.numbers.category_scores_engine`)
    features.STATS_CATEGORIES: httpx.Timeout(2.0, connect=0.5),
    # A team's week lays out in about a millisecond; the Week desk and the terminal wait on it
    features.TEAM_WEEK: httpx.Timeout(2.0, connect=0.5),
    # A press on the Week desk is some 5 ms of work and a market of 120 free agents some 15; the
    # user waits on both
    features.WEEK_DESK: httpx.Timeout(2.0, connect=0.5),
    features.WEEK_DESK_MARKET: httpx.Timeout(2.0, connect=0.5),
    # A macro is at most 40 weeks worked out (`@fa`), a few milliseconds; the terminal waits on it
    features.TERMINAL_MACRO: httpx.Timeout(2.0, connect=0.5),
    # A write's plan is a few milliseconds of work; the terminal waits on it, and a send plans
    # it again before ESPN is asked
    features.TERMINAL_PLAN: httpx.Timeout(2.0, connect=0.5),
    # A read is a week laid out once, or 150 times for the free agents; the terminal waits on it
    features.TERMINAL_READ: httpx.Timeout(2.0, connect=0.5),
}
# The contract says which answers always name the engine state they were priced from (the league's)
# and which carry none (a team's week, its macros, writes and reads, the category scores: they
# read only the facts sent). It lets the rest answer without one, and most of those are still an
# answer: the day's plan orders by the board's own values (`services.moves.day_plan`), the streamer list by
# the stored averages (`services.numbers.stream_rank`), a draft board, its recap and the mock seats stand on
# the blend or the market's order. These two are nothing but prices, so without the engine they are
# failed calls.
NEEDS_ENGINE: frozenset[Route[Any, Any]] = frozenset({features.PLAYERS_SEASON, features.MATCHUP_WHATIF})
# The engine's stat keys and minutes, the stats its line carries, and the double-double and
# triple-double, which the service prices as the line's chance of one (`fantasy::scoring::tens`).
ENGINE_STATS = ("pts", "reb", "ast", "stl", "blk", "tov", "fgm", "fga", "fg3m", "fg3a", "ftm", "fta", "min",
                "dd", "td")


def points_weights(scoring: Any) -> dict[str, float]:
    """A points scoring's weights, kept to what the service prices: a weight on any other basketball
    stat (offensive rebounds, fouls) scores nothing. Every football stat is priced."""
    kept = scoring.points.weights.items()
    if scoring.points.sport is NBA:
        return {k: float(w) for k, w in kept if k in ENGINE_STATS and w}
    return {k: float(w) for k, w in kept if w}


def league_weights(league_info: Any) -> dict[str, float]:
    """The league's own points per stat (never the team's display preview), as the service prices
    them (`points_weights`). Sync: runs through run_db."""
    from services.scoring.player_value_service import PlayerValueService

    return points_weights(PlayerValueService.scoring_for(league_info.model_copy(update={"scoring_preview": None})))


def league_paid(league_info: Any) -> SportScoring:
    """The league's sport, and what each position is paid in it (`sport_scoring`). Sync: runs through run_db."""
    from services.scoring.player_value_service import PlayerValueService

    return sport_scoring(PlayerValueService.scoring_for(league_info))


class SportScoring(TypedDict):
    """The sport a question is about and, where it pays by position, what each is paid instead. Neither
    is sent for basketball, which the service takes a question that names none to be."""

    sport: NotRequired[features.Sport]
    position_weights: NotRequired[dict[str, dict[str, float]]]


class Scoring(SportScoring):
    """A scoring as the service's requests carry it: a points league's `weights`, or a category
    league's `categories` with no weights."""

    weights: dict[str, float]
    categories: NotRequired[list[features.Category]]


def sport_scoring(scoring: Any) -> SportScoring:
    """`SportScoring` of a resolved scoring."""
    points = scoring.points
    if points.sport is NBA:
        return {}
    return {"sport": cast(features.Sport, points.sport.key), "position_weights": {p: dict(w) for p, w in points.position_weights.items()}}


Asked = TypeVar("Asked", features.DraftRequest, features.MockRequest)


def of_its_sport(body: Asked, sport: Sport) -> Asked:
    """A request that says its sport in a field of its own, and nothing for basketball."""
    if sport is not NBA:
        body["sport"] = cast(features.Sport, sport.key)
    return body


def paid_part(scoring: Optional[Mapping[str, Any]], sport: Sport) -> SportScoring:
    """What a request beside a `Scoring` says of its sport, and nothing for basketball. `scoring` may be
    None: a board whose values aren't on the league's."""
    if sport is NBA:
        return {}
    return {"sport": cast(features.Sport, sport.key), "position_weights": dict((scoring or {}).get("position_weights") or {})}


def category_of(category: CategorySpec) -> features.Category:
    """A category as the service takes it. Whether it is a rate, and of which makes and attempts, is
    its sport's word."""
    own, plus = (*category.ratios, None, None)[:2]
    out: features.Category = {
        "key": category.key, "higher_is_better": bool(category.higher_is_better),
        "numerator": own.numerator if own else None, "denominator": own.denominator if own else None,
    }
    if own is not None and own.per != 1:
        out["per"] = own.per
    if plus is not None:            # two rates added up: OPS
        out["plus"] = {"numerator": plus.numerator, "denominator": plus.denominator, "per": plus.per}
    return out


def categories_of(scoring: Any) -> list[features.Category]:
    """A category scoring's categories as the service takes them. Its sport's standard ones when the
    scoring names none (`category_value.rankable_categories`)."""
    from services.scoring.category_value import default_category_defs

    cats = scoring.categories.categories if scoring.categories is not None else []
    return [category_of(c) for c in cats or default_category_defs(scoring.sport)]


def scoring_body(scoring: Any) -> Scoring:
    """A scoring as the service's requests carry it (`Scoring`)."""
    if scoring.is_categories:
        return {"weights": {}, "categories": categories_of(scoring), **sport_scoring(scoring)}
    return {"weights": points_weights(scoring), **sport_scoring(scoring)}


def board_scoring(league_info: Any, team_id: Optional[int] = None) -> Scoring:
    """The scoring a lineup board's values are under (the team's scoring preview honoured, as the
    lineup read prices its players), as the service takes it (`scoring_body`). The day's plan
    (`services.moves.day_plan`) mixes engine prices with the board's values for players the engine doesn't
    carry, so both must be on one scale: points under the same weights (double-doubles included), or
    category value. With `team_id`, the saved team's scoring, as the streamer list values its free
    agents. Sync: run_db."""
    from services.scoring.player_value_service import PlayerValueService

    return scoring_body(PlayerValueService.scoring_for(league_info, team_id))


def _team(team: Optional[str], sport: str = NBA.key) -> Optional[str]:
    if not team:
        return None
    return normalize_nba_abbrev(team) if sport == NBA.key else team


def player_in(p: lp.ProjPlayer, sport: str = NBA.key) -> features.PlayerIn:
    """A player as the league request names him: the engine prices him, or he plays no games."""
    return {
        "name": p.name, "espn_id": p.espn_id, "player_id": p.player_id, "team": _team(p.team, sport),
        "slots": sorted(p.slots), "slot": p.slot,
    }


def league_request(league: lp.League, weeks: Sequence[lp.DatedWeek], today: date, weights: Mapping[str, float],
                   *, seed: int = 0, runs: int = lp.SIMULATIONS,
                   free_agents: Sequence[lp.ProjPlayer] = (),
                   paid: Optional[SportScoring] = None) -> features.LeagueRequest:
    """One league as the service takes it; `paid` (`sport_scoring`) for another sport than basketball."""
    paid = paid or {}
    sport = paid.get("sport") or NBA.key
    left: Optional[dict[str, float]] = None
    if league.today_left is not None:
        left = {}
        for team, share in league.today_left.items():
            code = _team(team, sport)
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
                     "players": [player_in(p, sport) for p in r.players]} for r in league.rosters],
        "free_agents": [player_in(p, sport) for p in free_agents],
        "seed": int(seed),
        "runs": int(runs),
        **paid,
    }


def dumped(model: Optional[BaseModel], *, by_alias: bool = False) -> Any:
    """One of our own models as the JSON the service reads it from (a matchup, a board, a free
    agent). Our models say more than the service reads, which passes over the rest, so a checker
    can't hold this to the contract: the tests do, on every body sent (tests/features_standin.py)."""
    return None if model is None else model.model_dump(mode="json", by_alias=by_alias)


def word(text: Optional[str]) -> Any:
    """A word the contract types as plain text where the desk's own model knows the words it can be
    (a value's source, an availability, a grade): passed to that model as it came, which refuses the
    answer when it is none of them. Type the word in features and this goes away."""
    return text


unavailable = optimizer_client.unavailable
failed = optimizer_client.failed
failed_here = optimizer_client.failed_here
Paused = optimizer_client.Paused
TimedOut = optimizer_client.TimedOut


def answer[Takes, Answers](route: Route[Takes, Answers], body: Takes, context: Optional[Mapping[str, Any]] = None, *,
                           check: Optional[Callable[[Answers], object]] = None,
                           on_failure: Optional[Callable[[Exception], None]] = None) -> Answers:
    """The service's answer to `route`, as its contract has it. Raises `unavailable()` when the
    service can't answer (see the module docstring). `check` raises ValueError (or KeyError,
    TypeError) on an answer the caller can't use. Raises `BadRequestError` with the league's own code
    when the service refuses the question (422). `on_failure` hears the exception of a call that
    failed (a timeout, say)."""
    ctx = dict(context or {})
    if not optimizer_client.enabled():
        raise failed(route.name, RuntimeError("the features service isn't set up"), ctx)
    started = time.perf_counter()
    try:
        result = optimizer_client.post(route, body, TIMEOUTS.get(route, TIMEOUT))
        rust_ms = optimizer_client.since(started)       # reading what it says is our own time
        engine = _engine(result)
        if engine is None and route in NEEDS_ENGINE:
            raise ValueError("an answer without its engine state")
        if engine is not None:
            date.fromisoformat(engine["as_of"])       # the callers stamp the answer with it
        if check is not None:
            check(result)
    except httpx.HTTPStatusError as exc:
        refused = _refused(exc.response)
        if refused is not None:
            optimizer_client.answered(route.name, optimizer_client.since(started))
            raise BadRequestError(*refused) from None
        optimizer_client.answer_failed(route.name, exc, ctx, optimizer_client.since(started))
        if on_failure is not None:
            on_failure(exc)
        raise unavailable() from None
    except Exception as exc:
        optimizer_client.answer_failed(route.name, exc, ctx, optimizer_client.since(started))
        if on_failure is not None:
            on_failure(exc)
        raise unavailable() from None
    service_ms = optimizer_client.own_ms(result)
    optimizer_client.answered(route.name, rust_ms, service_ms)
    log.info("optimizer_answered", endpoint=route.name, rust_ms=round(rust_ms, 1),
             service_ms=service_ms, **_size(body),
             engine_as_of=engine["as_of"] if engine else None, engine_version=engine["version"] if engine else None,
             **ctx)
    return result


def _engine(answer: object) -> Optional[features.EngineState]:
    """The engine state an answer was priced from, whichever route's it is; None from one that
    carries none."""
    return answer.get("engine") if isinstance(answer, dict) else None


def _size(body: object) -> dict[str, int]:
    """How big a question about a league was, for the log."""
    asked = body if isinstance(body, dict) else {}
    league = asked.get("league", asked)
    return {"teams": len(league.get("rosters") or ()), "free_agents": len(league.get("free_agents") or ())}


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
