"""
The messages of the durable flows on Restate (Backboard row `restate-flows`): what the backend sends
the flows service as commands, and what its step routes (api/v1/internal/flows.py) take and answer.
Scheduled pickups, stream lanes, what the user asks Dime to do at a time, a user's settings, the teams Dime
runs and its check-ins on them, and the swap a late scratch calls for.

These models are the only place a message is described. `api/contract.py` writes them out as the
backend's contract, the type registry generates the flows service's Go types from that, and CI
publishes a change (.github/workflows/contract.yml). So what a field is and what an id counts are
said here, in the docstrings and descriptions, and show up beside the type on the other side.

**A change has to suit a build that doesn't have it yet.** The two ends deploy at different times, and
Restate keeps a command and its answer in its journal across a deploy. So a message only gains fields
that may be left out, and a set of words only gains words. Anything else is a new message beside the
old one; what is going away is marked `deprecated` in one release and deleted in a later one. The
registry's check refuses the rest.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Literal, Optional

from pydantic import AwareDatetime, Field

from cv_core.flows import Command, Message, Words
from schemas.common import BaseResponse

# ------------------------------- ids ------------------------------- #
# Named (`type`), so each stays a type of its own in the contract and in Go, where one can't be passed
# for another.

type UserId = Annotated[int, Field(gt=0, description="a Court Vision user (usr.users.id)")]
type TeamId = Annotated[int, Field(gt=0, description="a team someone saved in Court Vision (usr.teams.team_id), "
                                                     "not an NBA team")]
type EspnPlayerId = Annotated[int, Field(gt=0, description="a player in ESPN's numbering, not the NBA's "
                                                           "(nba.players.id)")]
type NbaPlayerId = Annotated[int, Field(gt=0, description="a player in the NBA's numbering (nba.players.id), not "
                                                          "ESPN's")]
type NewsItemId = Annotated[int, Field(gt=0, description="a stored news item (nba.news_items.id)")]
type EspnDayId = Annotated[int, Field(gt=0, description="a day of the season in ESPN's count (its scoringPeriodId)")]
type PickupId = Annotated[int, Field(gt=0, description="a scheduled pickup (usr.scheduled_pickups.id)")]
type LaneId = Annotated[int, Field(gt=0, description="a stream lane (usr.stream_lanes.id)")]
type LeagueId = Annotated[int, Field(gt=0, description="a fantasy league as Court Vision keeps it (usr.leagues.id), not "
                                                       "ESPN's number for it")]
type AskId = Annotated[int, Field(gt=0, description="something a user asked Dime to do at a time (usr.ai_asks.id)")]
type ConversationId = Annotated[int, Field(gt=0, description="a conversation with Dime (usr.ai_conversations.id)")]
type CheckinId = Annotated[int, Field(gt=0, description="one of Dime's check-ins (usr.ai_checkins.id)")]
type SpendId = Annotated[int, Field(gt=0, description="an entry in the AI's spend (usr.ai_spend.id)")]


# ------------------------------- pickups ------------------------------- #

type PickupOutcome = Annotated[
    Literal["stored", "duplicate", "refused", "conflict",
            "cancelled", "not_pending", "in_progress", "not_found",
            "attempted", "waiting", "settled", "claim_kept"],
    Field(description="What a step did about a pickup. An answer, never an error, so nothing retries a step that "
                      "gave one."),
    Words({
        "stored": "write: the row is in (this call's, or an earlier run of it)",
        "duplicate": "write: that player already has a pending pickup on the team, so this one is kept as failed",
        "refused": "write: the player to drop holds an active stream lane, so this one is kept as failed",
        "conflict": "write: the id is another pickup's, or one the table's sequence never handed out",
        "cancelled": "cancel: it is off, by this call or an earlier one",
        "not_pending": "cancel: it had already ended",
        "in_progress": "cancel: an attempt has its move out with no answer yet, so it can't be called back",
        "not_found": "cancel, attempt: no such pickup of this team's",
        "attempted": "attempt: this call ran the attempt (the row says how it went)",
        "waiting": "attempt: not due yet, or another attempt holds it",
        "settled": "attempt: it had already ended",
        "claim_kept": "cancel: its waiver claim is in, and the provider couldn't be reached to take it back, so the pickup "
                      "stays as it is",
    }),
]


class SchedulePickup(Message):
    """A pickup the backend has checked against the board and the pool, to store and to make at its time."""

    user_id: UserId
    """whose pickup it is"""
    team_id: TeamId
    """the team it is for"""
    add_player_id: EspnPlayerId
    """the free agent to add"""
    drop_player_id: Optional[EspnPlayerId] = None
    """the player to release; none when a seat is open"""
    add_name: str
    """the add's name, for the emails and the desk"""
    add_team: Optional[str] = None
    """the add's NBA team, abbreviated"""
    drop_name: Optional[str] = None
    """the drop's name"""
    drop_team: Optional[str] = None
    """the drop's NBA team, abbreviated"""
    scoring_period_id: EspnDayId
    """the day the pickup is for"""
    nba_date: date
    """that day on the calendar"""
    not_before_at: AwareDatetime
    """when the first attempt is made"""
    deadline_at: Optional[AwareDatetime] = None
    """the day's first tip, after which it has expired; none: until the day passes"""
    made_by_autopilot: bool = False
    """whether Dime scheduled it"""
    start_over_idle: bool = False
    """whether he starts over a starter with no game when that day's lineup is full"""
    claim_on_waivers: bool = False
    """whether to put in a waiver claim when he is still on waivers at the first attempt"""


