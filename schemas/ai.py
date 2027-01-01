"""
Schemas for the AI layer.

The answer is prose, but everything around it is structured on purpose: the
tool calls say which Court Vision lookups the answer rests on.
"""

from datetime import date as date_type, datetime
from typing import Annotated, Any, Literal, Optional, Union

from pydantic import Field, model_validator

from schemas.app_map import BUILD_PATTERN
from schemas.common import ApiModel, BaseResponse
from schemas.lineup_editor import MoveRole
from schemas.move_outcomes import MoveOutcome

# Postgres text and jsonb cannot hold a NUL, so a string carrying one could
# never be logged; it is refused before any quota or model call is spent on it
NO_NUL = r"^[^\x00]*$"
# The same, and not blank: at least one character that is neither space nor NUL
# (pydantic's regex engine has no lookahead).
NO_NUL_NOT_BLANK = r"^[^\x00]*[^\s\x00][^\x00]*$"

# Every ID the caller sends is an int4 in our tables. Unbounded, a JSON integer
# can run to thousands of digits, each of them copied into the prompt.
INT4_MAX = 2_147_483_647


class AiToolCall(ApiModel):
    """One Court Vision lookup the model made while answering."""

    name: str = Field(..., description="Tool name, e.g. get_player_stats")
    input: dict[str, Any] = Field(..., description="Arguments the model passed")
    is_error: bool = Field(..., description="True when the lookup failed or was refused")


class AiFeedbackReq(ApiModel):
    feedback: Optional[Literal["up", "down"]] = Field(..., description="null clears earlier feedback")


# ---- The agent: the AI desk's conversations (docs/AI_AGENT_PLAN.md) ----

AGENT_MESSAGE_MAX = 2000
# Where the user asked from, in the client's words: a line of the turn's header, not a message
AGENT_PLACE_MAX = 300


class AiConversationCreateReq(ApiModel):
    """Body for POST /v1/internal/ai/conversations."""

    team_id: Optional[int] = Field(None, gt=0, le=INT4_MAX,
                                   description="One of the caller's teams: what 'my team' means in this conversation")


class AiTurnReq(ApiModel):
    """Body for POST /v1/internal/ai/conversations/{conversation_id}/turns."""

    message: str = Field(..., min_length=1, max_length=AGENT_MESSAGE_MAX, pattern=NO_NUL)
    build: Optional[str] = Field(None, pattern=BUILD_PATTERN,
                                 description="The frontend build the user has open, its commit's full SHA: CV AI reads "
                                             "that build's app map, or the newest when it has none yet")
    place: Optional[str] = Field(None, max_length=AGENT_PLACE_MAX, pattern=NO_NUL,
                                 description="Where in the app the user asked from, in the client's words (the "
                                             "terminal pane says its desk, team, day and view): the turn's header "
                                             "carries it, so 'this page' and 'here' mean that place")


class AiTableColumn(ApiModel):
    key: str
    label: str


class AiTable(ApiModel):
    """A table the server built from the agent's tool results; the model never types its values."""

    type: Literal["table"] = "table"
    id: str = Field(..., description="Unique within its turn, e.g. 't1'")
    title: str
    result_ids: list[str] = Field(..., description="The tool results the rows were copied from")
    tools: list[str] = Field(..., description="The lookups behind those results")
    columns: list[AiTableColumn]
    rows: list[list[Any]] = Field(..., description="One list of cells per row, in column order")
    total_rows: int = Field(..., description="Rows before the table's limit")


class AiChartAxis(ApiModel):
    key: str
    label: str


class AiChartSeries(ApiModel):
    key: str
    label: str
    values: list[Optional[float]] = Field(..., description="One value per category, in order; null is a gap")


class AiChart(ApiModel):
    """A bar or line chart the server built from the agent's tool results; the model never types its values."""

    type: Literal["chart"] = "chart"
    id: str = Field(..., description="Unique within its turn, e.g. 'c1'")
    title: str
    kind: Literal["bar", "line"]
    result_ids: list[str] = Field(..., description="The tool results the values were copied from")
    tools: list[str] = Field(..., description="The lookups behind those results")
    x: AiChartAxis = Field(..., description="The column along the x axis")
    categories: list[str] = Field(..., description="The x values, in drawing order")
    series: list[AiChartSeries] = Field(..., min_length=1, max_length=4)
    total_rows: int = Field(..., description="X values before the chart's limit")


# shadow: made in one of Dime's check-ins (services/dime/checkins.py), checked but never sendable
AiProposalState = Literal["proposed", "sent", "dismissed", "expired", "shadow"]
# steer, lane, cancel_pickup: Dime's steering chips (services/dime/steering.py), applied through a
# Week desk route with `proposal_id`, never staged in the tray
AiProposalKind = Literal["transaction", "scheduled", "lineup", "steer", "lane", "cancel_pickup"]


