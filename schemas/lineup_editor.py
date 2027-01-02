"""
Today's lineup as ESPN sees it — slots, eligibility, per-game locks — and the
moves that change it.

Four consumers share these shapes: the `/teams/{id}/lineup` read behind the
manual editor, the manual `POST .../lineup/moves` write, the
pipeline-token `POST /jobs/lineup/evaluate` route the data-platform alerts
pipeline calls for every opted-in team, and `POST /events/late-scratch`, the
late-scratch swap after a verdict change. Slot ids are ESPN's
(`cv_core.sports`, by the league's sport): in basketball 0-11 are active, 12 is the bench, 13 IR.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any, Literal, Optional

from pydantic import Field, model_validator

from cv_core.flows import Words
from cv_core.sports import SportKey
from schemas.common import ApiModel, BaseResponse, FantasyProvider
from schemas.espn import ValueKind

ScoringPeriodSource = Literal["provider", "calendar", "none"]
WriteBlockedReason = Literal[
    "provider_not_supported",
    "provider_read_only",        # the connection's grant has no write (Yahoo fspt-r)
    "no_credentials",
    "writes_disabled",
    "no_scoring_period",
    "not_team_owner",
    "team_id_unresolved",
    "sport_not_supported",       # nothing is sent to a league of this sport yet
]
# A set of words with a name of its own (`type`) is a type of its own in the contract the data platform
# reads (api/contract.py), with what each word means beside it.
type MoveRole = Annotated[
    Literal["start", "bench", "shift"],
    Field(description="What a lineup move does"),
    Words({
        "start": "a bench player enters an active slot",
        "bench": "an active player leaves for the bench",
        "shift": "an active player moves between active slots to make a chain work",
    }),
]
type EvaluationOutcome = Annotated[
    Literal["planned", "applied", "noop", "rejected", "failed", "skipped"],
    Field(description="How a look at one team's lineup went"),
    Words({
        "planned": "there are moves, and none was made: that wasn't asked for, or writes are switched off",
        "applied": "the moves were made",
        "noop": "there is no move to make",
        "rejected": "ESPN refused the moves, or the user's sign-in to it",
        "failed": "ESPN or the writer couldn't be reached",
        "skipped": "the team can't be looked at, or its moves can't be made (why in `reason`)",
    }),
]


# ------------------------------- Read model ------------------------------- #


class LineupSlotDef(ApiModel):
    slot_id: int
    slot: str
    count: int


class LineupPlayer(ApiModel):
    player_id: int                               # ESPN player id
    nba_player_id: Optional[int] = None          # our own id for him: ESPN's in football
    name: str
    team: str                                    # his team's code
    lineup_slot_id: int
    lineup_slot: str
    eligible_slot_ids: list[int]                 # full ESPN list, incl. combo/UT/BE/IR
    eligible_slots: list[str]
    injured: bool = False
    injury_status: Optional[str] = None
    default_position_id: Optional[int] = None    # ESPN's defaultPositionId (1 PG … 5 C), what positionLimits count
    lineup_locked: bool = False                  # ESPN's flag on the roster entry
    has_game_today: bool = False                 # on the board's day (nba_date), which may be a later one
    opponent: Optional[str] = None               # "vs LAL" / "@ BOS"
    game_time_et: Optional[str] = None           # "19:30"
    # The game's own date, where the lineup covers several (a football week); None: the board's day
    game_date: Optional[str] = None
    starts: bool = False                         # he is named to start that game: baseball's pitchers
    game_started: bool = False                   # derived from nba.games + now (ET)
    locked: bool = False                         # lineup_locked or game_started
    playable: bool = False                       # has a game and is not OUT
    # His per-game figure: the pricing engine's rest-of-season price (`live_season`), 0 when it
    # doesn't price him (no stored average stands in since Rust plan step 7e)
    avg_points: float = 0.0
    value_kind: ValueKind = "fpts"
    value_source: Optional[str] = None           # "engine"; None = not priced
    # His rest-of-season price off the pricing engine (services/numbers/stream_rank.py): expected
    # points per game on his team's schedule, a game he is likely to miss counting for
    # less. What a drop is weighed at. None when he is not priced.
    live_season: Optional[float] = None
    # His expected points on the board's day (`nba_date`): the engine's line that night times the
    # chance he plays it. None when he has no game that day or is not priced.
    live_night: Optional[float] = None


class AcquisitionState(ApiModel):
    """ESPN's limits on adds and what this team has used: `settings.acquisitionSettings`
    (mSettings) and the team's `transactionCounter` (mTeam). Either kind of limit is a matchup
    total the team may use on any day: `per` says how ESPN sets it."""

    per: Literal["matchup", "game_day"]          # a number per matchup, or per day of it with games
    limit: Optional[int] = None                  # adds this matchup; None = no limit, or not known yet
    per_game_day: Optional[int] = None           # "game_day": adds for each of the matchup's days with games
    game_days: Optional[int] = None              # "game_day": the matchup's days with games, once known
    matchup_period_id: Optional[int] = None      # ESPN's current matchup
    matchup_start: Optional[date] = None         # its first and last days
    matchup_end: Optional[date] = None
    matchup_used: int = 0                        # adds counted this matchup
    season_limit: Optional[int] = None           # None = no season cap
    season_used: int = 0
    waiver_hours: Optional[int] = None           # how long a dropped player sits on waivers; None = not sent
    bids: bool = False                           # a claim on waivers names an amount of the league's budget


class LineupLimit(ApiModel):
    """The most of a stat the league counts for this team in the board's matchup, a baseball league's starts:
    a day that begins with all of it used counts no more of it."""
    stat: str                                    # by its sport's key: "gs"
    label: str
    most: float
    before: float                                # used on the matchup's days before the board's
    today: float = 0.0                           # used on the board's day so far
    # Who used it, on the board's day. For a plan's own count, and not sent
    today_by: dict[int, float] = Field(default_factory=dict, exclude=True)
    last_day: date                               # the matchup's


class LineupState(ApiModel):
    provider: FantasyProvider
    sport: SportKey = "nba"
    team_name: str
    espn_team_id: Optional[int] = None
    # The lineup day this board is for: ESPN's fantasy day, or the Tuesday a football week opens on
    nba_date: Optional[str] = None
    scoring_period_id: Optional[int] = None
    scoring_period_source: ScoringPeriodSource = "none"   # where today's period came from
    current_scoring_period_id: Optional[int] = None       # ESPN's today; != scoring_period_id on a future board
    final_scoring_period_id: Optional[int] = None         # the season's last ESPN day (status.finalScoringPeriod)
    first_game_time_et: Optional[str] = None
    first_game_date: Optional[str] = None        # its date, as LineupPlayer.game_date
    slot_counts: dict[str, int] = {}             # id-keyed ("11": 3); JSON keys are strings
    slots: list[LineupSlotDef] = []              # ordered rows for rendering
    # rosterSettings.positionLimits, only the capped ones: default-position id -> max players
    position_limits: dict[str, int] = {}
    lock_type: Optional[str] = None              # rosterSettings.lineupLocktimeType
    players: list[LineupPlayer] = []
    can_write: bool = False
    write_blocked_reason: Optional[WriteBlockedReason] = None
    roster_version: str                          # changes whenever any slot assignment changes
    fetched_at: str
    acquisitions: Optional[AcquisitionState] = None   # None when the league sends no acquisition settings
    limit: Optional[LineupLimit] = None          # None where the league has none

    @property
    def future(self) -> bool:
        """A later ESPN day than today; ESPN takes its edits as FUTURE_ROSTER."""
        return bool(self.scoring_period_id and self.current_scoring_period_id
                    and self.scoring_period_id > self.current_scoring_period_id)


class LineupStateResp(BaseResponse):
    data: Optional[LineupState] = None


# ------------------------------- Moves ------------------------------- #


class LineupMoveReq(ApiModel):
    player_id: int = Field(gt=0)
    from_slot_id: int = Field(ge=0, le=25)       # ESPN's highest, in football
    to_slot_id: int = Field(ge=0, le=25)


class ApplyLineupMovesReq(ApiModel):
    moves: list[LineupMoveReq] = Field(min_length=1, max_length=30)
    # Both must match the board the client is looking at; otherwise 409 ROSTER_STALE
    # hands back the fresh board instead of writing over a changed roster. A period
    # later than today edits that day (ESPN's FUTURE_ROSTER).
    expected_scoring_period_id: int = Field(gt=0)
    roster_version: str = Field(min_length=1, max_length=64)
    # The AI desk's lineup chip these moves send (usr.ai_proposals.id): checked before the write to
    # be every move the chip still needs on this board (each player to the slot it names, from
    # wherever the board has him) on the same day, marked sent after it. Omitted for the Week desk's own.
    proposal_id: Optional[int] = Field(default=None, gt=0)


class LineupMoveResult(ApiModel):
    player_id: int
    name: str
    from_slot_id: int
    from_slot: str
    to_slot_id: int
    to_slot: str
    role: MoveRole = "shift"
    note: Optional[str] = None                   # "no game today", "OUT", "vs LAL · 7:30 PM"


class LineupUnfilled(ApiModel):
    """A bench player with a game today the planner could not start."""
    player_id: int
    name: str
    slot: str
    reason: str                                  # no_eligible_slot | slot_holder_locked


class MoveErrorResp(ApiModel):
    player_id: Optional[int] = None
    code: str
    message: str


class LineupPlanData(ApiModel):
    moves: list[LineupMoveResult] = []
    unfilled: list[LineupUnfilled] = []
    summary: str
    scoring_period_id: Optional[int] = None
    nba_date: Optional[str] = None
    roster_version: str


class LineupPlanResp(BaseResponse):
    data: Optional[LineupPlanData] = None


class ApplyLineupMovesData(ApiModel):
    lineup: LineupState                          # the board re-read after the write
    applied_moves: list[LineupMoveResult]
    verified: bool                               # every move confirmed by the re-read
    # The day the moves to or from IR count from, when that is after the lineup's: sent once the day's games have started,
    # they are tomorrow's, and `lineup` doesn't have them
    ir_counts_from: Optional[str] = None
    audit_id: Optional[int] = None


class ApplyLineupMovesResp(BaseResponse):
    data: Optional[ApplyLineupMovesData] = None


# ------------------------------- Several days in one send ------------------------------- #


class LineupSlotReq(ApiModel):
    player_id: int = Field(gt=0)
    to_slot_id: int = Field(ge=0, le=25)         # ESPN's highest, in football


class LineupDayReq(ApiModel):
    """Who goes where on one ESPN day, from wherever ESPN has him by then. Who isn't named stays where he is."""
    scoring_period_id: int = Field(gt=0)
    slots: list[LineupSlotReq] = Field(max_length=60)
    # Of the board the page shows for the day. It is checked until something of this send is made, because ESPN carries a
    # day's lineup into the days after it. None: nobody looked at a board (the roster has just been changed, say).
    roster_version: Optional[str] = Field(default=None, min_length=1, max_length=64)
    # The AI desk's lineup chip the day sends, as `ApplyLineupMovesReq.proposal_id`
    proposal_id: Optional[int] = Field(default=None, gt=0)


