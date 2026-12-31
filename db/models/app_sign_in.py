"""
usr.app_sign_ins (migration 0120): signing in to the iPhone app. services/accounts/app_sign_in.py is the one
place that reads and writes it. The keys it ends in are in usr.cv_tokens (db/models/cv_sign_in.py).
"""

from peewee import AutoField, CharField, ForeignKeyField
from playhouse.postgres_ext import DateTimeTZField

from cv_core.db.models.users import User
from db.base import BaseModel


class AppSignIn(BaseModel):
    """A sign-in somebody said yes to, whose code the app has not traded yet."""

    id = AutoField(primary_key=True)
    user = ForeignKeyField(User, on_delete="CASCADE")
    code_hash = CharField(max_length=64, unique=True)
    challenge = CharField(max_length=43)
    name = CharField(max_length=60)
    created_at = DateTimeTZField()
    expires_at = DateTimeTZField()

    class Meta:
        table_name = "app_sign_ins"
        schema = "usr"