class AiProposalPlayer(ApiModel):
    espn_id: int = Field(..., description="ESPN player id: what the roster transaction / scheduled pickup takes")
    nba_player_id: Optional[int] = Field(None, description="nba.players.id when known (Scout, headshot)")
    name: str
    team: Optional[str] = Field(None, description="NBA tricode")


class AiProposalMove(ApiModel):
    """One slot move of a lineup chip, as the lineup write takes it (`LineupMoveReq`: espn_id,
    from_slot_id, to_slot_id) and the tray shows it."""

    espn_id: int = Field(..., description="ESPN player id: `LineupMoveReq.player_id`")
    nba_player_id: Optional[int] = Field(None, description="nba.players.id when known (Scout, headshot)")
    name: str
    team: Optional[str] = Field(None, description="NBA tricode")
    from_slot_id: int = Field(..., description="The slot he is in on the chip's board")
    from_slot: str = Field(..., description="Its name (PG, UT, BE, IR, ...)")
    to_slot_id: int
    to_slot: str
    role: MoveRole = Field("shift", description="start (bench to active), bench (to the bench), shift (the rest)")
    note: Optional[str] = Field(None, description="The planner's note: his game, 'no game today', 'OUT'")


class AiHoldChange(ApiModel):
    """One hold a steer chip sets (usr.team_holds once applied)."""

    kind: Literal["keep", "block", "override", "pin"]
    player: AiProposalPlayer
    share: Optional[float] = Field(None, description="override only: the share of his usual value (0 = he misses)")
    starts_on: date_type
    ends_on: date_type
    effect: str = Field(..., description="What it does, in a line")


class AiHoldCleared(AiHoldChange):
    """A live hold a steer chip clears."""

    hold_id: int
    reason: str = Field(..., description="Why it was set")


class AiSteerAction(ApiModel):
    """A steer chip: applied with `POST /teams/{team_id}/holds` and its proposal_id."""

    holds: list[AiHoldChange] = []
    clear: list[AiHoldCleared] = []


class AiLaneDay(ApiModel):
    date: date_type
    value: float
    switch: bool = False
    player: AiProposalPlayer


class AiLaneAction(ApiModel):
    """A lane chip: `op` start (`POST /teams/{team_id}/stream-lanes` with `holder.espn_id` as player_id),
    pause or resume (`PATCH .../stream-lanes/{lane_id}`), stop (`DELETE .../stream-lanes/{lane_id}`),
    each with its proposal_id."""

    op: Literal["start", "pause", "resume", "stop"]
    lane_id: Optional[int] = Field(None, description="The lane; none for a start")
    holder: AiProposalPlayer = Field(..., description="Who holds the spot (a start: whose spot it streams)")
    status: Optional[str] = Field(None, description="pause, resume, stop: the lane's status when proposed")
    end_date: date_type
    gain: Optional[float] = Field(None, description="start: the projected gain over holding")
    adds: Optional[int] = None
    value: Optional[float] = None
    hold_value: Optional[float] = None
    adds_left: Optional[int] = None
    first_decision_at: Optional[datetime] = None
    days: list[AiLaneDay] = Field(default_factory=list, description="start: who would hold the spot each day")


class AiCancelPickupAction(ApiModel):
    """A cancel_pickup chip: applied with `DELETE /teams/{team_id}/pickups/{pickup_id}` and its proposal_id."""

    pickup_id: int
    date: date_type
    add: AiProposalPlayer
    drop: Optional[AiProposalPlayer] = None
    lane_id: Optional[int] = Field(None, description="The stream lane that scheduled it, if one did")


class AiPickupStart(ApiModel):
    """A pickup for a later day whose lineup is full, where he can start all the same: the tray's box. What
    it says is sent as `SchedulePickupReq.start_over_idle`."""

    over: Optional[AiProposalPlayer] = Field(None, description="The starter with no game who would sit; none: others "
                                                               "only shift to make room")
    bench: bool = Field(False, description="Dime proposed that he joins the bench instead")


