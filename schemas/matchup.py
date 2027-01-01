from datetime import date as date_type

from pydantic import PrivateAttr
from typing import Any, Literal, Optional

from cv_core.sports import SportKey
from .common import ApiModel, BaseResponse


# ------------------------------- Category Scoring Models ------------------------------- #

ScoringFormat = Literal["points", "categories"]


class CategoryScoreItem(ApiModel):
    """One category in a head-to-head comparison."""
    key: str
    label: str
    you: float
    opp: float
    winner: Literal["you", "opp", "tie"]
    higher_is_better: bool
    is_rate: bool


class CategoryComparison(ApiModel):
    items: list[CategoryScoreItem]
    wins: int
    losses: int
    ties: int


class CategoryTeamScore(ApiModel):
    """A team's per-category totals (rates as 0-1 fractions) and record."""
    totals: dict[str, float]
    raw: Optional[dict[str, float]] = None    # the makes and attempts behind the rates, when known
    wins: int = 0
    losses: int = 0
    ties: int = 0
    live_adjusted: bool = False


class StatUse(ApiModel):
    """What a side has used of a stat its league limits."""
    before: float                          # on the matchup's days before today
    today: float = 0.0                     # so far: a start does once the game has begun


class MatchupLimit(ApiModel):
    """The most of a stat a side may use in the matchup: a baseball league's starts. A day that begins with
    all of it used counts no more of it."""
    stat: str                              # by his sport's key: "gs"
    label: str
    most: float
    you: StatUse
    opponent: StatUse


class MatchupMinimum(ApiModel):
    """The least of a stat a side needs in the matchup: a baseball league's innings, in outs."""
    stat: str
    label: str
    least: float
    you: float                             # so far, today's included
    opponent: float
    loses: list[str]                       # the categories a side that ends short of it loses


# ------------------------------- Matchup Data Models ------------------------------- #

class MatchupPlayerResp(ApiModel):
    """Player data within a matchup context"""
    player_id: int                         # Provider ID (ESPN or Yahoo), not an NBA ID
    # Our own id for him, the key of his sport's tables: nba_api's in basketball, ESPN's in football
    nba_player_id: Optional[int] = None
    name: str
    team: str                              # his team's code
    position: str                          # Primary position (PG, SG, etc.)
    lineup_slot: str                       # Current lineup slot (PG, SG, BE, IR, etc.)
    avg_points: float                      # Average points based on selected window
    projected_points: float                # What he is expected to score in the games he has left in it
    games_remaining: int                   # Games left in matchup period
    injured: bool
    injury_status: Optional[str] = None
    # Where avg_points came from ("engine", or None when it doesn't price him), kept off the wire. Set by the
    # provider builds.
    _value_source: Optional[str] = PrivateAttr(default=None)
    # What he did, by lineup day, where the provider's read of the league says it (ESPN's football
    # leagues, services/sports/football.py); kept off the wire, for the days built from this read.
    _sent: dict[date_type, Any] = PrivateAttr(default_factory=dict)


class MatchupTeamResp(ApiModel):
    """Team data within a matchup"""
    team_name: str
    team_id: int                           # ESPN fantasy team ID
    current_score: float                   # Points so far (category leagues: categories won)
    projected_score: float                 # Projected final score (category leagues: projected categories won)
    roster: list[MatchupPlayerResp]
    categories: Optional[CategoryTeamScore] = None   # category leagues only
    # Its points in the matchup's lineup days before today's, where the provider says them by day
    _settled: Optional[float] = PrivateAttr(default=None)


