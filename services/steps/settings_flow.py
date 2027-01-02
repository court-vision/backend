"""
A user's settings as a step of a durable flow on Restate (Backboard row `restate-flows`): the Account
object, keyed by the user, since the account's own settings reach every team of the user's.

    Account desk, AI desk    api/v1/internal/notifications.py, services/dime/checkins.py `set_autopilot`
    backend  ->  Restate  Account/{user}/take    `put`: Restate has it, so it will be stored
    flows    ->  backend  /flows/accounts/{user}/write     `write_step`: the rows, in one transaction
    flows:   Team/{team} has its time from the answer (`timed`)

What is due on a team rests on settings: when its lineup alert goes and its daily actions run
(services/moves/pre_game.py), and when Dime next checks in. So the save that changes one also has the team looked at, in
one flow, and nothing has to watch the tables for it. The account's own settings reach every team of the user's.

A save counts once Restate has it, and the Account object stores the user's saves in the order they came. A desk
works out its next save from what it reads, so settings have to be in force when `put` returns: with no answer from the flow
in time, the same step is run here, and the flow finds it done and has the teams looked at. Restate out of reach: nothing is saved.

A save is stored once. Each leaves its answer in usr.settings_saves in the transaction that stores it, under the user and
its `asked_at`, a time taken to the microsecond for each request, so it says which save it is. One that runs again
finds that answer and gives it: what was saved after it stays, and the teams to look at are the ones it named. One that
still isn't stored when its sender would have stored it here, while a later one is, stays out (`_left_behind`): the backend went down
with it, say, and its user saw an error and saved again. Whoever still waits for it hears so.

`save_step` takes a save as it was sent before, with a time it was good until. It goes with the command.

The kinds and what `values` holds for each: `account` and `team`, the fields of the request as they were
sent (a field left out stays as it is stored); `team_default`, nothing; `dime`, a levels.Change.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional

from cv_core.alert_channels import check_channels

from cv_core.errors import AppError, api_status_for
from cv_core.logging import get_logger
from db.base import db, run_db
from db.models.autopilot import Autopilot
from cv_core.db.models.notifications import NotificationPreference, NotificationTeamPreference
from cv_core.db.models.teams import Team
from cv_core.db.saved_teams import plays
from cv_core.sports import NBA
from schemas.flows import (
    ACCOUNT_TAKE, TEAM_LOOK, Look, SaveSettings, SettingsAnswer, SettingsKind, SettingsRefusal, TakeSettings, Timer,
)
from schemas.notifications import NotificationPreferenceReq, NotificationTeamPreferenceReq
from services.moves import automation_settings, pre_game
from services.clients import flows_client
from services.moves import levels

log = get_logger("settings_flow")

RECEIPTS_KEPT = timedelta(days=7)       # long past the last moment the flows may still bring a save that is stored already

type Save = TakeSettings | SaveSettings


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


# ------------------------------- a save (the backend -> Restate) ------------------------------- #


async def put(user_id: int, kind: SettingsKind, values: Mapping[str, Any], team_id: Optional[int] = None) -> None:
    """Store settings a route has checked: they are in force once this returns. Raises the refusal when they can't be saved
    after all, and FlowsUnavailable when Restate didn't take them."""
    req = TakeSettings(kind=kind, team_id=team_id, values=dict(values), asked_at=_now())
    got = (await flows_client.hand_over(ACCOUNT_TAKE, user_id, req, step=lambda: write_step(user_id, req),
                                        idempotency_key=f"settings-{user_id}-{uuid.uuid4()}")).answer
    if got is None:
        log.warning("settings_save_unanswered", user_id=user_id, kind=kind, team_id=team_id)
        got = await write_step(user_id, req)
    if got.error is not None:
        raise AppError(got.error.error_code, got.error.message, status_code=got.error.status_code,
                       api_status=api_status_for(got.error.status_code), log_level="info")


async def team_added(user_id: int, team_id: int) -> None:
    """A team was added: it takes its account's settings, so it is looked at when they have anything on that is
    due before a tip. Never raises."""
    try:
        if await run_db("settings.before_tip_on", pre_game.on_team, team_id):
            await flows_client.send(TEAM_LOOK, team_id, Look(why="it was added"), idempotency_key=f"team-added-{team_id}")
    except Exception:
        log.exception("team_added_not_told", team_id=team_id)


# ------------------------------- the step (flows -> the backend) ------------------------------- #


