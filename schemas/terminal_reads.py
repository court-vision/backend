"""What the terminal reads to manage a team day to day (services/desks/terminal_reads.py).

The answers over a team's week are the features service's (`typestry.features.TerminalRead`), handed on
as they come but for how long they took. The news and today's moves are read here.
"""
from __future__ import annotations

from typing import Annotated, Literal, Optional, Union

from pydantic import Field
from typestry import features

from schemas.common import ApiModel, BaseResponse
from schemas.daily_actions import DailyActionKind
from schemas.handed_on import HandedOn, beside
from schemas.sample_week import SampleBase
from schemas.team_activity import ActivityMoveAction
from schemas.team_week import MAX_DAYS

# The most free agents `fa` lists, and items `news` does.
MAX_FREE_AGENTS = 50
MAX_NEWS = 30
# The most moves `git log` lists.
MAX_LOG = 100

FaStatus = Literal["waivers", "free"]
# The terminal's command that makes one of today's moves.
MoveCommand = Literal["start", "bench", "swap", "add", "ir", "auto"]
# What the sample team can be asked (`POST /week/sample/terminal/{what}`): all but the news, the
# moves made and who has a player, which it has none of.
SampleRead = Literal["today", "matchup", "fa", "roster", "games", "pickups"]


FreeAgentsRead = Annotated[features.TerminalReadFreeAgents, HandedOn("ms")]
RosterRead = Annotated[features.TerminalReadRoster, HandedOn("ms")]
GamesRead = Annotated[features.TerminalReadGames, HandedOn("ms")]
PickupsRead = Annotated[features.TerminalReadPickups, HandedOn("ms")]


class TerminalMatchup(ApiModel):
    """The matchup, and what the service isn't told of it."""
    model_config = beside(features.TerminalReadMatchup, "ms")
    chance: Optional[float] = Field(description="The chance you win the week, 0 to 1; none when it can't be told")
    age: int = Field(description="How many seconds ago its scores were read")


class TerminalMatchupResp(BaseResponse):
    data: Optional[TerminalMatchup] = None


class TerminalFreeAgentsResp(BaseResponse):
    data: Optional[FreeAgentsRead] = None


class TerminalRosterResp(BaseResponse):
    data: Optional[RosterRead] = None


class TerminalGamesResp(BaseResponse):
    data: Optional[GamesRead] = None


class TerminalPickupsResp(BaseResponse):
    data: Optional[PickupsRead] = None


class TerminalVerdict(ApiModel):
    """Whether a player plays his next game."""
    word: str = Field(description="out, doubtful, questionable, day to day, probable or available")
    day: Optional[str] = Field(default=None, description="The game it is about: Wed 12/23")
    why: Optional[str] = None
    source: Optional[str] = Field(default=None, description="Who decided it: the NBA injury report")
    back: Optional[str] = Field(default=None, description="When he is expected back: 12/28")
    since: Optional[str] = Field(default=None, description="When it last changed, on the reader's clock")


class TerminalNewsPlayer(ApiModel):
    name: str
    nba_id: Optional[int] = None


class TerminalNewsItem(ApiModel):
    at: Optional[str] = Field(default=None, description="When it was published, on the reader's clock")
    source: str
    kind: str
    headline: str
    body: Optional[str] = Field(default=None, description="One player's news only")
    url: Optional[str] = None
    players: list[TerminalNewsPlayer] = []


class TerminalNews(ApiModel):
    player: Optional[TerminalNewsPlayer] = Field(default=None, description="Whose news; none for a roster's or the league's")
    verdict: Optional[TerminalVerdict] = None
    items: list[TerminalNewsItem] = []


class TerminalNewsResp(BaseResponse):
    data: Optional[TerminalNews] = None


class TerminalMovePlayer(ApiModel):
    name: str
    nba_id: Optional[int] = None
    espn_id: int