class AiProposalChip(ApiModel):
    """A move the agent proposed and the server checked: the chip the AI desk shows. Staged, it goes
    into the Week desk's tray (rendered in the AI desk) and is sent by its slider through the Week
    desk's own write with `proposal_id` on the request, which marks it sent: the roster transaction
    (`kind` transaction: `add` / `drop`, today), the scheduled pickup (`kind` scheduled: `add` / `drop`,
    a later day) or the lineup write (`kind` lineup: `moves`, one day's board, today's or a later
    day's, written at once). Never executed from here.

    Dime's steering chips (`kind` steer, lane, cancel_pickup) change no ESPN roster, so they are
    never staged: the AI desk applies one with a button through the Week desk's own route for it
    (`steer`, `lane` or `pickup` says which, and what it does), with `proposal_id`."""

    proposal_id: int
    state: AiProposalState = Field(..., description="proposed (can be staged), sent, dismissed, expired, or shadow "
                                                    "(a check-in's: what Dime would have done, never staged or sent)")
    kind: AiProposalKind
    team_id: int
    day: int = Field(..., description="Matchup day index, 0 = the matchup's first day")
    date: date_type = Field(..., description="The NBA date the move is for")
    dow: str = Field(..., description="Mon, Tue, ...")
    scoring_period_id: int = Field(..., description="ESPN's day for the move (the scheduled pickup's day; "
                                                    "a lineup chip's board, `ApplyLineupMovesReq.expected_scoring_period_id`)")
    add: Optional[AiProposalPlayer] = None
    drop: Optional[AiProposalPlayer] = None
    moves: list[AiProposalMove] = Field(default_factory=list, description="A lineup chip's slot moves; empty otherwise")
    start: Optional[AiPickupStart] = Field(None, description="A scheduled pickup's, when his day's lineup is full and "
                                                             "he can start over a starter with no game; none: nothing "
                                                             "to choose, or it couldn't be worked out")
    summary: str = Field(..., description="One sentence: the move, its day, and what sending does")
    reason: str = Field(..., description="The agent's reason, as it wrote it")
    change: Optional[float] = Field(None, description="Projected change for the matchup (points, or category wins); "
                                                      "for a lineup chip the day's change in points, if a points league")
    scoring: Optional[str] = Field(None, description="The league's scoring format the change is in")
    expires_at: datetime = Field(..., description="When the chip stops being stageable (the day's first tip, or its rollover)")
    sent_at: Optional[datetime] = None
    # Dime's steering chips: what applying one does, under its kind (the rest above are empty)
    steer: Optional[AiSteerAction] = None
    lane: Optional[AiLaneAction] = None
    pickup: Optional[AiCancelPickupAction] = None


class AiProposal(AiProposalChip):
    """The chip as a block in a turn's parts."""

    type: Literal["proposal"] = "proposal"
    id: str = Field(..., description="Unique within its turn, e.g. 'p1'")


class AiPlace(ApiModel):
    """A place in the app, from the app map: the server builds its steps and link, the model never types them."""

    type: Literal["place"] = "place"
    id: str = Field(..., description="Unique within its turn, e.g. 'pl1' (a proposal's are p1, p2, ...)")
    screen_id: str = Field(..., description="The app map's id of the screen")
    desk: str = Field(..., description="The desk's name, e.g. 'Week'")
    steps: str = Field(..., description="The clicks from the desk's front, e.g. 'Week › Market P › ONE DAY'")
    href: str = Field(..., description="A path in the app: the screen's own link, or its desk's when it has none")
    direct: bool = Field(..., description="href opens the screen itself; otherwise the steps lead there from href")
    matches_build: bool = Field(..., description="The map is of the build the user has open")


AiDecisionArea = Literal["lineup", "streaming", "adds_drops", "other"]
AiDecisionAutomation = Literal["auto_lineup", "stream_lane", "scheduled_pickup", "none"]
AiDecisionCall = Literal["hold", "change"]
AiVerdict = Literal["agree", "disagree"]


AiActionOutcome = Literal["sent", "blocked", "refused", "failed"]


class AiDecisionAction(ApiModel):
    """What Dime did about a change on its own, on automations at AI (the Dime autopilot plan, step 5;
    usr.autopilot_actions). A blocked or refused move is left as a chip."""

    outcome: AiActionOutcome = Field(..., description="sent (it went out) · blocked (a rule of the policy stopped it "
                                                      "before anything was sent) · refused (the route or ESPN said "
                                                      "no) · failed (ESPN unreachable, credentials, an error)")
    rule: Optional[str] = Field(None, description="The rule that blocked it (cap_day, league_limit, user_protected "
                                                  "(the user protected him), paused, writes_off, ...; reserve, "
                                                  "protected and churn only on moves held back before they were "
                                                  "removed) or the error code")
    message: str = Field(..., description="What happened, in a sentence")
    at: Optional[datetime] = None