class SendLineupsReq(ApiModel):
    days: list[LineupDayReq] = Field(min_length=1, max_length=21)       # soonest first; ESPN's longest matchup has three weeks
    # A drop these lineups count on wasn't made: a day that is only short of a place is left (`waits`), and the days
    # after it still go
    leave_full_days: bool = False

    @model_validator(mode="after")
    def _soonest_first(self) -> "SendLineupsReq":
        periods = [d.scoring_period_id for d in self.days]
        if any(b <= a for a, b in zip(periods, periods[1:])):
            raise ValueError("days go soonest first, each once")
        return self


# sent: made. had_it: ESPN had it so, and nothing was sent. waits: short of a place, and left (`leave_full_days`).
# refused: not made, or nobody can say (ROSTER_WRITE_UNKNOWN), with why; it ends the send.
# not_sent: a day after the one that ended it.
DayOutcome = Literal["sent", "had_it", "waits", "refused", "not_sent"]


class DayRefusal(ApiModel):
    """Why a day wasn't made: what the answer would be, were it the only day."""
    status_code: int
    code: str
    message: str
    data: Optional[dict[str, Any]] = None


class DaySent(ApiModel):
    scoring_period_id: int
    outcome: DayOutcome
    lineup: Optional[LineupState] = None         # a day that was sent: its board, read again after the write
    verified: bool = False                       # that board shows every move, or tomorrow's those of `ir_counts_from`
    ir_counts_from: Optional[str] = None         # as `ApplyLineupMovesData`'s
    refusal: Optional[DayRefusal] = None         # waits and refused