class TerminalMove(ApiModel):
    """One of today's moves, as the app words it, and the write that makes it."""
    kind: DailyActionKind
    title: str = Field(description="Start Victor Wembanyama")
    detail: Optional[str] = Field(default=None, description="Why, its times on the reader's clock")
    write: Optional[MoveCommand] = Field(
        default=None, description="The terminal's command for it (`auto`: with today's other lineup moves); none when "
                                  "nothing can make it yet")
    player: TerminalMovePlayer
    other: Optional[TerminalMovePlayer] = Field(
        default=None, description="Who he trades spots with (`swap`), or who is dropped for him (`add`)")


class TerminalToday(ApiModel):
    day: Optional[str] = Field(default=None, description="Wed 12/23")
    moves: list[TerminalMove] = []
    idle: list[str] = Field(default=[], description="Bench players with a game today and no spot to play it in")
    adds_blocked: Optional[str] = Field(default=None, description="Why no pickup is offered, when it is the league's adds")
    no_pool: bool = Field(default=False, description="The free agents couldn't be read, so no pickup was looked for")


class TerminalTodayResp(BaseResponse):
    data: Optional[TerminalToday] = None


class TerminalLogMove(ApiModel):
    """One player of a change: who starts or sits, or who came and went."""
    name: str
    nba_id: Optional[int] = None
    action: ActivityMoveAction
    from_slot: Optional[str] = Field(default=None, description="A lineup move's: BE, UT, IR")
    to_slot: Optional[str] = None
    why: Optional[str] = Field(default=None, description="The planner's reason: no game today")


class TerminalLogEntry(ApiModel):
    """One change made to the roster or a lineup, or tried."""
    id: str = Field(description="The same on every read: w812, p44, or ESPN's own for a move made there")
    at: Optional[str] = Field(default=None, description="When, on the reader's clock: Tue 5:12P")
    by: str = Field(description="you, auto-lineup, late scratch, daily actions, scheduled pickup, stream lane, "
                                "Dime or ESPN (its own app)")
    day: Optional[str] = Field(default=None, description="The day it is for, when it wasn't made that day: Thu 12/24")
    moves: list[TerminalLogMove] = []
    ok: bool = Field(description="It was made: ESPN took it; false: it was refused, failed or never ran")
    why: Optional[str] = Field(default=None, description="Why it wasn't made, or what fell short: ESPN hadn't shown it "
                                                         "yet, nobody was dropped, he was left on the bench")


class TerminalLog(ApiModel):
    since: str = Field(description="How far back it goes: 12/9")
    entries: list[TerminalLogEntry] = Field(default=[], description="Newest first")
    more: bool = Field(default=False, description="There are older ones since then")
    espn_read: bool = Field(default=True, description="false: ESPN's own list couldn't be read, so a move made in its "
                                                      "app may be missing")


class TerminalLogResp(BaseResponse):
    data: Optional[TerminalLog] = None


class TerminalWhere(ApiModel):
    """Who in the league has a player."""
    player: TerminalMovePlayer
    nba_team: Optional[str] = None
    place: Literal["yours", "taken", "waivers", "free"]
    holder: Optional[str] = Field(default=None, description="The fantasy team that has him")
    until: Optional[str] = Field(default=None, description="On waivers: the day the claims are settled, Thu 12/24")


class TerminalWhereResp(BaseResponse):
    data: Optional[TerminalWhere] = None


class SampleReadReq(SampleBase):
    """One read of the sample team, with what each command takes."""
    day: Optional[int] = Field(default=None, ge=0, lt=MAX_DAYS)
    pos: Optional[str] = Field(default=None, max_length=20)
    n: Optional[int] = Field(default=None, ge=1, le=MAX_FREE_AGENTS)
    status: Optional[FaStatus] = None
    them: bool = False
    when: Optional[str] = Field(default=None, max_length=20)
    tz: Optional[str] = Field(default=None, max_length=64)


class SampleReadResp(BaseResponse):
    """`data`: what the command's own route answers."""
    # In this order: a model would take any dict for its own.
    data: Union[FreeAgentsRead, RosterRead, GamesRead, PickupsRead, TerminalMatchup, TerminalToday] = Field(
        union_mode="left_to_right")