async def write_step(user_id: int, req: TakeSettings) -> SettingsAnswer:
    return await run_db("settings.write_step", write, user_id, req)


async def save_step(user_id: int, req: SaveSettings) -> SettingsAnswer:
    try:
        return await run_db("settings.save_step", write, user_id, req, req.good_until)
    except flows_client.TooLate:
        return SettingsAnswer(outcome="late", timed=[])


def write(user_id: int, req: Save, good_until: Optional[datetime] = None) -> SettingsAnswer:
    """The save, in one transaction, or the answer it gave when it was stored before. Raises TooLate past
    `good_until`."""
    with db.atomic():
        # One save of the user's at a time, whichever way it came. Doesn't hold up a row that refers to them
        db.execute_sql("SELECT 1 FROM usr.users WHERE user_id = %s FOR NO KEY UPDATE", (user_id,))
        before = _receipt(user_id, req)
        if before is not None:      # stored in time, however late it is asked for again
            return before
        flows_client.in_time(good_until)
        if isinstance(req, TakeSettings) and _left_behind(user_id, req):
            return SettingsAnswer(outcome="refused", timed=[], error=SettingsRefusal(
                status_code=409, error_code="SETTINGS_SAVED_SINCE",
                message="Your settings were saved again in the meantime, so this change was left out. Reload to see what is in force"))
        if req.kind == "account":
            return _saved(user_id, req, _account(user_id, req))
        team_id = req.team_id
        if team_id is None or not Team.select().where(Team.team_id == team_id, Team.user_id == user_id).exists():
            return SettingsAnswer(outcome="refused", timed=[], error=SettingsRefusal(
                status_code=404, error_code="TEAM_NOT_FOUND", message="Team not found"))
        if req.kind == "dime" and not Team.select().where(Team.team_id == team_id, plays(NBA)).exists():
            return SettingsAnswer(outcome="refused", timed=[], error=SettingsRefusal(
                status_code=400, error_code="SPORT_NOT_SUPPORTED", message="Dime only runs basketball teams so far."))
        write_kind = {"team": _team, "team_default": _team_default, "dime": _dime}[req.kind]
        return _saved(user_id, req, write_kind(user_id, team_id, req))


def _which(req: Save) -> datetime:
    """Which of the user's saves it is. The column still has the name from when a save was good until a time."""
    return req.asked_at if isinstance(req, TakeSettings) else req.good_until


def _receipt(user_id: int, req: Save) -> Optional[SettingsAnswer]:
    """What this save answered when it was stored; None: it wasn't yet."""
    row = db.execute_sql("SELECT answer::text FROM usr.settings_saves WHERE user_id = %s AND good_until = %s",
                         (user_id, _which(req))).fetchone()
    return SettingsAnswer.model_validate_json(row[0]) if row is not None else None


def _left_behind(user_id: int, req: TakeSettings) -> bool:
    """Whether a later save is in force, which this one would undo. The order in the Account object sees to that, but not for a
    save that was stored here, past its turn. That takes ANSWER_SECONDS, so an earlier one is older by then. Two that are younger
    were sent at once, and came in the other order."""
    return req.asked_at < _now() - timedelta(seconds=flows_client.ANSWER_SECONDS) and db.execute_sql(
        "SELECT 1 FROM usr.settings_saves WHERE user_id = %s AND good_until > %s LIMIT 1", (user_id, req.asked_at)).fetchone() is not None


def _saved(user_id: int, req: Save, timed: list[Timer]) -> SettingsAnswer:
    """The answer of a save just stored, kept beside it."""
    answer = SettingsAnswer(outcome="saved", timed=timed)
    db.execute_sql("DELETE FROM usr.settings_saves WHERE user_id = %s AND saved_at < now() - %s", (user_id, RECEIPTS_KEPT))
    db.execute_sql("INSERT INTO usr.settings_saves (user_id, good_until, kind, answer) VALUES (%s, %s, %s, %s::jsonb)",
                   (user_id, _which(req), req.kind, json.dumps(answer.model_dump(mode="json"))))
    return answer


# ---- what a time rests on -------------------------------------------------------------------------


def _before_tip(user_id: int) -> dict[int, tuple]:
    """What each of the user's teams' times before a first tip rest on."""
    rows = automation_settings.read([user_id])
    return {team_id: rows.of(user_id, team_id).before_tip
            for (team_id,) in Team.select(Team.team_id).where(Team.user_id == user_id).order_by(Team.team_id).tuples()}