class TakePickup(Message):
    """A checked pickup to have stored and made. Its key is the team's id, so what a team asks for goes in order."""

    pickup_id: PickupId
    """the id it will have, taken from the table's sequence"""
    pickup: SchedulePickup
    """what to store"""


class CallOffPickup(Message):
    """Call one of the team's pickups off. Its key is the team's id, so it comes after the pickup itself."""

    pickup_id: PickupId
    """the pickup"""


class CancelPickup(Message):
    """Call a pickup off, if it is this team's and nothing is making it right now."""

    team_id: TeamId
    """the team the caller owns"""


class PickupRefusal(Message):
    """Why a pickup wasn't stored, for the desk to show."""

    error_code: str
    """the API's code for it"""
    message: str
    """the sentence the desk shows"""
    data: Optional[dict[str, Any]] = None
    """what the desk needs to explain it"""


class PickupAnswer(Message):
    """What a step or a command answers about one pickup."""

    outcome: PickupOutcome
    """what happened"""
    pickup: Optional[dict[str, Any]] = None
    """the pickup as the desk shows it (a ScheduledPickup), passed on unread"""
    due_at: Optional[AwareDatetime] = None
    """when the next attempt is due, while it is pending: the flow's timer"""
    error: Optional[PickupRefusal] = None
    """duplicate, refused, conflict: why"""


class PickupStepResp(BaseResponse):
    """The envelope around a pickup step's answer."""

    data: Optional[PickupAnswer] = None


# ------------------------------- stream lanes ------------------------------- #

type LaneStatus = Annotated[
    Literal["active", "paused", "ended"],
    Field(description="Where a stream lane stands."),
    Words({
        "active": "it decides who holds its spot, day by day",
        "paused": "it waits for the user: nothing is decided and nothing is scheduled",
        "ended": "it is over (stopped, or its matchup is)",
    }),
]

type LaneNotify = Annotated[
    Literal["email", "desk"],
    Field(description="Where the owner hears what a lane did."),
    Words({"email": "by email, and on the desk", "desk": "on the desk only"}),
]

