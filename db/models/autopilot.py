"""
usr.autopilot, usr.ai_checkins, usr.ai_decisions, usr.autopilot_actions and
usr.autopilot_events -- Dime's check-ins (migration 0042, the Dime autopilot plan,
step 3; services/dime/checkins.py), what it does on its own (migration 0044, step 5;
services/dime/acting.py), the events that start a check-in (migration 0045, step 6;
services/dime/events.py) and what the user asks Dime to do at a time (migration 0055, the Dime
desk redesign's step 2; services/dime/asks.py), and what the decision graph would have done at each
check-in (migration 0087; services/dime/checkin_graph_runs.py).

A team Dime runs on has an `Autopilot` row (any team of an account with CV AI access),
which also says which automations Dime does itself there (`ai_rows`, and the
`autopilot` switch; services/moves/autonomy.py). Each check-in Dime starts itself is an `AiCheckin`,
claimed by its insert and settled with its turn; each call the check-in makes,
holds included, is an `AiDecision`, which the user marks agree or disagree; a
change Dime was allowed to act on is an `AutopilotAction`, with the policy's
verdict and the write's outcome; a verdict change or news item about a rostered player
is an `AutopilotEvent`, pending until a check-in takes it; an ask is an `AiAsk`, which runs
as a check-in of kind ask when it falls due. `AutopilotRoster` is each team's roster as Dime last
read it (migration 0075), which says which players' news and verdicts are its events. Backend-only.
"""

from datetime import datetime, timezone

from peewee import (
    BigAutoField, BigIntegerField, BooleanField, CompositeKey, DateField, DateTimeField, ForeignKeyField,
    IntegerField, SmallIntegerField, TextField,
)
from playhouse.postgres_ext import ArrayField, BinaryJSONField

from db.base import BaseModel
from db.models.ai_conversations import AiConversation, AiProposal, AiTurn
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Autopilot(BaseModel):
    """One team Dime runs check-ins on. `paused_at` is the Pause switch (check-ins off);
    `active_since` is when it last started or resumed. `ai_rows` are the automations at AI
    (lineup, daily_actions, lanes, late_scratch); `autopilot` puts every one that offers AI
    there while it is on, and `restore` is what it changed coming on, put back going off
    (services/moves/autonomy.py reads them)."""

    team_id = ForeignKeyField(Team, column_name="team_id", primary_key=True, on_delete="CASCADE")
    user_id = ForeignKeyField(User, column_name="user_id", on_delete="CASCADE")
    created_at = DateTimeField(default=_now)
    updated_at = DateTimeField(default=_now)
    active_since = DateTimeField(default=_now)
    paused_at = DateTimeField(null=True)
    paused_by = TextField(null=True)          # user | system
    paused_reason = TextField(null=True)
    ai_rows = ArrayField(TextField, default=list)
    autopilot = BooleanField(default=False)
    restore = BinaryJSONField(null=True)
    # When the team's first draft picks were protected for Dime, once (0050; roster_protection.seed)
    protections_seeded_at = DateTimeField(null=True)
    # When the team is looked at next (services/dime/checkins.py writes it); its Team object holds the timer
    next_checkin_at = DateTimeField(null=True)

    class Meta:
        table_name = "autopilot"
        schema = "usr"


class AiCheckin(BaseModel):
    """One turn Dime started itself: `kind` morning | weekly | pre_lock | night | event | ask (the
    user's ask, run at its time), about the game day `nba_date`. `state` running | done | failed | missed | skipped
    (`reason`: nothing_new when its board held nothing Claude hadn't looked at)."""

    id = BigAutoField(primary_key=True)
    team_id = ForeignKeyField(Team, column_name="team_id", on_delete="CASCADE")
    user_id = ForeignKeyField(User, column_name="user_id", on_delete="CASCADE")
    kind = TextField()
    nba_date = DateField()
    manual = BooleanField(default=False)
    due_at = DateTimeField()
    state = TextField(default="running")
    reason = TextField(null=True)
    conversation_id = ForeignKeyField(AiConversation, column_name="conversation_id", null=True,
                                      on_delete="SET NULL")
    turn_id = ForeignKeyField(AiTurn, column_name="turn_id", null=True, on_delete="SET NULL")
    cost_micros = BigIntegerField(default=0)
    started_at = DateTimeField(default=_now)
    finished_at = DateTimeField(null=True)
    # When a running one counts as dead and is failed as stale (migration 0070)
    stale_at = DateTimeField(null=True)
    # How many times it has been begun (migration 0097): 0 while it waits for its flow, 2 when it was cut off
    # and runs again. Null on those from before, which no flow runs
    runs = SmallIntegerField(null=True)

    class Meta:
        table_name = "ai_checkins"
        schema = "usr"


