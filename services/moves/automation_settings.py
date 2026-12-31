"""
What a team's automations are set to, below AI: the one place that says a team's own setting beats its account's.

A user's settings are in two tables: the account's (usr.notification_preferences), and each team's own
(usr.notification_team_preferences), where a field that is empty follows the account. A user with no account row has
everything off, so only what a team of theirs has on its own runs. Whether Dime does an automation instead (AI) is
usr.autopilot's to say (services/moves/autonomy.py).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Optional

from cv_core.db.models.notifications import NotificationPreference, NotificationTeamPreference
from services.moves import autonomy

LATE_SCRATCH_LEVELS = (autonomy.OFF, autonomy.NOTIFY, autonomy.ACT)
DAILY_ACTIONS_LEVELS = (autonomy.OFF, autonomy.ACT)
DEFAULT_MINUTES_BEFORE = 90


@dataclass(frozen=True)
class AutomationSettings:
    alerts: bool = False                                # a lineup is planned for it each game day
    auto_lineup: bool = False                           # and is written to ESPN, not only suggested
    minutes_before: int = DEFAULT_MINUTES_BEFORE        # how long before the first tip
    late_scratch: str = autonomy.OFF                    # off, notify or act
    daily_actions: str = autonomy.OFF                   # off or act

    @property
    def before_tip(self) -> tuple:
        """What its times before a first tip rest on (services/moves/pre_game.py)."""
        return self.alerts, self.minutes_before, self.daily_actions


def of(account: Optional[Any], own: Optional[Any]) -> AutomationSettings:
    """A team's settings, from the account's row and the team's own (None: there is none)."""
    def pick(field: str, fallback: Any, known: Optional[tuple[str, ...]] = None) -> Any:
        for row in (own, account):
            value = getattr(row, field, None)
            if value is not None and (known is None or value in known):
                return value
        return fallback

    alerts = bool(pick("lineup_alerts_enabled", False))
    return AutomationSettings(
        alerts=alerts,
        auto_lineup=alerts and bool(pick("auto_lineup_enabled", False)),
        minutes_before=int(pick("alert_minutes_before", DEFAULT_MINUTES_BEFORE)),
        late_scratch=pick("late_scratch_level", autonomy.OFF, LATE_SCRATCH_LEVELS),
        daily_actions=pick("daily_actions_level", autonomy.OFF, DAILY_ACTIONS_LEVELS),
    )


@dataclass(frozen=True)
class Rows:
    """The settings of some users, as stored."""

    accounts: dict[int, NotificationPreference]
    teams: dict[tuple[int, int], NotificationTeamPreference]

    def of(self, user_id: int, team_id: int) -> AutomationSettings:
        return of(self.accounts.get(user_id), self.teams.get((user_id, team_id)))


def read(user_ids: Iterable[int]) -> Rows:
    """Blocking DB."""
    ids = sorted(set(user_ids))
    if not ids:
        return Rows({}, {})
    return Rows(
        accounts={int(row.user_id): row for row in
                  NotificationPreference.select().where(NotificationPreference.user.in_(ids))},
        teams={(int(row.user_id), int(row.team_id)): row for row in
               NotificationTeamPreference.select().where(NotificationTeamPreference.user.in_(ids))},
    )