class MatchupData(ApiModel):
    """Complete matchup data structure"""
    sport: SportKey = "nba"
    matchup_period: int                    # Week/matchup period number
    matchup_period_start: str              # ISO date string
    matchup_period_end: str                # ISO date string
    your_team: MatchupTeamResp
    opponent_team: MatchupTeamResp
    projected_winner: str                  # Team name of projected winner
    projected_margin: float                # Projected point differential (category leagues: won - lost)
    # Day watermark (1 = opening night): the first season day NOT yet included
    # in the team scores above. ESPN reports it as status.latestScoringPeriod;
    # Yahoo has none, so it is derived from our calendar -- hence the source.
    scoring_period_id: int | None = None
    scoring_period_source: Literal["provider", "calendar", "unknown"] = "unknown"
    schedule_week: int | None = None       # Our calendar week containing matchup_period_start (optimizer input)
    scoring_format: ScoringFormat = "points"
    settings_synced: bool = False
    category_comparison: Optional[CategoryComparison] = None
    projected_category_comparison: Optional[CategoryComparison] = None
    # False when the pricing engine couldn't price a points league's rosters (Rust plan step 7e):
    # the projected scores are then only the scores so far, and the winner and margin follow them
    projection_available: bool = True
    limit: Optional[MatchupLimit] = None       # None where the league has none
    minimum: Optional[MatchupMinimum] = None


# ------------------------------- Request/Response Models ------------------------------- #


class MatchupResp(BaseResponse):
    """Response containing matchup data"""
    data: Optional[MatchupData] = None


# ------------------------------- Daily Score History Models ------------------------------- #

class DailyScorePoint(ApiModel):
    """Single day's score snapshot for chart visualization"""
    date: str                              # ISO date string
    day_of_matchup: int                    # 0-indexed day within matchup
    your_score: float
    opponent_score: float
    your_categories: Optional[dict[str, float]] = None
    opponent_categories: Optional[dict[str, float]] = None


class MatchupScoreHistory(ApiModel):
    """Historical score data for a matchup period"""
    team_id: int
    team_name: str
    opponent_team_name: str
    matchup_period: int
    history: list[DailyScorePoint]
    scoring_format: ScoringFormat = "points"


class MatchupScoreHistoryResp(BaseResponse):
    """Response containing matchup score history"""
    data: Optional[MatchupScoreHistory] = None


# ------------------------------- Live Matchup Models ------------------------------- #

class PlayerLiveStats(ApiModel):
    """Live in-game stat overlay for a player (from live_player_stats table)."""
    nba_player_id: int                # our own id for him, as MatchupPlayerResp's
    live_fpts: float                  # scored with the league's point weights
    live_pts: int = 0
    live_reb: int = 0
    live_ast: int = 0
    live_stl: int = 0
    live_blk: int = 0
    live_tov: int = 0
    live_min: int = 0
    live_fgm: int = 0
    live_fga: int = 0
    live_fg3m: int = 0
    live_fg3a: int = 0
    live_ftm: int = 0
    live_fta: int = 0
    # His line by the stat keys of his sport, for every sport but basketball, whose stats are the fields above
    stats: Optional[dict[str, float]] = None
    game_status: int               # 1=scheduled, 2=in_progress, 3=final
    period: Optional[int] = None
    game_clock: Optional[str] = None
    # On the court when his game was last read. Only basketball's line says it.
    on_court: bool = False
    last_updated: Optional[str] = None


class LiveMatchupPlayer(MatchupPlayerResp):
    """MatchupPlayerResp extended with live game stats (None if no game today)."""
    live: Optional[PlayerLiveStats] = None
    # His game of this lineup day, as DailyMatchupPlayerStats has it, in every sport but basketball: a
    # basketball player's is on the night's slate (GET /v1/games/{date}), so it isn't read again here.
    opponent: Optional[str] = None
    game_time_et: Optional[str] = None
    game_date: Optional[str] = None
    starts: bool = False                   # he is named to start it, or did: baseball's pitchers
    # The share of today he has still to play once his team has started, where his live line doesn't say it
    _left: Optional[float] = PrivateAttr(default=None)


class LiveMatchupTeam(ApiModel):
    team_name: str
    team_id: int
    current_score: float           # From ESPN/Yahoo (live, correct custom scoring)
    projected_score: float
    roster: list[LiveMatchupPlayer]
    categories: Optional[CategoryTeamScore] = None


