"""
Category scores over a pool of stat lines, worked out by the features service ("Facts in Python,
processing in Rust", steps 5c and 5d).

Three readers score a pool on a set of categories: the stats rankings (Scout's stats boards and a
league's own rankings, `services.rankings_service`), the recent value a category league's streamer
list shows (`PlayerValueService`), and Dime's matchup-weighted stream plans (`services.ai.fantasy`).
The backend only reads and lays out:

- The reader loads its pool as before (a rolling window's lines, the season's, last season's).
- `request_of` writes it as one request (`features.StatsRequest`): each player's line per
  game on the stats the categories need, his fantasy points per game to order equal scores, the
  categories (a rate with its makes and attempts), and for Dime the matchup's projected totals
  and the games a streamed spot plays.
- The service scores and ranks the pool (`fantasy::stats::scores`): each z-score, the score, the
  category value, and with a matchup the value weighed toward its close categories.
- `scored_of`, `values_of` and `weighed_of` read the answer back in the shapes the readers lay out.

`scores`, `pool_values` and `matchup_values` are the whole trips. No Python scores a pool since
step 5d: when the service isn't set up, can't answer, or answers something that isn't the pool's,
each raises `fantasy_client.unavailable()` (503 `PRICING_UNAVAILABLE`), and the reader's caller
sees that error instead of a figure. An empty pool asks nobody.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional, Sequence

from typestry import features

from services import fantasy_client
from services.scoring.category_rank import PoolRow, ScoredRow, check_rankable
from services.scoring.models import CategoryDef

# A matchup's projected totals by category key: (yours, the opponent's).
Totals = Mapping[str, tuple[float, float]]


@dataclass(frozen=True)
class Weighed:
    """A pool valued for one matchup: each player's value, and each category's margin and weight."""
    values: dict[int, float]                 # player id -> matchup value
    weights: list[features.CategoryWeight]   # in the categories' order


def request_of(pool: Sequence[PoolRow], cat_defs: Sequence[CategoryDef], *,
               totals: Optional[Totals] = None, games: Optional[float] = None) -> features.StatsRequest:
    """One pool as the service takes it. With `totals` (and `games`), the matchup to weigh the values
    toward."""
    categories = [fantasy_client.category_of(c.key, bool(c.higher_is_better)) for c in cat_defs]
    # what each is scored on: its own figure, or a rate's makes and attempts
    scored_on = {stat for c in categories for stat in (c.get("numerator") or c["key"], c.get("denominator"))}
    stats = sorted(stat for stat in scored_on if stat)
    body: features.StatsRequest = {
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


def _check(pool: Sequence[PoolRow], cat_defs: Sequence[CategoryDef], weighed: bool
           ) -> Callable[[features.StatsAnswer], None]:
    """Checks what the contract can't say: the answer is this pool, each player once, scored on the
    categories sent and, with a matchup, weighed on them."""
    ids = sorted(int(row.id) for row in pool)
    keys = [c.key for c in cat_defs]

    def check(answer: features.StatsAnswer) -> None:
        rows, weights = answer["rows"], answer["weights"]
        if sorted(row["id"] for row in rows) != ids:
            raise ValueError("an answer that is not the pool")
        for row in rows:
            if set(row["values"]) != set(keys) or set(row["z"]) != set(keys):
                raise ValueError("an answer that doesn't score the categories asked")
            if row["value"] < 0:
                raise ValueError("an answer with a value below zero")
            if weighed and (row["matchup_value"] is None or row["matchup_value"] < 0):
                raise ValueError("an answer without a matchup value, or with one below zero")
        if not weighed:
            return
        if weights is None or [w["key"] for w in weights] != keys:
            raise ValueError("an answer that doesn't weigh the categories asked")
        if not all(0.0 <= w["weight"] <= 1.0 for w in weights):
            raise ValueError("an answer with a weight outside 0 to 1")

    return check


def scored_of(answer: features.StatsAnswer, pool: Sequence[PoolRow], cat_defs: Sequence[CategoryDef]
              ) -> list[ScoredRow]:
    """The answer as the rankings lay it out: the pool's rows best first, each with its display
    values, z-scores and score, the categories in the order asked."""
    by_id = {int(row.id): row for row in pool}
    keys = [c.key for c in cat_defs]
    return [ScoredRow(row=by_id[r["id"]], values={key: r["values"][key] for key in keys},
                      z={key: r["z"][key] for key in keys}, score=r["score"])
            for r in answer["rows"]]


def values_of(answer: features.StatsAnswer) -> dict[int, tuple[float, float]]:
    """The answer as a league's values read it: player id -> (category value, score)."""
    return {r["id"]: (r["value"], r["score"]) for r in answer["rows"]}


def weighed_of(answer: features.StatsAnswer) -> Weighed:
    return Weighed(values={r["id"]: r["matchup_value"] for r in answer["rows"] if r["matchup_value"] is not None},
                   weights=answer["weights"] or [])


def ask(pool: Sequence[PoolRow], cat_defs: Sequence[CategoryDef], context: Mapping[str, Any], *,
        totals: Optional[Totals] = None, games: Optional[float] = None) -> features.StatsAnswer:
    """The service's answer for one pool. Raises `fantasy_client.unavailable()` (503) when it can't
    answer or the answer isn't the pool's. Blocks on the network: call it off the event loop."""
    body = request_of(pool, cat_defs, totals=totals, games=games)
    ctx = {**context, "players": len(pool)}
    return fantasy_client.answer(features.STATS_CATEGORIES, body, ctx, check=_check(pool, cat_defs, totals is not None))


async def scores(pool: Sequence[PoolRow], cat_defs: Sequence[CategoryDef], *, caller: str) -> list[ScoredRow]:
    """Every pool row scored on each category and ranked, by the features service. Raises
    ValueError for a category that can't be ranked, and 503 when the service can't answer."""
    check_rankable(cat_defs)
    if not pool:
        return []
    answer = await asyncio.to_thread(ask, pool, cat_defs, {"caller": caller})
    return scored_of(answer, pool, cat_defs)


def pool_values(pool: Sequence[PoolRow], cat_defs: Sequence[CategoryDef], *, caller: str) -> dict[int, tuple[float, float]]:
    """Player id -> (category value, score) for the pool, by the features service; 503 when it
    can't answer. Blocks on the network: call it off the event loop and off the database's
    threads."""
    check_rankable(cat_defs)
    # only a player with a game played is scored against the others, and only he carries a value
    eligible = [row for row in pool if row.gp >= 1]
    if not eligible:
        return {}
    return values_of(ask(eligible, cat_defs, {"caller": caller}))


async def matchup_values(pool: Sequence[PoolRow], cat_defs: Sequence[CategoryDef], totals: Totals, games: float, *,
                         caller: str) -> Weighed:
    """The pool valued toward one matchup's close categories, by the features service; 503 when
    it can't answer. An empty pool weighs nothing and asks nobody."""
    check_rankable(cat_defs)
    if not pool:
        return Weighed(values={}, weights=[])
    answer = await asyncio.to_thread(ask, pool, cat_defs, {"caller": caller}, totals=totals, games=games)
    return weighed_of(answer)
