"""Head-to-head category scoring: per-category team totals, comparisons, overlays, projections."""

from typing import Iterable, Mapping, Optional

from cv_core.scoring_vocab import rate_of
from services.scoring.models import (
    CategoryComparisonData,
    CategoryDef,
    CategoryItemResult,
    CategoryTeamScoreData,
    Line,
    sum_lines,
)


class CategoryScoring:
    format = "categories"
    RATE_EPS = 1e-6
    RATE_DECIMALS = 4

    def __init__(self, categories: list[CategoryDef], win_mode: str = "each_category"):
        self.categories = list(categories)
        self.win_mode = win_mode or "each_category"

    @property
    def keys(self) -> list[str]:
        return [c.key for c in self.categories]

    # ---- totals -------------------------------------------------------------

    def _rate(self, c: CategoryDef, counts: Mapping[str, float]) -> Optional[float]:
        """A rate category off the counts behind it. One with nothing to divide by is 0 where more is
        better, and has no total where less is: a staff that hasn't pitched hasn't the best ERA."""
        rate = rate_of(counts, c.ratios)
        if rate is not None:
            return round(rate, self.RATE_DECIMALS)
        return 0.0 if c.higher_is_better else None

    def totals_from_line(self, total: Line) -> dict[str, float]:
        """Each category's total; a rate that has none is left out (`_rate`)."""
        out: dict[str, float] = {}
        for c in self.categories:
            counts = {k: total.get(k) for r in c.ratios for k in (r.numerator, r.denominator)}
            value = self._rate(c, counts) if c.is_rate else total.get(c.key)
            if value is not None:
                out[c.key] = value
        return out

    def team_totals(self, lines: Iterable[Line]) -> dict[str, float]:
        return self.totals_from_line(sum_lines(lines))

    # ---- comparison ---------------------------------------------------------

    def compare(self, you: dict[str, float], opp: dict[str, float]) -> CategoryComparisonData:
        items: list[CategoryItemResult] = []
        wins = losses = ties = 0
        for c in self.categories:
            y = you.get(c.key)
            o = opp.get(c.key)
            if y is None or o is None:
                winner = "tie"
            else:
                diff = float(y) - float(o)
                if (c.is_rate and abs(diff) < self.RATE_EPS) or diff == 0:
                    winner = "tie"
                else:
                    winner = "you" if (diff > 0) == c.higher_is_better else "opp"
            if winner == "you":
                wins += 1
            elif winner == "opp":
                losses += 1
            else:
                ties += 1
            items.append(CategoryItemResult(
                key=c.key, label=c.label, you=float(y or 0), opp=float(o or 0),
                winner=winner, higher_is_better=c.higher_is_better, is_rate=c.is_rate,
            ))
        return CategoryComparisonData(items=items, wins=wins, losses=losses, ties=ties)

    @staticmethod
    def week_won(cmp: CategoryComparisonData) -> bool | None:
        """True/False for a decided week, None for a tie. Both win modes reduce to wins vs losses."""
        if cmp.wins > cmp.losses:
            return True
        if cmp.wins < cmp.losses:
            return False
        return None

    # ---- overlay / projection ----------------------------------------------

    def overlay(self, base: CategoryTeamScoreData, delta: Line) -> CategoryTeamScoreData:
        """Add raw stats (e.g. tonight's live box scores) on top of a provider snapshot.

        Counting categories add directly. Rate categories are recomputed from
        makes/attempts only when the base carries them; otherwise they are left
        untouched rather than approximated.
        """
        totals = dict(base.totals)
        raw = dict(base.raw) if base.raw is not None else None
        if raw is not None:
            raw = {k: v + delta.get(k) for k, v in raw.items()}
        for c in self.categories:
            if not c.is_rate:
                totals[c.key] = totals.get(c.key, 0.0) + delta.get(c.key)
            elif raw is not None and c.ratios and all(r.numerator in raw and r.denominator in raw for r in c.ratios):
                rate = self._rate(c, raw)
                if rate is not None:
                    totals[c.key] = rate
                else:
                    totals.pop(c.key, None)
        return CategoryTeamScoreData(totals=totals, raw=raw, wins=base.wins, losses=base.losses,
                                     ties=base.ties, live_adjusted=True)

    def project(self, base: CategoryTeamScoreData,
                roster: Iterable[tuple[Line, int, bool]]) -> dict[str, float]:
        """Project end-of-week totals: base + Σ(avg line × games remaining) for counted players."""
        future = sum_lines(avg.scaled(games) for avg, games, counts in roster if counts and games > 0)
        return self.overlay(base, future).totals