type LaneOutcome = Annotated[
    Literal["stored", "exists", "limit", "changed", "busy", "ended", "not_found", "late", "looked"],
    Field(description="What a step did about a team's stream lanes. An answer, never an error, so nothing retries "
                      "a step that gave one."),
    Words({
        "stored": "take: the lane is in (this call's, or an earlier run of it)",
        "exists": "take: that spot already has an open lane, so this one is kept as ended",
        "limit": "take: the team has as many open lanes as it may, so this one is kept as ended",
        "changed": "update: done (by this call, or an earlier run of it)",
        "busy": "update: the lane's pickup is being made right now, so it can't be called off",
        "ended": "update: the lane had already ended",
        "not_found": "update: no such lane of this team's. take: the team is gone",
        "late": "start, change: the caller had stopped waiting by the time it ran, so nothing was done",
        "looked": "decide: every decision that was due has been made, or put off to a time",
    }),
]


class LanePlan(Message):
    """The projection of a lane that is planned together with one that starts now."""

    lane_id: LaneId
    """the other lane"""
    attempts: int
    """how many decisions it had made when it was read: once it has made another, its own plan stands"""
    projection: dict[str, Any]
    """who holds its spot each day, as the backend stores it, passed on unread"""


class TakeLane(Message):
    """A stream lane the backend has checked and planned, to have stored and decided day by day. Its key is the team's id."""

    lane_id: LaneId
    """the id it will have, taken from the table's sequence before the call"""
    user_id: UserId
    """whose lane it is"""
    holder_player_id: EspnPlayerId
    """the player whose spot it streams"""
    holder_name: str
    """his name, for the emails and the desk"""
    holder_team: Optional[str] = None
    """his NBA team, abbreviated"""
    start_period: EspnDayId
    """the first day it decides"""
    start_date: date
    """that day on the calendar"""
    end_period: EspnDayId
    """the matchup's last day, and the lane's"""
    end_date: date
    """that day on the calendar"""
    first_decision_at: AwareDatetime
    """when the first decision is made: the first moment a pickup for its first day can go"""
    notify: LaneNotify
    """where the owner hears what it did"""
    projection: dict[str, Any]
    """who holds the spot each day, as the backend stores it, passed on unread"""
    others: list[LanePlan]
    """the team's other lanes that were planned again with it"""
    reason: Optional[str] = None
    """why it was started, when Dime proposed it"""
    detail: Optional[str] = None
    """Dime's own words for that"""


class UpdateLane(Message):
    """Pause, resume or stop one of the team's stream lanes, or change where its owner hears of it. Its key is the team's id,
    so what a team asks for is done in order."""

    lane_id: LaneId
    """which lane"""
    status: Optional[LaneStatus] = None
    """what it becomes; none: it stays as it is"""
    notify: Optional[LaneNotify] = None
    """where its owner hears of it from now on; none: as before"""
    reason: Optional[str] = None
    """why, for the lane's history (paused_by_user, stopped, matchup_over, ...)"""
    detail: Optional[str] = None
    """more about why, in words"""
    next_period: Optional[EspnDayId] = None
    """resuming: the next day it decides"""
    next_decision_at: Optional[AwareDatetime] = None
    """resuming: when that decision is made"""


class StartLane(TakeLane):
    """A lane to store, as it was asked for before TakeLane."""

    team_id: TeamId
    """the team it is on"""
    good_until: AwareDatetime
    """when the caller stops waiting: a write that would land later doesn't"""


class ChangeLane(UpdateLane):
    """A change to a lane, as it was asked for before UpdateLane."""

    team_id: TeamId
    """the team the caller owns"""
    good_until: AwareDatetime
    """when the caller stops waiting: a change that would land later doesn't"""


class PickupTimer(Message):
    """A pickup a lane's step stored, for the flow to time."""

    pickup_id: PickupId
    """which pickup"""
    due_at: AwareDatetime
    """when its next attempt is due"""


class LaneAnswer(Message):
    """What a step or a command answers about a team's stream lanes."""

    outcome: LaneOutcome
    """what happened"""
    lane: Optional[dict[str, Any]] = None
    """the lane as the desk shows it (a StreamLane), passed on unread"""
    due_at: Optional[AwareDatetime] = None
    """when the team's next decision is due: the flow's timer. None with no active lane"""
    timed: list[PickupTimer]
    """the pickups the team's lanes have waiting, each with its time"""
    dropped: list[PickupId]
    """the pickups this step called off, whose timers go"""