class AiDecisionBlock(ApiModel):
    """One call a check-in made (usr.ai_decisions), holds included: shown in its conversation for the user
    to agree or disagree with. A change to the lineup or the roster names the shadow proposal behind it,
    the chip shown just above it in the same turn."""

    type: Literal["decision"] = "decision"
    id: str = Field(..., description="Unique within its turn, e.g. 'd1'")
    decision_id: int
    area: AiDecisionArea
    automation: AiDecisionAutomation = Field(..., description="Whose plan it reviewed; none for a move no "
                                                              "automation makes")
    call: AiDecisionCall = Field(..., description="hold: keep the plan (or do nothing) · change: do something else")
    summary: str = Field(..., description="What Dime would do, one line")
    reason: str
    proposal_id: Optional[int] = Field(None, description="The shadow proposal behind a change")
    verdict: Optional[AiVerdict] = Field(None, description="The user's call on it; null until they make one")
    action: Optional[AiDecisionAction] = Field(None, description="What Dime did about it on its own, where its row "
                                                                 "is at AI; null where the change is a review")


# An ask's state as the desk shows it (services/dime/asks.py): the ask's own while it waits or if it never
# ran, its check-in's (running, done, failed) once it did
AiAskState = Literal["pending", "running", "done", "failed", "cancelled", "missed", "skipped"]


class AiAskMove(ApiModel):
    """The one move an ask comes down to, which the user may let Dime send itself when the ask runs."""

    summary: str = Field(..., description="The move in plain words, e.g. 'Add Kel'el Ware, drop Jalen Green, for Fri 1/1'")
    date: date_type = Field(..., description="The day it is for")
    approved: bool = Field(..., description="The user lets Dime send it; until then it waits for them as a chip, "
                                          "unless `automatic`")
    automatic: bool = Field(..., description="Dime may send it unapproved as well: the automation it counts under "
                                             "is at AI on the team")


class AiAskBlock(ApiModel):
    """Something the user asked Dime to do at a time, saved (or cancelled) in this chat: shown with its time,
    a Cancel while it waits, and its check-in's conversation once it ran. Shown as it stands now."""

    type: Literal["ask"] = "ask"
    id: str = Field(..., description="Unique within its turn, e.g. 'a1'")
    ask_id: int
    team_id: int
    what: str = Field(..., description="What to do, in the words Dime saved")
    due_at: datetime
    state: AiAskState
    reason: Optional[str] = Field(None, description="Why it closed without running: user (cancelled), late "
                                                    "(missed), budget, not_allowed or off (skipped; off: Dime was "
                                                    "switched off on the server at its time), start_failed")
    checkin_id: Optional[int] = Field(None, description="The check-in that ran it")
    conversation_id: Optional[int] = Field(None, description="That check-in's conversation, to open it")
    move: Optional[AiAskMove] = Field(None, description="The move it comes down to, when the user named one")


AiBlock = Annotated[Union[AiTable, AiChart, AiProposal, AiPlace, AiDecisionBlock, AiAskBlock],
                    Field(discriminator="type")]


class AiTextPart(ApiModel):
    kind: Literal["text"] = "text"
    text: str


class AiBlockPart(ApiModel):
    kind: Literal["block"] = "block"
    block: AiBlock


AiPart = Annotated[Union[AiTextPart, AiBlockPart], Field(discriminator="kind")]


# ---- a turn as it happens: the events of its stream (services/dime/agent.py) ----

class AiTurnStatus(ApiModel):
    """What the agent is doing."""

    text: str
    kind: Literal["tool", "note", "step"] = Field(..., description="tool (a lookup) · note (the agent's own progress "
                                                                   "note) · step (each step after the first starts, "
                                                                   "when whatever the last status said is done)")
    tool: Optional[str] = Field(default=None, description="Which lookup, for a tool")


class AiTurnText(ApiModel):
    """More of the answer's prose, as it is written."""

    delta: str


class AiTurnError(ApiModel):
    """The turn failed."""

    code: str = Field(..., description="AI_DECLINED, AI_TIMEOUT, AI_INCOMPLETE, AI_BUSY, ...")
    message: str


class AiTurnSpend(ApiModel):
    """The caller's month so far, this turn included."""

    month_usd: float
    cap_usd: float


class AiTurnDone(ApiModel):
    """The turn is over: always the last event."""

    turn_id: Optional[int] = Field(None, description="Its row; null when it couldn't be written")
    outcome: str = Field(..., description="ok, or the code of the error that ended it")
    cost_usd: float
    model_calls: int
    duration_ms: int
    spend: Optional[AiTurnSpend] = Field(None, description="Null when it couldn't be read")


# What each event is called, and what its data is. A block is one of the answer's, as its parts keep it
AI_TURN_EVENTS: dict[str, Any] = {"status": AiTurnStatus, "text": AiTurnText, "block": AiBlock, "error": AiTurnError,
                                  "done": AiTurnDone}


