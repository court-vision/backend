from datetime import datetime

from peewee import (
    AutoField,
    BigIntegerField,
    BooleanField,
    CharField,
    CompositeKey,
    DateField,
    DateTimeField,
    DecimalField,
    ForeignKeyField,
    IntegerField,
)
from playhouse.postgres_ext import BinaryJSONField

from db.base import BaseModel
from cv_core.db.models.leagues import League
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User


class DraftSession(BaseModel):
    """One draft-room session. The board itself is derived state and never stored;
    a session plus its picks is the complete record of a draft."""

    id = AutoField()
    user = ForeignKeyField(User, column_name="user_id", backref="draft_sessions")
    sport = CharField(max_length=8, default="nba")          # its league's; a room without one says its own (migration 0134)
    team = ForeignKeyField(Team, column_name="team_id", null=True, backref="draft_sessions")   # null for mock drafts
    league = ForeignKeyField(League, column_name="league_id", null=True, backref="draft_sessions")
    kind = CharField(max_length=16, default="manual")       # live | manual | mock | import
    status = CharField(max_length=16, default="active")     # active | completed | abandoned
    name = CharField(max_length=80, null=True)              # the user's own label
    espn_league_id = BigIntegerField(null=True)             # the ESPN draft this room follows (live: its league; mock: learned on INIT)
    draft_type = CharField(max_length=16, default="snake")  # snake | auction
    pick_order = BinaryJSONField(default=list)              # provider team ids in first-round order
    my_slot = IntegerField(null=True)                       # 1-based slot of the user's team
    rounds = IntegerField(null=True)
    keepers = BinaryJSONField(default=list)                 # pre-designated keepers [{player_id?, espn_player_id?, name, slot?}]
    punts = BinaryJSONField(default=list)                   # category keys this room concedes, e.g. ["ft_pct", "tov"]
    scoring_format = CharField(max_length=16, null=True)    # points | categories, for a room with no league to inherit one from
    started_at = DateTimeField(null=True)
    completed_at = DateTimeField(null=True)
    created_at = DateTimeField(default=datetime.utcnow)
    updated_at = DateTimeField(default=datetime.utcnow)

    class Meta:
        table_name = "draft_sessions"
        schema = "usr"

    def __repr__(self):
        return (
            f"<DraftSession(id={self.id}, user_id={self.user_id}, kind='{self.kind}', "
            f"status='{self.status}', draft_type='{self.draft_type}')>"
        )


class DraftPick(BaseModel):
    """One pick in a session. `player_id` may lag resolution (sync/import can see an
    ESPN id or name before the lookup of our own id lands), so the provider identity
    rides along."""

    id = AutoField()
    session = ForeignKeyField(DraftSession, column_name="session_id", backref="picks")
    overall_pick = IntegerField()
    round = IntegerField(null=True)                         # null for auction drafts
    slot = IntegerField(null=True)                          # drafting team's slot in pick_order
    player_id = IntegerField(null=True)                     # our id for him in the room's sport
    espn_player_id = IntegerField(null=True)
    espn_team_id = BigIntegerField(null=True)               # who ESPN says picked (an id from pick_order); null for a hand-entered pick
    player_name = CharField(max_length=255, null=True)
    by_me = BooleanField(default=False)
    source = CharField(max_length=16, default="manual")     # manual | espn_sync | import | keeper | mock
    bid = DecimalField(max_digits=7, decimal_places=2, null=True)   # auction (v2)
    created_at = DateTimeField(default=datetime.utcnow)

    class Meta:
        table_name = "draft_picks"
        schema = "usr"
        indexes = (
            (("session", "overall_pick"), True),
        )

    def __repr__(self):
        return (
            f"<DraftPick(id={self.id}, session_id={self.session_id}, "
            f"overall_pick={self.overall_pick}, player_name='{self.player_name}')>"
        )


class DraftRecap(BaseModel):
    """The recap of a finished room, as it was first graded (migration 0135): kept in the sports whose
    past prices nobody could work out again."""

    session = ForeignKeyField(DraftSession, column_name="session_id", backref="recaps")
    graded_as = CharField(max_length=64)                    # what was graded: picks, shape and scoring, as sha-256
    day = DateField()                                       # the day whose prices graded it
    recap = BinaryJSONField()
    created_at = DateTimeField(default=datetime.utcnow)

    class Meta:
        table_name = "draft_recaps"
        schema = "usr"
        primary_key = CompositeKey("session", "graded_as")


# One ACTIVE room per user per ESPN draft (migrations 0016 and 0134): the bijection the
# room relies on to know which ESPN draft it is linked to. Partial, so a
# finished room does not block next season's draft in the same league.
DraftSession.add_index(
    DraftSession.index(
        DraftSession.user,
        DraftSession.sport,
        DraftSession.espn_league_id,
        unique=True,
        where=(DraftSession.status == "active") & DraftSession.espn_league_id.is_null(False),
        name="draft_sessions_user_espn_league_active_uq",
    )
)


# One pick per resolved player per session: the race-settling backstop for the
# duplicate check in DraftService.add_pick (migration 0013). Partial on purpose —
# a pick recorded before its player reached our tables has no player_id and
# carries only a provider identity, which the service compares instead.
DraftPick.add_index(
    DraftPick.index(
        DraftPick.session,
        DraftPick.player_id,
        unique=True,
        where=DraftPick.player_id.is_null(False),
        name="draft_picks_session_player_uq",
    )
)
