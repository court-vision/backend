"""
Category scores over a pool of stat lines, worked out by the features service ("Facts in Python,
processing in Rust", step 5c).

`services.scoring.category_rank.compute_category_scores` z-scored a pool in Python for three
readers: the stats rankings (Scout's stats boards and a league's own rankings,
`services.rankings_service`), the recent value a category league's streamer list shows
(`PlayerValueService`, through `category_value`), and Dime's matchup-weighted stream plans
(`services.ai.fantasy`, with the weighting of `services.stream_value`). Here the backend only
reads and lays out:

- The reader loads its pool as before (a rolling window's lines, the season's, last season's).
- `request_of` writes it as one request (`fantasy::stats::StatsRequest`): each player's line per
  game on the stats the categories need, his fantasy points per game to order equal scores, the
  categories (a rate with its makes and attempts), and for Dime the matchup's projected totals
  and the games a streamed spot plays.
- The service scores and ranks the pool (`fantasy::stats::scores`): each z-score, the score, the
  category value, and with a matchup the value weighed toward its close categories.
- `scored_of`, `values_of` and `weighed_of` read the answer back in the shapes the readers lay out.

`scores`, `pool_values` and `matchup_values` are the whole trips. Each asks the service first and
answers from the Python when the service isn't set up or can't answer (logged
`stats_categories_python_answered`). That fallback goes with the Python twins in step 5d.
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional, Sequence

from core.compute import run_cpu
from core.errors import ServiceUnavailableError
from core.logging import get_logger
from services import fantasy_client, optimizer_client
from services.scoring.category_rank import PoolRow, ScoredRow, check_rankable, compute_category_scores
from services.scoring.category_value import category_values
from services.scoring.models import CategoryDef
from services.scoring.vocab import STATS

log = get_logger("category_scores")

KIND = "stats_categories"

# A matchup's projected totals by category key: (yours, the opponent's).
Totals = Mapping[str, tuple[float, float]]


@dataclass(frozen=True)
class Weighed:
    """A pool valued for one matchup: each player's value, and each category's margin and weight."""
    values: dict[int, float]                 # player id -> matchup value
    weights: list[dict[str, Any]]            # {"key", "margin", "weight"}, in the categories' order


def _category(c: CategoryDef) -> dict[str, Any]:
    """A category as the service takes it (`fantasy::valuation::Category`). Whether it is a rate is
    the vocabulary's word, as `compute_category_scores` reads it."""
    d = STATS[c.key]
    return {"key": c.key, "higher_is_better": bool(c.higher_is_better),
            "numerator": d.numerator if d.is_rate else None, "denominator": d.denominator if d.is_rate else None}


def request_of(pool: Sequence[PoolRow], cat_defs: Sequence[CategoryDef], *,
               totals: Optional[Totals] = None, games: Optional[float] = None) -> dict[str, Any]:
    """One pool as the service takes it (`fantasy::stats::StatsRequest`). With `totals` (and
    `games`), the matchup to weigh the values toward."""
    categories = [_category(c) for c in cat_defs]
    stats = sorted({key for c in categories
                    for key in ((c["numerator"], c["denominator"]) if c["numerator"] else (c["key"],))})
    body: dict[str, Any] = {
        "categories": categories,
        "rows": [{"id": int(row.id), "line": {key: float(getattr(row.line, key, 0.0)) for key in stats},
                  "tiebreak": float(row.fpts_avg)} for row in pool],
    }
    if totals is not None:
        body["matchup"] = {
            "margins": [{"key": c.key, "you": float(totals[c.key][0]), "opp": float(totals[c.key][1])}
                        for c in cat_defs],
            "games": float(games or 0.0),
        }
    return body


def _number(value: Any, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"an answer whose {what} is not a number")
    return float(value)


def _check(pool: Sequence[PoolRow], cat_defs: Sequence[CategoryDef], weighed: bool) -> Callable[[Mapping[str, Any]], None]:
    """Reads the answer before it is used: every player of the pool once, each with every
    category's figures, and with a matchup every category's weight."""
    ids = {int(row.id) for row in pool}
    keys = [c.key for c in cat_defs]

    def check(answer: Mapping[str, Any]) -> None:
        rows = answer["rows"]
        if not isinstance(rows, list) or len(rows) != len(pool):
            raise ValueError("an answer that is not the pool")
        seen: set[int] = set()
        for row in rows:
            pid = row["id"]
            if isinstance(pid, bool) or not isinstance(pid, int) or pid not in ids or pid in seen:
                raise ValueError("an answer with a player the pool doesn't hold once")
            seen.add(pid)
            values, z = row["values"], row["z"]
            if set(values) != set(keys) or set(z) != set(keys):
                raise ValueError("an answer that doesn't score the categories asked")
            for key in keys:
                if values[key] is not None:
                    _number(values[key], f"{key} value")
                _number(z[key], f"{key} z-score")
            _number(row["score"], "score")
            if _number(row["value"], "value") < 0:
                raise ValueError("an answer with a value below zero")
            if weighed and _number(row["matchup_value"], "matchup value") < 0:
                raise ValueError("an answer with a matchup value below zero")
        weights = answer.get("weights")
        if not weighed:
            return
        if not isinstance(weights, list) or [w["key"] for w in weights] != keys:
            raise ValueError("an answer that doesn't weigh the categories asked")
        for w in weights:
            _number(w["margin"], "margin")
            if not 0.0 <= _number(w["weight"], "weight") <= 1.0:
                raise ValueError("an answer with a weight outside 0 to 1")

    return check