class LiveMatchupData(ApiModel):
    sport: SportKey = "nba"
    matchup_period: int
    matchup_period_start: str
    matchup_period_end: str
    your_team: LiveMatchupTeam
    opponent_team: LiveMatchupTeam
    projected_winner: str
    projected_margin: float
    game_date: str                 # the single day of live stats overlaid on the baseline
    # Days the stored baseline is missing (the live rows for them have already
    # been deleted, so the score is knowably short). 0 when fresh.
    baseline_stale_days: int = 0
    scoring_format: ScoringFormat = "points"
    settings_synced: bool = False
    category_comparison: Optional[CategoryComparison] = None
    # How old the newest box score line on these rosters was when this was
    # answered (core/live_age.py); None when no rostered player has a line.
    live_age_ms: Optional[int] = None
    # When the provider read under this answer was made (epoch ms). A caller
    # hands it back as `reuse_from` to let its next answer stand on a read no
    # older than this one (services/leagues/matchup_hold.py).
    provider_read_ms: Optional[int] = None
    projection_available: bool = True   # as MatchupData's: False when the engine couldn't price it
    limit: Optional[MatchupLimit] = None
    minimum: Optional[MatchupMinimum] = None


class LiveMatchupResp(BaseResponse):
    data: Optional[LiveMatchupData] = None


# ------------------------------- Daily Matchup Models ------------------------------- #

RosterSource = Literal["snapshot", "provider_history", "current"]


class DailyMatchupPlayerStats(ApiModel):
    """Player stats for a single past day.

    The lineup fields are set when the day's roster came from a lineup snapshot
    (or ESPN's per-day history) and left None when the team's current roster
    stood in for it — today's slots are never presented as that day's.
    """
    player_id: int                             # ESPN player ID (from roster)
    name: str
    team: str                                  # his team's code
    position: str
    nba_player_id: Optional[int] = None        # our own id for him, as MatchupPlayerResp's
    had_game: bool                             # Whether their team had a game that day
    opponent: Optional[str] = None             # "vs LAL" or "@ BOS": today's entries are read before the tip too
    game_time_et: Optional[str] = None         # "19:30"
    # The game's own date, where a lineup day holds several (a football week); None: the day itself
    game_date: Optional[str] = None
    lineup_slot: Optional[str] = None          # e.g. "PG", "UT", "BE", "IR" — that day's slot
    lineup_slot_id: Optional[int] = None
    injury_status: Optional[str] = None        # as the provider reported it that day
    fpts: Optional[float] = None               # scored with the league's point weights
    pts: Optional[int] = None
    reb: Optional[int] = None
    ast: Optional[int] = None
    stl: Optional[int] = None
    blk: Optional[int] = None
    tov: Optional[int] = None
    min: Optional[int] = None
    fgm: Optional[int] = None
    fga: Optional[int] = None
    fg3m: Optional[int] = None
    fg3a: Optional[int] = None
    ftm: Optional[int] = None
    fta: Optional[int] = None
    # As PlayerLiveStats': his line in every sport but basketball
    stats: Optional[dict[str, float]] = None
    starts: bool = False                       # as LiveMatchupPlayer's
    over_limit: bool = False                   # his start came with the league's limit used up: it counts nothing


class DailyMatchupFuturePlayer(ApiModel):
    """Player info for a future day. Shows whether they have a game."""
    player_id: int
    nba_player_id: Optional[int] = None        # our own id for him, as MatchupPlayerResp's
    name: str
    team: str
    position: str
    has_game: bool
    opponent: Optional[str] = None             # e.g., "vs LAL" or "@ BOS"
    game_time_et: Optional[str] = None         # e.g., "19:30"
    game_date: Optional[str] = None            # as DailyMatchupPlayerStats'
    starts: bool = False
    injured: bool
    injury_status: Optional[str] = None


class DailyMatchupTeam(ApiModel):
    """Team data for a daily matchup view."""
    team_name: str
    team_id: int
    total_fpts: Optional[float] = None         # Past days: the day's fpts — starters only when the roster is a snapshot
    roster: list[DailyMatchupPlayerStats] | list[DailyMatchupFuturePlayer]
    categories: Optional[dict[str, float]] = None   # category leagues: day totals per category
    # Where a past day's roster came from: the nightly lineup snapshot, ESPN's
    # per-day history read live, or (the old behaviour) today's roster.
    roster_source: RosterSource = "current"
    lineup_captured_at: Optional[str] = None   # snapshot rows only