class AiDecision(BaseModel):
    """One call a check-in made: `area` lineup | streaming | adds_drops | other, `automation`
    (whose plan it reviewed) auto_lineup | stream_lane | scheduled_pickup | none, `call` hold |
    change, and the shadow proposal behind a change. `verdict` is the user's agree / disagree."""

    id = BigAutoField(primary_key=True)
    checkin_id = ForeignKeyField(AiCheckin, column_name="checkin_id", on_delete="CASCADE")
    user_id = ForeignKeyField(User, column_name="user_id", on_delete="CASCADE")
    team_id = ForeignKeyField(Team, column_name="team_id", on_delete="CASCADE")
    area = TextField()
    automation = TextField(default="none")
    call = TextField()
    summary = TextField()
    reason = TextField()
    proposal_id = ForeignKeyField(AiProposal, column_name="proposal_id", null=True, on_delete="SET NULL")
    verdict = TextField(null=True)           # agree | disagree
    verdict_at = DateTimeField(null=True)
    created_at = DateTimeField(default=_now)

    class Meta:
        table_name = "ai_decisions"
        schema = "usr"


class AiCheckinGraph(BaseModel):
    """What the decision graph's rules at `version` made of a check-in's board, beside what the
    check-in did (services/dime/checkin_graph.py). `forks` are its picks, each with its `result` against
    the check-in's own `calls`; `missed` is what the check-in changed that no fork is about. One that was
    skipped because no fork was new has its picks alone. The model
    and its cost are Jev's: no model and 0 when the numbers settled every fork, and no cost when Jev's
    answer didn't say."""

    checkin_id = ForeignKeyField(AiCheckin, column_name="checkin_id", on_delete="CASCADE")
    version = SmallIntegerField()
    created_at = DateTimeField(default=_now)
    forks = BinaryJSONField()
    calls = BinaryJSONField()
    missed = BinaryJSONField()
    same = SmallIntegerField()
    differs = SmallIntegerField()
    asked = SmallIntegerField()
    model = TextField(null=True)
    input_tokens = IntegerField(default=0)
    cost_micros = BigIntegerField(null=True)

    class Meta:
        table_name = "ai_checkin_graphs"
        schema = "usr"
        primary_key = CompositeKey("checkin_id", "version")


class AutopilotAction(BaseModel):
    """A change a check-in committed on an automation at AI: `capability` the automation it counts
    under (lineup | daily_actions | lanes | late_scratch, or ask for the move the user approved on their
    ask, which counts under none), the proposal's `kind`, the day it is for, how many players it adds,
    and what became of it: `outcome` sent | blocked (a rule; `rule` names it) | refused (the route
    or ESPN) | failed. A sent one with the rule `unconfirmed` went to ESPN as the app stopped, and nobody
    heard whether it was taken. `audit_id` is the usr.roster_moves row of an ESPN write."""

    id = BigAutoField(primary_key=True)
    team_id = ForeignKeyField(Team, column_name="team_id", on_delete="CASCADE")
    user_id = ForeignKeyField(User, column_name="user_id", on_delete="CASCADE")
    checkin_id = ForeignKeyField(AiCheckin, column_name="checkin_id", null=True, on_delete="SET NULL")
    decision_id = ForeignKeyField(AiDecision, column_name="decision_id", null=True, on_delete="SET NULL")
    proposal_id = ForeignKeyField(AiProposal, column_name="proposal_id", null=True, on_delete="SET NULL")
    capability = TextField()
    kind = TextField()
    nba_date = DateField()
    adds = SmallIntegerField(default=0)
    outcome = TextField()
    rule = TextField(null=True)
    message = TextField()
    audit_id = IntegerField(null=True)
    created_at = DateTimeField(default=_now)

    class Meta:
        table_name = "autopilot_actions"
        schema = "usr"