class LaneStepResp(BaseResponse):
    """The envelope around a lane step's answer."""

    data: Optional[LaneAnswer] = None


# ------------------------------- asks ------------------------------- #

type AskOutcome = Annotated[
    Literal["stored", "limit", "cancelled", "closed", "not_found", "late", "looked"],
    Field(description="What a step did about a team's asks. An answer, never an error, so nothing retries a step "
                      "that gave one."),
    Words({
        "stored": "take: the ask is in (this call's, or an earlier run of it)",
        "limit": "schedule: the team has as many asks waiting as it may",
        "cancelled": "cancel: it was waiting, and now it is off (by this call, or an earlier run of it)",
        "closed": "cancel: it had already run or closed",
        "not_found": "cancel: no such ask of this team's. take: the team is gone",
        "late": "schedule: the caller had stopped waiting by the time it ran, so nothing was done",
        "looked": "run: the asks that were due have started, closed, or wait for the check-in running now",
    }),
]


class TakeAsk(Message):
    """Something the user asked Dime to do at a time, checked by the backend, to have stored and run then. Its key is the
    id of the team it is about."""

    ask_id: AskId
    """the id it will have, taken from the table's sequence before the call"""
    user_id: UserId
    """who asked"""
    conversation_id: ConversationId
    """the chat it was asked in"""
    what: str
    """what to do, in the user's words"""
    due_at: AwareDatetime
    """when to do it"""
    move: Optional[dict[str, Any]] = None
    """the one move it comes down to, as the backend stores it, passed on unread"""


class ScheduleAsk(TakeAsk):
    """An ask to store, as it was asked for before TakeAsk."""

    team_id: TeamId
    """the team it is about"""
    good_until: AwareDatetime
    """when the caller stops waiting: a write that would land later doesn't"""


class CancelAsk(Message):
    """Call off an ask that hasn't run yet."""

    ask_id: AskId
    """which ask"""


class Look(Message):
    """Something the object waits on has changed: look now rather than at its time."""

    why: str
    """what changed, for the logs"""


class AskAnswer(Message):
    """What a step or a command answers about a team's asks."""

    outcome: AskOutcome
    """what happened"""
    due_at: Optional[AwareDatetime] = None
    """when the team's asks are looked at next: the flow's timer. None with none waiting"""


class AskStepResp(BaseResponse):
    """The envelope around an ask step's answer."""

    data: Optional[AskAnswer] = None


# ------------------------------- late scratches ------------------------------- #

type ScratchOutcome = Annotated[
    Literal["answered", "again", "superseded", "known"],
    Field(description="What the step did about a verdict change. An answer, never an error, so nothing retries a "
                      "step that gave one."),
    Words({
        "answered": "every team that wants it has had its swap or its email",
        "again": "some teams couldn't be answered yet (ESPN was busy, or another swap held the team): ask again at "
                 "`due_at`. The others are done",
        "superseded": "the verdict has moved on since, so this change calls for nothing",
        "known": "it was answered before, or his game has tipped: there is nothing left to do",
    }),
]


class ScratchedPlayer(Message):
    """A player's verdict for a game not yet tipped has changed: the swap it calls for, on every team that
    wants one."""

    player_id: NbaPlayerId
    """who"""
    game_date: date
    """the night of his game, an Eastern date"""
    verdict: str
    """what it is now (out, doubtful, available)"""
    previous_verdict: Optional[str] = None
    """what it was; none: he had no verdict before"""
    reason: Optional[str] = None
    """the injury, as the source words it"""
    source: Optional[str] = None
    """which source decided it"""
    changed_at: AwareDatetime
    """when it changed: with the player and the night, which change this is"""


class ScratchAnswer(Message):
    """What came of a verdict change."""

    outcome: ScratchOutcome
    """what happened"""
    teams: int = 0
    """how many teams this step answered"""
    applied: int = 0
    """how many of them had a swap made"""
    emailed: int = 0
    """how many owners were emailed"""
    due_at: Optional[AwareDatetime] = None
    """again: when to ask again. None once his game day is over"""