class AiTurnView(ApiModel):
    id: int
    created_at: datetime
    message: str
    parts: list[AiPart] = Field(..., description="The answer as the user saw it: text and blocks, in order")
    outcome: str = Field(..., description="'ok', or the error code the turn ended with")
    feedback: Optional[Literal["up", "down"]] = None
    comment: Optional[str] = Field(None, description="The user's own note on this answer")
    cost_usd: float


# ---- Dime's check-ins (services/dime/checkins.py; the Dime autopilot plan, step 3) ----

AiCheckinKind = Literal["morning", "weekly", "pre_lock", "night", "event", "ask"]
# What the user can run from the AI desk: an event check-in starts only for its events
AiCheckinRunKind = Literal["morning", "weekly", "pre_lock", "night"]
AiCheckinState = Literal["running", "done", "failed", "missed", "skipped"]


class AiCheckinEvent(ApiModel):
    """Something that came in about a rostered player that this check-in was told about (the Dime
    autopilot plan, step 6)."""

    source: Literal["availability", "news"]
    player_id: int = Field(..., description="NBA player id")
    summary: str = Field(..., description="The server's line about it, as the brief gave it")
    received_at: datetime
    verdict: Optional[str] = Field(None, description="availability: the new verdict (out, doubtful, available)")
    news_id: Optional[int] = Field(None, description="news: the item's id")


class AiCheckinSummary(ApiModel):
    """One check-in: a turn Dime started itself, about one fantasy day."""

    checkin_id: int
    team_id: int
    kind: AiCheckinKind = Field(..., description="morning, weekly (a matchup's first morning), pre_lock (before "
                                                 "the first tip), night (the next morning's follow-up), event "
                                                 "(news about a rostered player) or ask (the user's ask, run at "
                                                 "its time)")
    date: date_type = Field(..., description="The fantasy day it is about")
    manual: bool = Field(..., description="Run from the AI desk rather than on the schedule")
    state: AiCheckinState
    reason: Optional[str] = Field(None, description="Why it failed, was missed or skipped (e.g. window_closed, "
                                                    "budget, daily_cap, AI_TIMEOUT)")
    due_at: datetime
    started_at: datetime
    finished_at: Optional[datetime] = None
    conversation_id: Optional[int] = Field(None, description="Its conversation; null when it never ran")
    title: str
    cost_usd: float
    decisions: int = Field(..., description="Calls it logged, holds included")
    changes: int = Field(..., description="Of those, the ones that would change an automation's plan or the roster")
    agree: int
    disagree: int
    sent: int = Field(0, description="Moves it sent on its own (on automations at AI)")
    events: list[AiCheckinEvent] = Field(default_factory=list,
                                         description="What came in that it was told about: an event check-in's "
                                                     "reason, or what a scheduled one picked up")


class AiCheckinSlot(ApiModel):
    kind: AiCheckinKind
    date: date_type
    due_at: datetime


AiLevel = Literal["off", "notify", "act", "ai"]
AiAutomationName = Literal["lineup", "daily_actions", "lanes", "late_scratch", "checkins"]


class AiLevelOption(ApiModel):
    """One level of an automation: whether it can be picked, and why not."""

    level: AiLevel
    available: bool
    reason: Optional[str] = Field(None, description="Why it can't be picked (not built yet, Dime's own, ...)")


class AiAutomationRow(ApiModel):
    """One automation on the team: off, notify (an email), act (Court Vision does
    it, no AI) or ai (Dime does it)."""

    row: AiAutomationName
    label: str
    level: AiLevel = Field(..., description="Its level now (at AI while the autopilot switch is on)")
    options: list[AiLevelOption] = Field(..., description="Every level, in order off, notify, act, ai")
    note: Optional[str] = Field(None, description="When the row does less than its level says (paused, "
                                                  "acting off on the server)")


class AiAutopilotTeam(ApiModel):
    """A team Dime may run check-ins on: its check-ins, the autopilot switch and its automations table."""

    team_id: int
    on: bool = Field(..., description="Check-ins run on the schedule (the Check-ins row at AI)")
    active_since: Optional[datetime] = Field(None, description="When it was last switched on or resumed")
    paused_at: Optional[datetime] = None
    paused_by: Optional[Literal["user", "system"]] = None
    paused_reason: Optional[str] = None
    next: Optional[AiCheckinSlot] = Field(None, description="The next scheduled check-in, while on")
    autopilot: bool = Field(False, description="The autopilot switch: every automation that offers AI is at AI")
    rows: list[AiAutomationRow] = Field(default_factory=list, description="The automations table, in order")