class SendLineupsData(ApiModel):
    days: list[DaySent]                       # one for each day asked for, in the same order


class SendLineupsResp(BaseResponse):
    data: Optional[SendLineupsData] = None


# ------------------------------- Pipeline route ------------------------------- #


class LineupEvaluateReq(ApiModel):
    team_id: int = Field(gt=0)
    user_id: int = Field(gt=0)
    nba_date: date
    apply: bool = False


class LineupEvaluationData(ApiModel):
    outcome: EvaluationOutcome
    reason: Optional[str] = None
    moves: list[LineupMoveResult] = []
    unfilled: list[LineupUnfilled] = []
    verified: Optional[bool] = None
    scoring_period_id: Optional[int] = None
    nba_date: Optional[str] = None
    first_game_time_et: Optional[str] = None
    first_game_date: Optional[str] = None        # its date, as LineupPlayer.game_date
    team_name: str = ""
    audit_id: Optional[int] = None


class LineupEvaluationResp(BaseResponse):
    data: Optional[LineupEvaluationData] = None


# ------------------------------- The late-scratch swap ------------------------------- #

ReactionVerdict = Literal["out", "doubtful", "available"]


class LineupReactReq(ApiModel):
    """One verdict change from data-platform's availability pipeline, for a game that
    has not tipped (the news plan's late-scratch pass). Posted once per change."""

    player_id: int = Field(gt=0)                 # NBA player id
    game_date: date
    verdict: ReactionVerdict
    previous_verdict: Optional[str] = Field(default=None, max_length=12)
    reason: Optional[str] = Field(default=None, max_length=100)    # "Left Ankle; Sprain"
    source: Optional[str] = Field(default=None, max_length=16)     # the source that decided it (decided_by)
    changed_at: Optional[datetime] = None


class LineupReactTeam(ApiModel):
    """What the change did to one team: the outcomes are evaluate's (`applied`,
    `planned` at notify or when writes are off, `noop` when no move answers it,
    `skipped` with why, `rejected` / `failed` when ESPN or the writer said no).
    `level` is the team's Late scratches level (notify or act)."""

    team_id: int
    user_id: int
    level: Literal["notify", "act"] = "act"
    outcome: EvaluationOutcome
    reason: Optional[str] = None
    player_name: Optional[str] = None
    moves: list[LineupMoveResult] = []
    verified: Optional[bool] = None
    nba_date: Optional[str] = None
    first_game_time_et: Optional[str] = None
    first_game_date: Optional[str] = None        # its date, as LineupPlayer.game_date
    team_name: str = ""
    audit_id: Optional[int] = None


class LineupReactData(ApiModel):
    player_id: int
    verdict: ReactionVerdict
    teams: list[LineupReactTeam] = []            # every team at notify or act, rostering him or not


class LineupReactResp(BaseResponse):
    data: Optional[LineupReactData] = None