class AiSettings(BaseModel):
    """The user's AI features, for the whole account (services/dime/ai_settings.py): `memory` and
    `draft_rooms`. No row reads as both on."""

    user_id = ForeignKeyField(User, column_name="user_id", primary_key=True, on_delete="CASCADE")
    memory = BooleanField(default=True)
    draft_rooms = BooleanField(default=True)
    created_at = DateTimeField(default=_now)
    updated_at = DateTimeField(default=_now)

    class Meta:
        table_name = "ai_settings"
        schema = "usr"


class AutopilotEvent(BaseModel):
    """Something that came in about a player on a team Dime runs: `source` availability (a
    verdict change for a game not yet tipped: `verdict`, `previous_verdict`, `changed_at`) or
    news (`news_item_id`, no FK: see 0045). `summary` is the server's line about it. `state`
    pending until a check-in takes it (`checkin_id`), or dropped with the `reason`."""

    id = BigAutoField(primary_key=True)
    team_id = ForeignKeyField(Team, column_name="team_id", on_delete="CASCADE")
    user_id = ForeignKeyField(User, column_name="user_id", on_delete="CASCADE")
    source = TextField()
    player_id = IntegerField()                # nba.players.id
    nba_date = DateField()
    game_date = DateField(null=True)
    game_id = TextField(null=True)
    tip_at = DateTimeField(null=True)
    verdict = TextField(null=True)
    previous_verdict = TextField(null=True)
    changed_at = DateTimeField(null=True)
    news_item_id = BigIntegerField(null=True)
    news_kind = TextField(null=True)
    summary = TextField()
    received_at = DateTimeField(default=_now)
    state = TextField(default="pending")      # pending | taken | dropped
    reason = TextField(null=True)
    checkin_id = ForeignKeyField(AiCheckin, column_name="checkin_id", null=True, on_delete="SET NULL")
    taken_at = DateTimeField(null=True)

    class Meta:
        table_name = "autopilot_events"
        schema = "usr"


class AutopilotRoster(BaseModel):
    """One player (nba.players.id) on a team's roster as Dime last read it from ESPN (migration 0075;
    services/dime/events.py writes it). Dime's teams hear only the news and verdicts about players on the
    roster of one that listens (usr.dime_teams_of_players and usr.dime_teams_of_news, migration 0083)."""

    team_id = ForeignKeyField(Team, column_name="team_id", on_delete="CASCADE")
    player_id = IntegerField()
    read_at = DateTimeField(default=_now)

    class Meta:
        table_name = "autopilot_rosters"
        schema = "usr"
        primary_key = CompositeKey("team_id", "player_id")


class AiAsk(BaseModel):
    """Something the user asked Dime to do at `due_at` (migration 0055; services/dime/asks.py), saved
    from the chat `conversation_id`. `state` pending | started (it ran as the check-in `checkin_id`,
    of kind ask, whose state says how) | cancelled | missed | skipped | failed (with the `reason`).
    `move` is the one move it comes down to, when the user named it, and `approved_at` when they let
    Dime send that move itself (migration 0132; services/dime/ask_moves.py)."""

    id = BigAutoField(primary_key=True)
    user_id = ForeignKeyField(User, column_name="user_id", on_delete="CASCADE")
    team_id = ForeignKeyField(Team, column_name="team_id", on_delete="CASCADE")
    conversation_id = ForeignKeyField(AiConversation, column_name="conversation_id", null=True,
                                      on_delete="SET NULL")
    what = TextField()
    due_at = DateTimeField()
    state = TextField(default="pending")
    reason = TextField(null=True)
    checkin_id = ForeignKeyField(AiCheckin, column_name="checkin_id", null=True, on_delete="SET NULL")
    move = BinaryJSONField(null=True)
    approved_at = DateTimeField(null=True)
    created_at = DateTimeField(default=_now)
    updated_at = DateTimeField(default=_now)

    class Meta:
        table_name = "ai_asks"
        schema = "usr"