class AiActingPolicy(ApiModel):
    """The rules every move Dime sends itself is held to (core/settings.py)."""

    adds_per_day: int = Field(..., description="Dime's own adds a day; over the matchup it keeps to the league's "
                                               "own add limits, which every add counts toward")
    seed_protected: int = Field(..., description="Dime never drops a player the user protected; a team it starts "
                                                 "acting on gets this many of its first draft picks protected, once")
    pause_refused: int = Field(..., description="It pauses itself after this many refused writes in a day")
    pause_same_block: int = Field(..., description="...or this many blocks by the same rule in a day")


class AiActing(ApiModel):
    """Whether Dime can act on its own at all, and the policy it acts within."""

    available: bool = Field(..., description="AI_ENABLED and AUTOPILOT_ENABLED, the server's kill switches: "
                                             "off, nothing at AI runs or sends")
    writes: bool = Field(..., description="ROSTER_WRITES_ENABLED: writes to ESPN are on")
    policy: AiActingPolicy


class AiFeatures(ApiModel):
    """The user's AI features, for the whole account."""

    memory: bool = Field(True, description="Dime keeps notes and reads them back")
    draft_rooms: bool = Field(True, description="Dime's side of the Draft desk")


class AiCheckinsData(ApiModel):
    teams: list[AiAutopilotTeam] = Field(..., description="The caller's teams Dime may run check-ins on")
    checkins: list[AiCheckinSummary] = Field(..., description="Newest first")
    month_usd: float = Field(..., description="This month's check-in spend, every autopilot team")
    cap_usd: float = Field(..., description="The check-ins' monthly budget, apart from the AI desk's")
    acting: Optional[AiActing] = None
    features: Optional[AiFeatures] = Field(None, description="The account's AI features")


class AiCheckinsResp(BaseResponse):
    """Response for GET /v1/internal/ai/checkins."""

    data: Optional[AiCheckinsData] = None


class AiCheckinRunReq(ApiModel):
    """Body for POST /v1/internal/ai/checkins: run one now."""

    team_id: int = Field(..., gt=0, le=INT4_MAX)
    kind: Optional[AiCheckinRunKind] = Field(None, description="Default: by the clock against today's first tip")


class AiCheckinResp(BaseResponse):
    data: Optional[AiCheckinSummary] = None


class AiAutopilotReq(ApiModel):
    """Body for PUT /v1/internal/ai/autopilot/{team_id}: the check-ins, the autopilot switch or the levels;
    what is left out stays as it is."""

    checkins: Optional[bool] = Field(None, description="true starts (or resumes, a pause Dime made itself "
                                                       "included) the team's check-ins, false pauses them")
    on: Optional[bool] = Field(None, description="The same as checkins (step 3's name for it)")
    autopilot: Optional[bool] = Field(None, description="The autopilot switch. On puts every automation that "
                                                        "offers AI at AI and turns check-ins and the AI "
                                                        "features on; off puts back what it changed")
    levels: Optional[dict[AiAutomationName, AiLevel]] = Field(
        None, description="Automations to set, to a level each offers. Changing one while autopilot is on "
                          "turns autopilot off and keeps the rest at AI")

    @model_validator(mode="after")
    def _something(self) -> "AiAutopilotReq":
        if self.on is not None and self.checkins is not None and self.on != self.checkins:
            raise ValueError("on and checkins disagree")
        if self.on is None and self.checkins is None and self.autopilot is None and not self.levels:
            raise ValueError("send checkins, autopilot or levels")
        return self


class AiAutopilotResp(BaseResponse):
    data: Optional[AiAutopilotTeam] = None


class AiSettingsReq(ApiModel):
    """Body for PUT /v1/internal/ai/settings: the features to change; what is left out stays as it is."""

    memory: Optional[bool] = None
    draft_rooms: Optional[bool] = None

    @model_validator(mode="after")
    def _something(self) -> "AiSettingsReq":
        if self.memory is None and self.draft_rooms is None:
            raise ValueError("send memory or draft_rooms")
        return self


class AiSettingsResp(BaseResponse):
    """Response for GET and PUT /v1/internal/ai/settings."""

    data: Optional[AiFeatures] = None


class AiDecisionVerdictReq(ApiModel):
    """Body for PUT /v1/internal/ai/decisions/{decision_id}/verdict."""

    verdict: Optional[AiVerdict] = Field(..., description="null clears it")


class AiDecisionVerdictData(ApiModel):
    decision_id: int
    verdict: Optional[AiVerdict] = None


class AiDecisionVerdictResp(BaseResponse):
    data: Optional[AiDecisionVerdictData] = None