class ScratchStepResp(BaseResponse):
    """The envelope around a late scratch's answer."""

    data: Optional[ScratchAnswer] = None


# ------------------------------- objects and their times ------------------------------- #

type TimedObject = Annotated[
    Literal["Pickup", "Lane", "Ask", "Calendar", "Team"],
    Field(description="An object of the flows service that holds a timer for rows in the database."),
    Words({
        "Pickup": "one scheduled pickup, by its id",
        "Lane": "a team's stream lanes, by the team's id",
        "Ask": "a team's asks, by the team's id",
        "Calendar": "a job of the calendar, by its name (question-retention)",
        "Team": "a team somebody saved, by its id: its daily actions, its lineup and Dime's check-ins",
    }),
]


class Timer(Message):
    """When an object has to look next, as the database has it."""

    object: TimedObject
    """which kind of object"""
    key: str
    """which one"""
    due_at: AwareDatetime
    """when it is due"""


# ------------------------------- teams ------------------------------- #


class VerdictKey(Message):
    """A player's verdict for one night, by its key: the rest is read from the database."""

    player_id: NbaPlayerId
    """who"""
    game_date: date
    """the night, an Eastern date"""


class CameIn(Message):
    """What a look at the outside sources found, before anybody has said whose team it is about."""

    verdicts: list[VerdictKey]
    """the players whose verdict changed before a game of theirs"""
    news: list[NewsItemId]
    """the news items that were stored"""
    schedule_moved: bool = False
    """a game was added, dropped or moved to another day or time"""


class LookAtTeam(Message):
    """What has come in about a team's players since the last look that was answered."""

    verdicts: list[VerdictKey]
    """the players whose verdict changed"""
    news: list[NewsItemId]
    """the news items about its players"""


class TeamAnswer(Message):
    """What a look at a team did: what was due before the day's first tip, and one of Dime's check-ins."""

    did: str
    """what it did or found, in words, for the logs"""
    due_at: Optional[AwareDatetime] = None
    """when the team is looked at next: for its daily actions, its lineup or its next check-in, or when the
    check-in now running is given up on. None: nothing is switched on for it, and nothing is running on it"""


class TeamStepResp(BaseResponse):
    """The envelope around a team look's answer."""

    data: Optional[TeamAnswer] = None


class HeardByTeam(Message):
    """What came in that is about one team's players."""

    team_id: TeamId
    """which team"""
    heard: LookAtTeam
    """what it hears"""


class FactsAnswer(Message):
    """Whose teams what came in is about."""

    did: str
    """in words, for the logs"""
    heard: list[HeardByTeam]
    """each team Dime listens on that has a player it is about"""
    timed: list[Timer]
    """the teams whose times rest on the schedule, when it has moved: each looks again now"""


class FactsStepResp(BaseResponse):
    """The envelope around the facts' answer."""

    data: Optional[FactsAnswer] = None


class Told(Message):
    """What an object answers a word that something has changed."""

    due_at: Optional[AwareDatetime] = None
    """when it looks"""


# ------------------------------- check-ins ------------------------------- #

type CheckinOutcome = Annotated[
    Literal["done", "failed", "skipped", "over"],
    Field(description="How a check-in ended. An answer, never an error: only a step that was cut off is asked again."),
    Words({
        "done": "it ran to its end",
        "failed": "it ended without one (the model didn't answer, the month's budget is used up, it was cut off "
                  "twice or too late to begin again), and the row says why",
        "skipped": "what it was for had gone to another one",
        "over": "it had ended before this call",
    }),
]


class RunCheckin(Message):
    """A check-in the backend has claimed for a team: run it to its end."""

    reservation_id: Optional[SpendId] = None
    """the budget put by for its first run; none: that run puts it by itself"""


class CheckinAnswer(Message):
    """How a check-in ended."""

    outcome: CheckinOutcome
    """what happened"""


class CheckinStepResp(BaseResponse):
    """The envelope around a check-in's answer."""

    data: Optional[CheckinAnswer] = None


