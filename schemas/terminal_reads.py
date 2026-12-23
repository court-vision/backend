"""What the terminal reads to manage a team day to day (services/terminal_reads.py).

The answers over a team's week are the features service's own shapes (`typestry.features.TerminalRead`),
passed on as they come: the Rust crate (`fantasy::terminal::read`) is where they are defined and tested,
and the shell reads them with the same crate's words. The news and today's moves are read here.
"""
from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import Field

from schemas.common import ApiModel, BaseResponse
from schemas.daily_actions import DailyActionKind
from schemas.sample_week import SampleBase
from schemas.team_week import MAX_DAYS

# The most free agents `fa` lists, and items `news` does.
MAX_FREE_AGENTS = 50
MAX_NEWS = 30

FaStatus = Literal["waivers", "free"]
# The terminal's command that makes one of today's moves.
MoveCommand = Literal["start", "bench", "swap", "add", "ir", "auto"]
# What the sample team can be asked (`POST /week/sample/terminal/{what}`): all but the news, which it
# has none of.
SampleRead = Literal["today", "matchup", "fa", "roster", "games", "pickups"]


class TerminalReadResp(BaseResponse):
    """`data`: what the command prints, as `typestry.features.TerminalRead` has it."""
    data: Optional[dict[str, Any]] = None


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


class SampleReadReq(SampleBase):
    """One read of the sample team, with what each command takes."""
    day: Optional[int] = Field(default=None, ge=0, lt=MAX_DAYS)
    pos: Optional[str] = Field(default=None, max_length=20)
    n: Optional[int] = Field(default=None, ge=1, le=MAX_FREE_AGENTS)
    status: Optional[FaStatus] = None
    them: bool = False
    when: Optional[str] = Field(default=None, max_length=20)
    tz: Optional[str] = Field(default=None, max_length=64)