def _changed(user_id: int, before: Mapping[int, tuple]) -> list[Timer]:
    """The teams whose times a save has changed, to be looked at now."""
    now = _now()
    return [Timer(object="Team", key=str(team_id), due_at=now) for team_id, times in _before_tip(user_id).items()
            if times != before.get(team_id)]


# ---- the writes -----------------------------------------------------------------------------------


def _stored(channels: Optional[dict]) -> Optional[dict]:
    """Picks as the `channels` column keeps them: in the table's order, and NULL for none (every
    alert goes by the next level)."""
    if channels is None:
        return None
    return check_channels(channels) or None


def _account(user_id: int, req: Save) -> list[Timer]:
    asked = NotificationPreferenceReq(**req.values)
    prefs = NotificationPreference.get_or_none(NotificationPreference.user == user_id)
    before = _before_tip(user_id)
    if prefs is not None:
        # Only the fields the caller sent are written, so a save of one setting (the channels
        # table's) leaves the rest as stored. A null level, delivery or channels keeps the stored
        # value too, as before; a null email clears the address.
        supplied = asked.model_dump(exclude_unset=True)
        for keep_on_null in ("late_scratch_level", "daily_actions_level", "delivery", "channels"):
            if keep_on_null in supplied and supplied[keep_on_null] is None:
                del supplied[keep_on_null]
        if "channels" in supplied:
            supplied["channels"] = _stored(supplied["channels"])
        for field, value in supplied.items():
            setattr(prefs, field, value)
        # Only those columns go in the UPDATE: a request that left `channels` out can't write
        # back the picks it loaded over ones another request saved in between
        if supplied:
            prefs.save(only=[*supplied, "updated_at"])
    else:
        prefs = NotificationPreference.create(
            user=user_id,
            lineup_alerts_enabled=asked.lineup_alerts_enabled,
            alert_minutes_before=asked.alert_minutes_before,
            auto_lineup_enabled=asked.auto_lineup_enabled,
            late_scratch_level=asked.late_scratch_level or "off",
            daily_actions_level=asked.daily_actions_level or "off",
            email=asked.email,
            # Left out: not picked yet, so the first device still sets Both
            delivery=asked.delivery,
            channels=_stored(asked.channels),
        )
    return _changed(user_id, before)


def _own(user_id: int, team_id: int) -> Optional[NotificationTeamPreference]:
    return NotificationTeamPreference.get_or_none((NotificationTeamPreference.user == user_id)
                                                  & (NotificationTeamPreference.team_id == team_id))


def _team(user_id: int, team_id: int, req: Save) -> list[Timer]:
    row, before = _own(user_id, team_id), _before_tip(user_id)
    # Only the fields the caller actually sent are written, as the request model promises: an
    # omitted field keeps whatever the override already held, while an explicit null clears it
    # back to the global preference.
    supplied = NotificationTeamPreferenceReq(**req.values).model_dump(exclude_unset=True)
    if "channels" in supplied:
        supplied["channels"] = _stored(supplied["channels"])
    if row is not None:
        for field, value in supplied.items():
            setattr(row, field, value)
        if supplied:  # only the columns sent, as on the account's row
            row.save(only=[*supplied, "updated_at"])
    else:
        NotificationTeamPreference.create(user=user_id, team_id=team_id, **supplied)
    return _changed(user_id, before)


def _team_default(user_id: int, team_id: int, req: Save) -> list[Timer]:
    row, before = _own(user_id, team_id), _before_tip(user_id)
    if row is not None:
        row.delete_instance()
    return _changed(user_id, before)


def _dime(user_id: int, team_id: int, req: Save) -> list[Timer]:
    before = _before_tip(user_id)
    after = levels.write(team_id, user_id, levels.Change(**req.values), _now())
    return _changed(user_id, before) or team_timer(after)       # one word for the team: a look does both parts


def team_timer(row: Autopilot) -> list[Timer]:
    """When Dime looks at the team next, as its row has it: now for a team just switched on (or that starts
    to listen), and now for one just paused, whose look clears its time."""
    if row.next_checkin_at is None:
        return []
    now = _now()
    due = now if row.paused_at is not None else max(_aware(row.next_checkin_at), now)
    return [Timer(object="Team", key=str(row.team_id_id), due_at=due)]