def scored_of(answer: Mapping[str, Any], pool: Sequence[PoolRow], cat_defs: Sequence[CategoryDef]) -> list[ScoredRow]:
    """The answer as `compute_category_scores` gave it: the pool's rows best first, each with its
    display values, z-scores and score, the categories in the order asked."""
    by_id = {int(row.id): row for row in pool}
    keys = [c.key for c in cat_defs]
    return [ScoredRow(row=by_id[r["id"]],
                      values={key: (None if r["values"][key] is None else float(r["values"][key])) for key in keys},
                      z={key: float(r["z"][key]) for key in keys},
                      score=float(r["score"]))
            for r in answer["rows"]]


def values_of(answer: Mapping[str, Any]) -> dict[int, tuple[float, float]]:
    """The answer as `category_values` gave it: player id -> (category value, score)."""
    return {r["id"]: (float(r["value"]), float(r["score"])) for r in answer["rows"]}


def weighed_of(answer: Mapping[str, Any]) -> Weighed:
    return Weighed(values={r["id"]: float(r["matchup_value"]) for r in answer["rows"]},
                   weights=[{"key": w["key"], "margin": float(w["margin"]), "weight": float(w["weight"])}
                            for w in answer["weights"]])


def ask(pool: Sequence[PoolRow], cat_defs: Sequence[CategoryDef], context: Mapping[str, Any], *,
        totals: Optional[Totals] = None, games: Optional[float] = None) -> dict[str, Any]:
    """The service's answer for one pool. Raises `fantasy_client.unavailable()` (503) when it can't
    answer or the answer doesn't read back. Blocks on the network: call it off the event loop."""
    body = request_of(pool, cat_defs, totals=totals, games=games)
    ctx = {**context, "players": len(pool)}
    return fantasy_client.answer(KIND, body, ctx, check=_check(pool, cat_defs, totals is not None))


def _python_answered(caller: str, pool: Sequence[PoolRow]) -> None:
    log.warning("stats_categories_python_answered", caller=caller, players=len(pool))


async def scores(pool: Sequence[PoolRow], cat_defs: Sequence[CategoryDef], *, caller: str) -> list[ScoredRow]:
    """Every pool row scored on each category and ranked, by the features service; by the Python
    when it can't answer. Raises ValueError for a category that can't be ranked."""
    check_rankable(cat_defs)
    if not pool:
        return []
    if optimizer_client.enabled():
        try:
            answer = await asyncio.to_thread(ask, pool, cat_defs, {"caller": caller})
            return scored_of(answer, pool, cat_defs)
        except ServiceUnavailableError:
            _python_answered(caller, pool)
    return await run_cpu("stats.categories.python", compute_category_scores, list(pool), list(cat_defs))


def pool_values(pool: Sequence[PoolRow], cat_defs: Sequence[CategoryDef], *, caller: str) -> dict[int, tuple[float, float]]:
    """Player id -> (category value, score) for the pool, by the features service; by the Python
    (`category_values`) when it can't answer. Blocks on the network: call it off the event loop
    and off the database's threads."""
    check_rankable(cat_defs)
    # `category_values` scores the rows with a game played, and only they carry a value
    eligible = [row for row in pool if row.gp >= 1]
    if not eligible:
        return {}
    if optimizer_client.enabled():
        try:
            return values_of(ask(eligible, cat_defs, {"caller": caller}))
        except ServiceUnavailableError:
            _python_answered(caller, eligible)
    return category_values(eligible, list(cat_defs))


async def matchup_values(pool: Sequence[PoolRow], cat_defs: Sequence[CategoryDef], totals: Totals, games: float, *,
                         caller: str) -> Optional[Weighed]:
    """The pool valued toward one matchup's close categories, by the features service. None when
    it isn't set up or can't answer: the caller then works it out in Python."""
    check_rankable(cat_defs)
    if not pool or not optimizer_client.enabled():
        return None
    try:
        answer = await asyncio.to_thread(ask, pool, cat_defs, {"caller": caller}, totals=totals, games=games)
        return weighed_of(answer)
    except ServiceUnavailableError:
        _python_answered(caller, pool)
        return None
