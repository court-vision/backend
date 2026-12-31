"""
usr.cv_logins and usr.cv_tokens (migration 0082): signing in to cv, the terminal as a
program of its own. services/accounts/cv_sign_in.py is the one place that reads and writes them.
The iPhone app's keys are in usr.cv_tokens too (migrations 0120 and 0126, services/accounts/app_sign_in.py).
"""

from datetime import datetime, timezone

from peewee import AutoField, BooleanField, CharField, ForeignKeyField
from playhouse.postgres_ext import DateTimeTZField

from db.base import BaseModel
from cv_core.db.models.users import User


def _now() -> datetime:
    return datetime.now(timezone.utc)


class CvLogin(BaseModel):
    """A login on its way: asked for by a terminal, and not yet handed its token."""

    id = AutoField(primary_key=True)
    device_hash = CharField(max_length=64, unique=True)
    code = CharField(max_length=9, unique=True)
    name = CharField(max_length=60)
    status = CharField(max_length=8, default="pending")
    user = ForeignKeyField(User, null=True, on_delete="CASCADE")
    created_at = DateTimeTZField(default=_now)
    expires_at = DateTimeTZField()

    class Meta:
        table_name = "cv_logins"
        schema = "usr"


class CvToken(BaseModel):
    """A terminal or a phone that is signed in. The token itself is never stored, only its hash."""

    id = AutoField(primary_key=True)
    user = ForeignKeyField(User, on_delete="CASCADE")
    token_hash = CharField(max_length=64, unique=True)
    name = CharField(max_length=60)
    kind = CharField(max_length=8, default="terminal")   # terminal | app
    may_move = BooleanField(default=False)               # a phone's alone: whether it can change a team
    created_at = DateTimeTZField(default=_now)
    last_used_at = DateTimeTZField(default=_now)

    class Meta:
        table_name = "cv_tokens"
        schema = "usr"