# ------------------------------- leagues ------------------------------- #


class OpenLeague(Message):
    """Somebody has a league open."""

    until: AwareDatetime
    """how long that holds; said again while they do"""


class LeagueMoved(Message):
    """Somebody here has made a move in a league."""

    look_at: AwareDatetime
    """from when on whatever ESPN answers has it"""


# ------------------------------- the calendar ------------------------------- #


class RetentionAnswer(Message):
    """What the daily sweep of old question texts did."""

    redacted: int
    """how many questions lost their text and context"""
    due_at: AwareDatetime
    """when the next sweep is"""


class RetentionStepResp(BaseResponse):
    """The envelope around the sweep's answer."""

    data: Optional[RetentionAnswer] = None


# ------------------------------- timers ------------------------------- #


class Timers(Message):
    """Every timer the database's rows call for: what the flows service restores its own from."""

    timers: list[Timer]
    """one per object that has something waiting"""


class TimersStepResp(BaseResponse):
    """The envelope around the timers."""

    data: Optional[Timers] = None


# ------------------------------- settings ------------------------------- #

type SettingsKind = Annotated[
    Literal["account", "team", "team_default", "dime"],
    Field(description="Which of a user's settings are saved."),
    Words({
        "account": "the account's notification and automation settings, which every team without its own follows",
        "team": "one team's own values for them",
        "team_default": "one team's own values go, so it follows the account again",
        "dime": "what Dime does on a team: its switch, its check-ins and each automation's level",
    }),
]

type SettingsOutcome = Annotated[
    Literal["saved", "refused", "late"],
    Field(description="What the step did about a save. An answer, never an error, so nothing retries a step that "
                      "gave one."),
    Words({
        "saved": "it is in (by this call, or an earlier run of it)",
        "refused": "it can't be saved, and why",
        "late": "save: the caller had stopped waiting by the time it ran, so nothing was done",
    }),
]


class TakeSettings(Message):
    """Settings a user saved, checked by the backend, to store and to act on: what is due on a team follows from them. Its key
    is the user's id, so what they save is stored in the order they saved it."""

    kind: SettingsKind
    """which settings"""
    team_id: Optional[TeamId] = None
    """the team they are for; none for the account's"""
    values: dict[str, Any]
    """the fields that were sent, as the backend stores them, passed on unread"""
    asked_at: AwareDatetime
    """when they were saved, to the microsecond, which says which of the user's saves this is: it is stored once"""


class SaveSettings(Message):
    """Settings to store, as they were sent before TakeSettings."""

    kind: SettingsKind
    """which settings"""
    team_id: Optional[TeamId] = None
    """the team they are for; none for the account's"""
    values: dict[str, Any]
    """the fields that were sent, as the backend stores them, passed on unread"""
    good_until: AwareDatetime
    """when the caller stops waiting: a write that would land later doesn't"""


class SettingsRefusal(Message):
    """Why settings weren't saved, for the desk to show."""

    status_code: int
    """the API's status for it"""
    error_code: str
    """the API's code for it"""
    message: str
    """the sentence the desk shows"""


class SettingsAnswer(Message):
    """What a save did, and the times that follow from it."""

    outcome: SettingsOutcome
    """what happened"""
    error: Optional[SettingsRefusal] = None
    """refused: why"""
    timed: list[Timer]
    """the objects whose times rest on what was saved, and when each looks next"""


class SettingsStepResp(BaseResponse):
    """The envelope around a save's answer."""

    data: Optional[SettingsAnswer] = None


# ------------------------------- commands ------------------------------- #
# Handlers of the flows service that the backend calls through Restate's ingress (services/clients/flows_client.py).

PICKUP_TAKE = Command("Pickups", "take", TakePickup, PickupAnswer,
                      "Store one of the team's pickups, however long that takes, and have it made at its time. The key is the "
                      "team's id.")
PICKUP_CALL_OFF = Command("Pickups", "cancel", CallOffPickup, PickupAnswer,
                          "Call one of the team's pickups off and drop its timer. The key is the team's id.")
