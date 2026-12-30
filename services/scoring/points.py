"""Points-league scoring: a linear combination of counting stats."""

from typing import Mapping, Optional

from services.scoring.models import StatLine
from cv_core.scoring_vocab import DEFAULT_POINT_WEIGHTS
from cv_core.sports import NBA, Sport


class PointsScoring:
    format = "points"

    def __init__(self, weights: Mapping[str, float], sport: Sport = NBA,
                 position_weights: Optional[Mapping[str, Mapping[str, float]]] = None):
        # Rate stats cannot carry point weights; parsers reject them upstream.
        counts = {k for k, d in sport.stats.items() if not d.is_rate}
        self.sport = sport
        self.weights: dict[str, float] = {k: float(v) for k, v in weights.items() if k in counts and v}
        # A position's own weight stands in place of the league's, a zero too
        self.position_weights: dict[str, dict[str, float]] = {
            position: {k: float(v) for k, v in own.items() if k in counts}
            for position, own in (position_weights or {}).items()
        }

    def score(self, line: StatLine) -> float:
        return sum(w * line.get(k) for k, w in self.weights.items())

    def of(self, position: Optional[str]) -> dict[str, float]:
        """What a player at `position` is paid, by stat."""
        own = self.position_weights.get(position or "")
        return self.weights if not own else {k: w for k, w in (self.weights | own).items() if w}

    def points(self, line: Mapping[str, float], position: Optional[str]) -> float:
        """The points of a line by stat key; a stat that isn't in it is zero."""
        return sum(w * float(line.get(k) or 0.0) for k, w in self.of(position).items())

    @property
    def uses_game_only_stats(self) -> bool:
        """dd/td are only derivable per game, so averages cannot be scored directly."""
        return any(k in self.weights for k in ("dd", "td"))

    @property
    def is_default(self) -> bool:
        return self.sport is NBA and self.weights == {k: float(v) for k, v in DEFAULT_POINT_WEIGHTS.items()}

    def __repr__(self):
        return f"PointsScoring({self.weights})"


DEFAULT_POINTS = PointsScoring(DEFAULT_POINT_WEIGHTS)