class AiConversationSummary(ApiModel):
    id: int
    title: Optional[str] = Field(None, description="The first message, shortened; null until one is sent")
    team_id: Optional[int] = None
    kind: Literal["chat", "checkin", "draft", "room"] = Field(
        "chat", description="chat (the user's), a check-in's conversation, one of Dime's notes in a draft room, "
                            "or a draft room's Dime chat (room)")
    created_at: datetime
    updated_at: datetime
    turns: int


class AiPendingTurn(ApiModel):
    """The user's turn running now, as its stream had shown it about a second ago: what a page
    that lost the stream (left the desk, reloaded, dropped the connection) shows until the
    turn is written and joins `history`."""

    message: str = Field(..., description="The user's message")
    started_at: datetime
    status: Optional[str] = Field(None, description="What the agent is doing, as the stream's last `status` said; "
                                                    "null while it writes the answer")
    parts: list[AiPart] = Field(default_factory=list, description="The answer so far: text and blocks, in order")


class AiConversationDetail(AiConversationSummary):
    full: bool = Field(..., description="True when the conversation takes no more turns: start a new one")
    history: list[AiTurnView] = Field(..., description="Every turn, oldest first, failed ones included")
    checkin: Optional[AiCheckinSummary] = Field(None, description="The check-in that started it, for a check-in's "
                                                                 "conversation: its first turn's message is the "
                                                                 "server's brief, not the user's")
    pending: Optional[AiPendingTurn] = Field(None, description="The user's turn running now, until it is written: "
                                                               "read this again every few seconds while it is set")


class AiConversationResp(BaseResponse):
    data: Optional[AiConversationDetail] = None


class AiConversationListResp(BaseResponse):
    data: Optional[list[AiConversationSummary]] = None


class AiUsageData(ApiModel):
    access: bool = Field(..., description="Whether the caller may use the agent (it is invite-only)")
    month_usd: float = Field(..., description="The caller's agent spend this calendar month (UTC)")
    cap_usd: float = Field(..., description="The caller's monthly cap")
    model: str
    effort: str


class AiUsageResp(BaseResponse):
    data: Optional[AiUsageData] = None


class AiTurnFeedbackData(ApiModel):
    turn_id: int
    feedback: Optional[Literal["up", "down"]] = None


class AiTurnCommentReq(ApiModel):
    """Body for POST /v1/internal/ai/turns/{turn_id}/comment."""

    comment: Optional[str] = Field(..., max_length=AGENT_MESSAGE_MAX, pattern=NO_NUL,
                                   description="The note; null or blank clears it")


class AiTurnCommentData(ApiModel):
    turn_id: int
    comment: Optional[str] = None


class AiTurnCommentResp(BaseResponse):
    data: Optional[AiTurnCommentData] = None


class AiProposalCheckData(ApiModel):
    chip: AiProposalChip
    problems: list[str] = Field(..., description="Why the chip can't be staged now; empty when it can")


class AiProposalResp(BaseResponse):
    """Response for GET /v1/internal/ai/proposals/{proposal_id}."""

    data: Optional[AiProposalCheckData] = None


class AiProposalDismissResp(BaseResponse):
    """Response for POST /v1/internal/ai/proposals/{proposal_id}/dismiss."""

    data: Optional[AiProposalChip] = None


class AiTurnFeedbackResp(BaseResponse):
    data: Optional[AiTurnFeedbackData] = None


# ---- Dime's notes (the AI desk's "What Dime knows"; services/dime/memory.py) ----

AiNoteKind = Literal["plan", "player", "league", "opponent", "preference", "lesson", "note"]


class AiNote(ApiModel):
    note_id: int
    kind: AiNoteKind
    team_id: Optional[int] = Field(None, description="The team it is about; null for a note about the user")
    text: str
    recheck_on: Optional[date_type] = None
    author: Literal["dime", "user"]
    written_on: date_type
    retired_on: Optional[date_type] = None
    retired_by: Optional[Literal["dime", "user"]] = None
    retired_reason: Optional[str] = None


class AiNoteListResp(BaseResponse):
    """Response for GET /v1/internal/ai/notes."""

    data: Optional[list[AiNote]] = None


class AiNoteResp(BaseResponse):
    data: Optional[AiNote] = None


class AiNoteCreateReq(ApiModel):
    """Body for POST /v1/internal/ai/notes: a note the user writes for the agent."""

    kind: AiNoteKind = "preference"
    text: str = Field(..., min_length=1, max_length=500, pattern=NO_NUL_NOT_BLANK)
    team_id: Optional[int] = Field(None, gt=0, le=INT4_MAX)
    recheck_on: Optional[date_type] = None


class AiNoteEditReq(ApiModel):
    """Body for PATCH /v1/internal/ai/notes/{note_id}: the note is replaced by the user's version."""

    text: Optional[str] = Field(None, min_length=1, max_length=500, pattern=NO_NUL_NOT_BLANK)
    kind: Optional[AiNoteKind] = None
    recheck_on: Optional[date_type] = None
    clear_recheck: bool = False