LANE_TAKE = Command("Lane", "take", TakeLane, LaneAnswer,
                    "Store one of the team's lanes, however long that takes, and time the team's next decision. The key is the "
                    "team's id.")
LANE_UPDATE = Command("Lane", "update", UpdateLane, LaneAnswer,
                      "Pause, resume or stop a lane, however long that takes, and time what is left. A pause or a stop calls off "
                      "its pickup. The key is the team's id.")
ASK_TAKE = Command("Ask", "take", TakeAsk, AskAnswer,
                   "Store one of the team's asks, however long that takes, and have it run at its time. The key is the team's id.")
ASK_CALL_OFF = Command("Ask", "call_off", CancelAsk, AskAnswer,
                       "Call one of the team's asks off and time what is left. The key is the team's id.")
ASK_LOOK = Command("Ask", "look", Look, AskAnswer,
                   "Run the team's asks that are due: its check-in has ended, so the ones that waited for it can go.")

TEAM_LOOK = Command("Team", "look", Look, Told,
                    "Look at a team now: its settings were saved while the flows couldn't be reached, say, or its "
                    "check-in has ended, so that what came in meanwhile can be answered.")
CHECKIN_RUN = Command("Checkin", "run", RunCheckin, CheckinAnswer,
                      "Run a check-in the backend has claimed, and run it again if it is cut off. The key is the "
                      "check-in's id.")
ACCOUNT_TAKE = Command("Account", "take", TakeSettings, SettingsAnswer,
                       "Store settings a user saved, however long that takes, and have what follows from them look again. The key is "
                       "the user's id: the account's own settings reach every team of theirs, so one save at a time.")
CALENDAR_LOOK = Command("Calendar", "look", Look, Told, "Have a job of the calendar look now.")
LEAGUE_OPEN = Command("League", "open", OpenLeague, Told,
                      "Somebody has the league open: ask ESPN whether it has changed every few seconds until then. The "
                      "key is the league's id.")
LEAGUE_MOVED = Command("League", "moved", LeagueMoved, Told,
                       "Somebody here has made a move in the league: ask ESPN about it then, whatever was timed. The key "
                       "is the league's id.")

# Every command the backend sends, for the contract.
COMMANDS: tuple[Command, ...] = (PICKUP_TAKE, PICKUP_CALL_OFF, LANE_TAKE, LANE_UPDATE, ASK_TAKE, ASK_CALL_OFF, ASK_LOOK,
                                 TEAM_LOOK, CHECKIN_RUN, ACCOUNT_TAKE, CALENDAR_LOOK, LEAGUE_OPEN, LEAGUE_MOVED)

# Pickups, lanes, asks and settings as they were sent before, for what is on its way while the new ones are deployed. Nothing sends
# these any more: the flows service lets go of them next, and then they are deleted
PICKUP_SCHEDULE = Command("Pickup", "schedule", SchedulePickup, PickupAnswer,
                          "Store the pickup and time its first attempt.")
PICKUP_CANCEL = Command("Pickup", "cancel", CancelPickup, PickupAnswer, "Call it off and drop its timer.")
LANE_START = Command("Lane", "start", StartLane, LaneAnswer, "Store the lane and time the team's next decision.")
LANE_CHANGE = Command("Lane", "change", ChangeLane, LaneAnswer,
                      "Pause, resume or stop a lane, and time what is left. A pause or a stop calls off its pickup.")
ASK_SCHEDULE = Command("Ask", "schedule", ScheduleAsk, AskAnswer, "Store the ask and time it.")
ASK_CANCEL = Command("Ask", "cancel", CancelAsk, AskAnswer, "Call the ask off and time what is left.")
ACCOUNT_SAVE = Command("Account", "save", SaveSettings, SettingsAnswer,
                       "Save a user's settings, and have what follows from them look again.")
GOING: tuple[Command, ...] = (PICKUP_SCHEDULE, PICKUP_CANCEL, LANE_START, LANE_CHANGE, ASK_SCHEDULE, ASK_CANCEL, ACCOUNT_SAVE)
