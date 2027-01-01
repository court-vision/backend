"""Moves tested against one owned team's league (services/numbers/league_moves.py): a trade, an
add or a drop re-projected for both teams it touches, and the trades both teams gain from.
Nothing here sends a move."""

from typing import Optional

from pydantic import Field

from .common import ApiModel, BaseResponse
from .league_values import ValueWindowKey


class LeagueMoveReq(ApiModel):
    """A move by ESPN ids: yours out (`give` in a trade, `drop` to waivers), others in (`get`
    from the trade partner, `add` from the free agents)."""
    give: list[int] = Field(default_factory=list, max_length=4)
    get: list[int] = Field(default_factory=list, max_length=4)
    add: list[int] = Field(default_factory=list, max_length=4)
    drop: list[int] = Field(default_factory=list, max_length=4)
    partner_league_team_id: Optional[int] = None    # the other side of a trade


class MovePlayer(ApiModel):
    name: str
    espn_id: Optional[int] = None
    player_id: Optional[int] = None             # NBA id
    nba_team: Optional[str] = None
    positions: list[str] = []
    slot: Optional[str] = None                  # his ESPN lineup slot now, when rostered
    per_game: Optional[float] = None            # points per game he plays, under the league's scoring
    season_value: Optional[float] = None        # per_game x expected games, rest of the season from the move
    window_value: Optional[float] = None        # the same over the window, in a found trade
    projected: bool = True                      # False: valued off stored stats, no live projection


class MoveSummary(ApiModel):
    partner_league_team_id: Optional[int] = None
    partner_name: Optional[str] = None
    give: list[MovePlayer] = []
    get: list[MovePlayer] = []
    add: list[MovePlayer] = []
    drop: list[MovePlayer] = []
    partner_drops: list[MovePlayer] = []        # the partner, a player over, drops his least worth
    partner_adds: list[MovePlayer] = []         # the partner, a spot open, picks up the best free agent left
    open_spots: int = 0                         # your roster spots the move leaves open


class SideNumbers(ApiModel):
    """One team's projection: points a week (regular season, playoffs) and rank among the
    league's rosters (1 = most), projected wins, playoff and title odds."""
    regular_season_week: Optional[float] = None
    regular_season_rank: Optional[int] = None
    playoff_week: Optional[float] = None
    playoff_rank: Optional[int] = None
    projected_wins: Optional[float] = None
    playoff_odds: Optional[float] = None
    title_odds: Optional[float] = None


class SideChange(ApiModel):
    league_team_id: int
    team_name: str
    before: SideNumbers
    after: SideNumbers
    change: SideNumbers                         # after minus before (a rank down is better)


class MatchupView(ApiModel):
    you: Optional[float] = None                 # your score so far plus projected
    rank: Optional[int] = None                  # among the league's that matchup
    opponent_score: Optional[float] = None
    win_chance: Optional[float] = None
    partner: Optional[float] = None             # the team you trade with, whoever it plays; None: not a trade


class MoveMatchup(ApiModel):
    matchup: int
    status: str                                 # current | upcoming
    playoffs: bool = False
    weeks: list[int] = []
    start: Optional[str] = None
    end: Optional[str] = None
    schedule_incomplete: bool = False
    opponent: Optional[str] = None
    opponent_league_team_id: Optional[int] = None
    before: MatchupView
    after: MatchupView


class LeagueMoveTestData(ApiModel):
    league_name: Optional[str] = None
    format: str
    today: str
    projection_as_of: Optional[str] = None
    from_day: str                               # the first day the move counts
    move: MoveSummary
    you: SideChange
    partner: Optional[SideChange] = None        # None: not a trade
    matchups: list[MoveMatchup]                 # yours still to play
    simulations: int
    in_playoffs: bool = False
    incomplete_weeks: list[int] = []
    notes: list[str] = []


class LeagueMoveTestResp(BaseResponse):
    data: Optional[LeagueMoveTestData] = None


class FoundTrade(ApiModel):
    kind: str                                   # 1-for-1 | 2-for-1 (you give two) | 1-for-2
    partner_league_team_id: int
    partner_name: str
    give: list[MovePlayer]
    get: list[MovePlayer]
    add: list[MovePlayer] = []                  # the free agent filling the spot you open
    drop: list[MovePlayer] = []                 # your drop when you get two
    partner_adds: list[MovePlayer] = []
    partner_drops: list[MovePlayer] = []
    you_gain: Optional[float] = None            # what your lineups gain over the window
    them_gain: Optional[float] = None
    you_gain_week: Optional[float] = None
    them_gain_week: Optional[float] = None


class FreeAgentMove(ApiModel):
    """A free-agent move a side gains from without any trade: the trades count from after it."""
    add: MovePlayer
    drop: Optional[MovePlayer] = None           # None: into an open spot
    gain: Optional[float] = None                # what its lineups gain over the window
    gain_week: Optional[float] = None


class PartnerFreeAgentMove(FreeAgentMove):
    partner_league_team_id: int
    partner_name: str


class TradeWindow(ApiModel):
    key: Optional[ValueWindowKey] = None        # None: a first and last matchup were asked for
    first_matchup: int
    last_matchup: int
    start: Optional[str] = None                 # the first day counted: the day the move counts
    end: Optional[str] = None
    days: int = 0
    playoffs: bool = False


class LeagueTradesData(ApiModel):
    league_name: Optional[str] = None
    format: str
    today: str
    projection_as_of: Optional[str] = None
    from_day: str
    window: TradeWindow
    trades: list[FoundTrade]                    # best for you first
    free_agent_moves: list[FreeAgentMove] = []  # yours, before any trade: the trades count from after them
    partner_free_agent_moves: list[PartnerFreeAgentMove] = []   # each partner's, how its side is counted
    tried: int                                  # trades looked at
    valued: int                                 # trades valued in full
    both_gain: int                              # of those, the ones both teams gain from
    complete: bool                              # False: some were only estimated
    min_gain_week: float
    protected: list[str] = []                   # your players never offered
    protections_read: bool = True               # False: they couldn't be read, so none were left out
    notes: list[str] = []


class LeagueTradesResp(BaseResponse):
    data: Optional[LeagueTradesData] = None
