"""Data shapes shared by the scoring engine: stat lines, league settings, category results."""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from functools import reduce
from operator import add
from typing import Any, ClassVar, Iterable, Mapping, Union

from cv_core.league_scoring import CategorySpec as CategoryDef

from cv_core.scoring_vocab import STATS


@dataclass
class StatLine:
    """Canonical raw stat totals for one player-game, one window, or one team.

    Rate stats (fg_pct, ft_pct, ...) are never stored; `get()` derives them from
    makes/attempts so they stay correct when lines are summed.
    """

    pts: float = 0.0
    reb: float = 0.0
    ast: float = 0.0
    stl: float = 0.0
    blk: float = 0.0
    tov: float = 0.0
    fgm: float = 0.0
    fga: float = 0.0
    fg3m: float = 0.0
    fg3a: float = 0.0
    ftm: float = 0.0
    fta: float = 0.0
    min: float = 0.0
    oreb: float = 0.0
    dreb: float = 0.0
    pf: float = 0.0
    dd: float = 0.0
    td: float = 0.0
    gp: float = 0.0

    # Columns shared by nba.player_game_stats / live_player_stats / player_rolling_stats / player_season_stats
    ROW_KEYS: ClassVar[tuple[str, ...]] = (
        "pts", "reb", "ast", "stl", "blk", "tov", "fgm", "fga", "fg3m", "fg3a", "ftm", "fta", "min",
    )

    @classmethod
    def field_names(cls) -> tuple[str, ...]:
        return tuple(f.name for f in fields(cls))

    @classmethod
    def from_row(cls, row: Any, gp: float = 1.0) -> "StatLine":
        return cls(**{k: float(getattr(row, k, 0) or 0) for k in cls.ROW_KEYS}, gp=gp)

    @classmethod
    def from_game_row(cls, row: Any) -> "StatLine":
        """Game-grain row: also derives double-double / triple-double flags."""
        return cls.from_row(row, gp=1.0).with_game_flags()

    def with_game_flags(self) -> "StatLine":
        """Set the double-double / triple-double flags of a one-game line (in place)."""
        tens = sum(1 for v in (self.pts, self.reb, self.ast, self.stl, self.blk) if v >= 10)
        self.dd = 1.0 if tens >= 2 else 0.0
        self.td = 1.0 if tens >= 3 else 0.0
        return self

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "StatLine":
        names = set(cls.field_names())
        return cls(**{k: float(v or 0) for k, v in d.items() if k in names})

    def get(self, key: str) -> float:
        d = STATS.get(key)
        if d is not None and d.is_rate:
            num = getattr(self, d.numerator, 0.0)
            den = getattr(self, d.denominator, 0.0)
            return num / den if den else 0.0
        return float(getattr(self, key, 0.0))

    def scaled(self, factor: float) -> "StatLine":
        return StatLine(**{k: getattr(self, k) * factor for k in self.field_names()})

    def __add__(self, other: "StatLine") -> "StatLine":
        return StatLine(**{k: getattr(self, k) + getattr(other, k) for k in self.field_names()})

    @staticmethod
    def sum(lines: Iterable["StatLine"]) -> "StatLine":
        total = StatLine()
        for line in lines:
            total = total + line
        return total

    def to_dict(self, keys: Iterable[str]) -> dict[str, float]:
        return {k: self.get(k) for k in keys}


class Counts(dict[str, float]):
    """A stat line of a sport that keeps its lines as maps by stat key; a stat that isn't in it is zero.
    It holds counts only: a rate is worked out from them where one is asked for."""

    def get(self, key: str, default: float = 0.0) -> float:     # type: ignore[override]
        return float(super().get(key) or default)

    def scaled(self, factor: float) -> "Counts":
        return Counts({k: v * factor for k, v in self.items()})

    def __add__(self, other: Mapping[str, float]) -> "Counts":
        return Counts({k: self.get(k) + float(other.get(k) or 0.0) for k in {**self, **other}})


#: A stat line as category scoring reads it: `get` by stat key, `scaled` and `+`.
Line = Union[StatLine, Counts]


def sum_lines(lines: Iterable[Line]) -> Line:
    """The lines of one sport as one; empty where there are none."""
    found = list(lines)
    return reduce(add, found) if found else Counts()


@dataclass
class LeagueSettings:
    """Provider-agnostic league settings as parsed from ESPN / Yahoo."""

    provider: str                           # espn | yahoo
    provider_league_id: str
    season: int
    name: str | None
    scoring_type: str                       # points | categories | roto
    category_win_mode: str | None           # each_category | most_categories
    categories: list[CategoryDef] = field(default_factory=list)
    sport: str = "nba"                      # cv_core.sports
    point_weights: dict[str, float] = field(default_factory=dict)
    position_weights: dict[str, dict[str, float]] = field(default_factory=dict)     # position -> stat -> points
    matchup_periods: dict = field(default_factory=dict)
    roster_slots: dict[str, int] = field(default_factory=dict)
    position_limits: dict[str, int] = field(default_factory=dict)   # hard caps, e.g. {"C": 4}; 0 = none allowed
    draft_settings: dict = field(default_factory=dict)
    raw_settings: dict = field(default_factory=dict)
    unsupported: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class CategoryTeamScoreData:
    totals: dict[str, float]                # category key -> value (rates as 0-1 fractions)
    raw: dict[str, float] | None = None     # the makes and attempts behind the rates, when known
    wins: int = 0
    losses: int = 0
    ties: int = 0
    live_adjusted: bool = False


@dataclass
class CategoryItemResult:
    key: str
    label: str
    you: float
    opp: float
    winner: str                             # you | opp | tie
    higher_is_better: bool
    is_rate: bool


@dataclass
class CategoryComparisonData:
    items: list[CategoryItemResult]
    wins: int
    losses: int
    ties: int