class DailyMatchupData(ApiModel):
    """Response data for daily matchup drill-down."""
    date: str                                  # ISO date string (YYYY-MM-DD)
    day_type: Literal["past", "today", "future"]
    day_of_week: str                           # "Mon", "Tue"; "Wk 17" where a lineup covers a week
    day_index: int                             # which lineup day of the matchup, from 0
    matchup_period: int
    matchup_period_start: str
    matchup_period_end: str
    your_team: DailyMatchupTeam
    opponent_team: DailyMatchupTeam
    scoring_format: ScoringFormat = "points"
    category_comparison: Optional[CategoryComparison] = None


# ------------------------------- Weekly Matchup Models ------------------------------- #

WeekResultKind = Literal["win", "loss", "tie"]


class WeekFinal(ApiModel):
    """How a finished week ended (a past week read by number; never the current week).

    Points leagues: each side's points. Category leagues: categories won and
    lost (`your_score` / `opponent_score`), with the comparison behind them.
    `score_source` says whose numbers: "provider" is ESPN's own day totals
    summed (every day of both sides on record), "box_scores" our box scores
    scored with the league's settings.
    """
    your_team_name: str
    opponent_team_name: str
    your_score: float
    opponent_score: float
    result: WeekResultKind
    scoring_format: ScoringFormat = "points"
    category_comparison: Optional[CategoryComparison] = None
    score_source: Literal["provider", "box_scores"] = "box_scores"


class WeeklyMatchupData(ApiModel):
    """Every day of a matchup period: the current one (one provider read), or a
    finished one by number (stored lineups only, every day past, with `final`)."""
    sport: SportKey = "nba"
    matchup_period: int
    # The matchup's lineup days: a basketball week has seven, a football week one (two in a two-week round)
    days: list[DailyMatchupData]
    final: Optional[WeekFinal] = None


class WeeklyMatchupResp(BaseResponse):
    """Response containing all days for a matchup period."""
    data: Optional[WeeklyMatchupData] = None


class PastWeek(ApiModel):
    """One finished week of the team's season, for the Week desk's week picker."""
    matchup_period: int
    start_date: str                            # YYYY-MM-DD
    end_date: str
    opponent_team_name: Optional[str] = None
    days: int                                  # days in the week
    stored_days: int                           # of those, days with the team's lineup on record
    final: Optional[WeekFinal] = None          # None when no lineup of the week is on record


class PastWeeksData(ApiModel):
    team_id: int
    weeks: list[PastWeek]                      # oldest first; finished weeks only


class PastWeeksResp(BaseResponse):
    data: Optional[PastWeeksData] = None


class UpcomingWeek(ApiModel):
    """One later week of the team's season, for the Week desk's week picker."""
    matchup_period: int
    start_date: str                            # YYYY-MM-DD
    end_date: str
    opponent_team_name: Optional[str] = None   # None until the league has one: a playoff round not seeded yet
    playoffs: bool = False


class UpcomingWeeksData(ApiModel):
    team_id: int
    weeks: list[UpcomingWeek]                  # soonest first; weeks after the one under way


class UpcomingWeeksResp(BaseResponse):
    data: Optional[UpcomingWeeksData] = None


# ------------------------------- Season Summary Models ------------------------------- #

class WeekResult(ApiModel):
    matchup_period: int
    opponent_team_name: str
    points_for: float
    points_against: float
    won: bool
    categories_won: Optional[int] = None
    categories_lost: Optional[int] = None
    categories_tied: Optional[int] = None


class SeasonSummaryData(ApiModel):
    team_id: int
    team_name: str
    wins: int
    losses: int
    total_points_for: float
    total_points_against: float
    best_week: Optional[WeekResult] = None
    worst_week: Optional[WeekResult] = None
    weeks: list[WeekResult]
    scoring_format: ScoringFormat = "points"


class SeasonSummaryResp(BaseResponse):
    data: Optional[SeasonSummaryData] = None
