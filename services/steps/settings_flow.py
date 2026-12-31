"""
A user's settings as a step of a durable flow on Restate (Backboard row `restate-flows`): the Account
object, keyed by the user, since the account's own settings reach every team of the user's.

    Account desk, AI desk    api/v1/internal/notifications.py, services/dime/checkins.py `set_autopilot`
    backend  ->  Restate  Account/{user}/save    `put`
    flows    ->  backend  /flows/accounts/{user}/save      `save_step`: the rows, in one transaction
    flows:   Team/{team} has its time from the answer (`timed`)

What is due on a team rests on settings: when its lineup alert goes and its daily actions run
(services/moves/pre_game.py), and when Dime next checks in. So the save that changes one also has the team looked at, in
one flow, and nothing has to watch the tables for it. The account's own settings reach every team of the user's.

A save never fails because of the scheduler: when the flows don't answer, the step's write is made here (once
a command that may still run can't any more, `good_until`), and the teams are told as well as can be. A word
that is lost costs a day at most: the flows read every timer back from the rows each morning (services/steps/flow_timers.py).

A save is stored once. Each leaves its answer in usr.settings_saves in the transaction that stores it, under
the user and its `good_until`, a time taken to the microsecond for each request, so it says which save it is.
One whose answer was lost, run again by the flows or written here, finds that answer and gives it: what was
saved after it stays, and the times that follow are the ones it named.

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
    ACCOUNT_SAVE, TEAM_LOOK, Look, SaveSettings, SettingsAnswer, SettingsKind, SettingsRefusal, Timer,
)
from schemas.notifications import NotificationPreferenceReq, NotificationTeamPreferenceReq
from services.moves import automation_settings, pre_game
from services.clients import flows_client
from services.moves import levels

log = get_logger("settings_flow")

RECEIPTS_KEPT = timedelta(hours=1)      # long past the last moment a save's answer may still be asked for


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


# ------------------------------- a save (the backend -> Restate) ------------------------------- #


async def put(user_id: int, kind: SettingsKind, values: Mapping[str, Any], team_id: Optional[int] = None) -> None:
    """Store settings a route has checked. Raises the refusal when they can't be saved after all."""
    req = SaveSettings(kind=kind, team_id=team_id, values=dict(values), good_until=flows_client.good_until())
    got: Optional[SettingsAnswer] = None
    try:
        got = await flows_client.run(ACCOUNT_SAVE, user_id, req, step=lambda: save_step(user_id, req),
                                     idempotency_key=f"settings-{user_id}-{uuid.uuid4()}")
    except flows_client.FlowsUnavailable as exc:
        if exc.maybe_taken:
            await flows_client.wait_out(req.good_until)     # after this it can't write over what follows
    if got is None or got.outcome == "late":
        log.error("settings_saved_directly", user_id=user_id, kind=kind, team_id=team_id,
                  outcome=got.outcome if got is not None else None)
        got = await run_db("settings.save", write, user_id, req)
        await _tell(got.timed)
    if got.error is not None:
        raise AppError(got.error.error_code, got.error.message, status_code=got.error.status_code,
                       api_status=api_status_for(got.error.status_code), log_level="info")


async def _tell(timed: list[Timer]) -> None:
    """Have the teams looked at: the flow that would have told them didn't run."""
    now = _now()
    for timer in timed:
        if _aware(timer.due_at) > now:
            continue            # a time it holds already, or finds in the rows
        await flows_client.send(TEAM_LOOK, timer.key, Look(why="settings were saved"),
                                idempotency_key=f"look-team-{timer.key}-{uuid.uuid4()}")


async def team_added(user_id: int, team_id: int) -> None:
    """A team was added: it takes its account's settings, so it is looked at when they have anything on that is
    due before a tip. Never raises."""
    try:
        if await run_db("settings.before_tip_on", pre_game.on_team, team_id):
            await flows_client.send(TEAM_LOOK, team_id, Look(why="it was added"), idempotency_key=f"team-added-{team_id}")
    except Exception:
        log.exception("team_added_not_told", team_id=team_id)


# ------------------------------- the step (flows -> the backend) ------------------------------- #


async def save_step(user_id: int, req: SaveSettings) -> SettingsAnswer:
    try:
        return await run_db("settings.save_step", write, user_id, req, req.good_until)
    except flows_client.TooLate:
        return SettingsAnswer(outcome="late", timed=[])


def write(user_id: int, req: SaveSettings, good_until: Optional[datetime] = None) -> SettingsAnswer:
    """The save, in one transaction, or the answer it gave when it was stored before. Raises TooLate past
    `good_until`."""
    with db.atomic():
        # One save of the user's at a time, whichever way it came. Doesn't hold up a row that refers to them
        db.execute_sql("SELECT 1 FROM usr.users WHERE user_id = %s FOR NO KEY UPDATE", (user_id,))
        before = _receipt(user_id, req)
        if before is not None:      # stored in time, however late it is asked for again
            return before
        flows_client.in_time(good_until)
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


def _receipt(user_id: int, req: SaveSettings) -> Optional[SettingsAnswer]:
    """What this save answered when it was stored; None: it wasn't yet."""
    row = db.execute_sql("SELECT answer::text FROM usr.settings_saves WHERE user_id = %s AND good_until = %s",
                         (user_id, req.good_until)).fetchone()
    return SettingsAnswer.model_validate_json(row[0]) if row is not None else None


def _saved(user_id: int, req: SaveSettings, timed: list[Timer]) -> SettingsAnswer:
    """The answer of a save just stored, kept beside it."""
    answer = SettingsAnswer(outcome="saved", timed=timed)
    db.execute_sql("DELETE FROM usr.settings_saves WHERE user_id = %s AND saved_at < now() - %s", (user_id, RECEIPTS_KEPT))
    db.execute_sql("INSERT INTO usr.settings_saves (user_id, good_until, kind, answer) VALUES (%s, %s, %s, %s::jsonb)",
                   (user_id, req.good_until, req.kind, json.dumps(answer.model_dump(mode="json"))))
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


def _account(user_id: int, req: SaveSettings) -> list[Timer]:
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


def _team(user_id: int, team_id: int, req: SaveSettings) -> list[Timer]:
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


def _team_default(user_id: int, team_id: int, req: SaveSettings) -> list[Timer]:
    row, before = _own(user_id, team_id), _before_tip(user_id)
    if row is not None:
        row.delete_instance()
    return _changed(user_id, before)


def _dime(user_id: int, team_id: int, req: SaveSettings) -> list[Timer]:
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