# ---- the AI desk's timeline (the Dime desk redesign, step 1; services/dime/timeline.py) ----


class AiTimelineCall(ApiModel):
    """One call a check-in made, as the timeline shows it: the decision, what Dime did about it on its
    own, and how the move it sent went."""

    decision_id: int
    area: AiDecisionArea
    automation: AiDecisionAutomation
    call: AiDecisionCall
    summary: str
    reason: str
    proposal_id: Optional[int] = None
    verdict: Optional[AiVerdict] = Field(None, description="The user's call on it; null until they make one")
    action: Optional[AiDecisionAction] = Field(None, description="What Dime did about it on its own, where its row "
                                                                 "is at AI; null where the change is a review")
    result: Optional[MoveOutcome] = Field(None, description="How the move it sent went: the move ledger's row "
                                                            "for its proposal, rebuilt each night; null until "
                                                            "the ledger has it, and for anything not sent")


class AiAskView(ApiModel):
    """Something the user asked Dime to do at a time. It runs as a check-in of kind ask
    at `due_at`, one Dime turn on the check-ins budget."""

    ask_id: int
    team_id: int
    what: str = Field(..., description="What to do, in the words Dime saved")
    due_at: datetime
    state: AiAskState
    reason: Optional[str] = Field(None, description="Why it closed without running: user (cancelled), late "
                                                    "(missed), budget, not_allowed or off (skipped; off: Dime was "
                                                    "switched off on the server at its time), start_failed")
    created_at: datetime
    asked_in: Optional[int] = Field(None, description="The conversation it was asked in")
    checkin_id: Optional[int] = Field(None, description="The check-in that ran it")
    conversation_id: Optional[int] = Field(None, description="That check-in's conversation")
    move: Optional[AiAskMove] = Field(None, description="The move it comes down to, when the user named one")


class AiAskApprovalReq(ApiModel):
    """Body for PUT /v1/internal/ai/asks/{ask_id}/approval."""

    approved: bool = Field(..., description="true: Dime may send the ask's move itself; false takes that back")


class AiAsksData(ApiModel):
    team_id: int
    waiting: list[AiAskView] = Field(..., description="Asks still to run, soonest first")
    recent: list[AiAskView] = Field(..., description="The others due in the last day, latest first")


class AiAsksResp(BaseResponse):
    """Response for GET /v1/internal/ai/asks."""

    data: Optional[AiAsksData] = None


class AiAskResp(BaseResponse):
    """Response for DELETE /v1/internal/ai/asks/{ask_id} and PUT /v1/internal/ai/asks/{ask_id}/approval."""

    data: Optional[AiAskView] = None


class AiTimelineCheckin(AiCheckinSummary):
    """A check-in on the timeline: its summary, its calls and the notes its own turn wrote."""

    calls: list[AiTimelineCall] = Field(default_factory=list, description="In the order it made them")
    notes: list[AiNote] = Field(default_factory=list, description="Notes its own turn wrote (a revision is a new "
                                                                  "note), retired ones included")
    ask: Optional[AiAskView] = Field(None, description="The ask it ran (kind ask)")


class AiTimelineData(ApiModel):
    team_id: int
    date: date_type = Field(..., description="The fantasy day shown (ESPN's day, turning at 3 AM ET)")
    today: date_type = Field(..., description="The fantasy day it is now")
    starts_at: datetime = Field(..., description="When the day began: 3 AM ET on it")
    ends_at: datetime = Field(..., description="When it ends: 3 AM ET the next day")
    checkins_on: bool = Field(..., description="The team's check-ins run on the schedule")
    first_tip: Optional[datetime] = Field(None, description="The day's first fantasy tip; null on a day with no "
                                                            "games")
    checkins: list[AiTimelineCheckin] = Field(..., description="The check-ins that ran in the day, oldest first "
                                                               "(by when they ran: the night follow-up about "
                                                               "Thursday is on Friday)")
    upcoming: list[AiCheckinSlot] = Field(..., description="The day's scheduled check-ins still to come; none on "
                                                           "a past day or while check-ins are off")
    notes_due: list[AiNote] = Field(..., description="Live notes set to recheck on the day")
    asks: list[AiAskView] = Field(default_factory=list,
                                  description="The user's asks due in the day that haven't run: waiting, or "
                                              "closed without running (cancelled, missed, skipped). One that "
                                              "ran is its check-in, with `ask` set")


class AiTimelineResp(BaseResponse):
    """Response for GET /v1/internal/ai/timeline."""

    data: Optional[AiTimelineData] = None
