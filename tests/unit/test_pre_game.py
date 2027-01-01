"""
What is done on a team before a game day's first tip (services/moves/pre_game.py): when each automation runs, and one look's way
from what is due to the owner's alert and the day's row. The board, the writer, the database and the notification service
are stubs; the words of an alert are cv-core's to test. The queries: tests/integration/test_pre_game_integration.py.
"""

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone

import pytest

from core import locks
from cv_core.db.models.notifications import NotificationPreference, NotificationTeamPreference
from cv_core.db.models.teams import Team
from cv_core.errors import ProviderAuthError, ServiceUnavailableError
from cv_core.nba_calendar import EASTERN
from cv_core.notifications import NotificationResult
from schemas.daily_actions import DailyActionPlayer, DailyActionsAdd, DailyActionsRunData, DailyActionsRunResp
from schemas.lineup_editor import LineupEvaluationData, LineupEvaluationResp, LineupMoveResult, LineupUnfilled
from schemas.common import ApiStatus
from services.moves import automation_settings, pre_game
from services.moves.automation_settings import AutomationSettings
from services.moves.pre_game import DAILY_ACTIONS, LINEUP, Due, GameDay, due, windows

pytestmark = [pytest.mark.unit]

DAY, NEXT = date(2026, 12, 30), date(2027, 1, 1)


def et(day, hh, mm=0, ss=0):
    return EASTERN.localize(datetime(day.year, day.month, day.day, hh, mm, ss))


TIP = et(DAY, 19)
TODAY, LATER = GameDay(DAY, TIP), GameDay(NEXT, et(NEXT, 19, 30))
DAYS = [TODAY, LATER]


def on(daily=True, alerts=True, minutes=90, auto=False):
    return AutomationSettings(alerts=alerts, auto_lineup=auto, minutes_before=minutes, daily_actions="act" if daily else "off")


# ------------------------------- when each may run ------------------------------- #


def test_daily_actions_run_until_the_tip_and_the_lineup_from_its_minutes_to_15_before():
    w = windows(on(), TIP)
    assert (w[DAILY_ACTIONS].opens, w[DAILY_ACTIONS].closes) == (et(DAY, 16, 30), TIP)
    assert (w[LINEUP].opens, w[LINEUP].closes) == (et(DAY, 17, 30), et(DAY, 18, 45))


def test_a_lineup_opens_150_minutes_before_at_most_and_needs_15_minutes_to_exist():
    assert windows(on(minutes=240), TIP)[LINEUP].opens == et(DAY, 16, 30)
    assert windows(on(minutes=15), TIP)[LINEUP].opens == et(DAY, 18, 45)
    assert LINEUP not in windows(on(minutes=10), TIP)


def test_the_latest_a_lineup_can_open_leaves_a_look_five_minutes_to_come():
    assert [windows(on(minutes=m), TIP)[LINEUP].closes for m in (15, 18, 20, 21)] == [
        et(DAY, 18, 50), et(DAY, 18, 47), et(DAY, 18, 45), et(DAY, 18, 45)]
    # The timer's look comes a second late, or a minute, after a retry
    late = {(DAILY_ACTIONS, DAY)}
    assert due(on(minutes=15), et(DAY, 18, 45, 1), DAYS, late).run == due(on(minutes=15), et(DAY, 18, 46), DAYS, late).run == (LINEUP,)
    assert due(on(minutes=15), et(DAY, 18, 51), DAYS, late) == Due(next_at=et(NEXT, 17))


def test_only_what_is_on_has_a_window():
    assert set(windows(on(daily=False), TIP)) == {LINEUP}
    assert set(windows(on(alerts=False), TIP)) == {DAILY_ACTIONS}
    assert windows(on(False, False), TIP) == {}


def test_before_any_window_a_team_is_due_when_its_first_opens():
    assert due(on(), et(DAY, 9), DAYS, set()) == Due(next_at=et(DAY, 16, 30))


def test_at_a_window_what_opened_runs_and_the_other_waits_for_its_own():
    assert due(on(), et(DAY, 16, 30, 1), DAYS, set()) == Due(run=(DAILY_ACTIONS,), game_day=TODAY)
    assert due(on(), et(DAY, 16, 31), DAYS, {(DAILY_ACTIONS, DAY)}) == Due(next_at=et(DAY, 17, 30))


def test_when_both_are_due_daily_actions_go_first():
    assert due(on(minutes=150), et(DAY, 16, 30, 1), DAYS, set()).run == (DAILY_ACTIONS, LINEUP)


def test_one_that_failed_is_due_when_it_may_be_tried_again_or_when_the_other_is():
    now = et(DAY, 16, 31)
    held = {DAILY_ACTIONS: now + timedelta(minutes=15)}
    assert due(on(), now, DAYS, set(), held) == Due(next_at=et(DAY, 16, 46))
    assert due(on(minutes=145), now, DAYS, set(), held) == Due(next_at=et(DAY, 16, 35))
    assert due(on(minutes=145), et(DAY, 16, 35), DAYS, set(), held).run == (LINEUP,)
    assert due(on(), et(DAY, 16, 46), DAYS, set(), held).run == (DAILY_ACTIONS,)


def test_one_held_past_the_end_of_its_window_is_the_next_game_days():
    assert due(on(alerts=False), et(DAY, 18, 50), DAYS, set(), {DAILY_ACTIONS: et(DAY, 19, 5)}) == Due(next_at=et(NEXT, 17))


def test_a_day_that_is_done_or_over_looks_to_the_next_game_day():
    assert due(on(), et(DAY, 18), DAYS, {(DAILY_ACTIONS, DAY), (LINEUP, DAY)}) == Due(next_at=et(NEXT, 17))
    assert due(on(), et(DAY, 19, 5), DAYS, set()) == Due(next_at=et(NEXT, 17))        # nothing looked for hours: not late


def test_moves_nobody_was_told_of_are_due_after_the_window_too():
    now, made = et(DAY, 18, 46), {(LINEUP, DAY)}
    assert due(on(), now, DAYS, {(DAILY_ACTIONS, DAY)}, untold=made) == Due(run=(LINEUP,), late=(LINEUP,), game_day=TODAY)
    assert due(on(), now, DAYS, set(), untold=made) == Due(run=(DAILY_ACTIONS, LINEUP), late=(LINEUP,), game_day=TODAY)
    assert due(on(), et(DAY, 22), DAYS, set(), untold=made).run == (LINEUP,)
    assert due(on(), et(DAY, 22), DAYS, made, untold=made) == Due(next_at=et(NEXT, 17))        # told since
    # One that couldn't be told comes again in its time, whichever side of the window that is on
    for now, again in ((et(DAY, 18, 44), et(DAY, 18, 59)), (et(DAY, 22), et(DAY, 22, 15))):
        assert due(on(), now, DAYS, {(DAILY_ACTIONS, DAY)}, {LINEUP: again}, made) == Due(next_at=again)


def test_a_window_a_few_seconds_off_counts_as_open():
    assert due(on(), et(DAY, 16, 29, 58), DAYS, set()).run == (DAILY_ACTIONS,)


def test_nothing_on_or_no_game_to_come_is_due_never():
    assert due(on(False, False), et(DAY, 9), DAYS, set()) == Due() == due(on(), et(DAY, 9), [], set())


def test_eastern_times_hold_on_the_day_the_clocks_change():
    spring = date(2027, 3, 14)
    assert due(on(), et(spring, 9), [GameDay(spring, et(spring, 19))], set()).next_at == datetime(
        2027, 3, 14, 20, 30, tzinfo=timezone.utc)


# ------------------------------- a look ------------------------------- #

MOVES = [
    LineupMoveResult(player_id=1, name="Victor Wembanyama", from_slot_id=12, from_slot="BE", to_slot_id=11, to_slot="UT",
                     role="start", note="vs LAL · 7:30 PM"),
    LineupMoveResult(player_id=2, name="Idle Starter", from_slot_id=11, from_slot="UT", to_slot_id=12, to_slot="BE",
                     role="bench", note="no game today"),
]
UNFILLED = [LineupUnfilled(player_id=3, name="Third Man", slot="BE", reason="no_eligible_slot")]
IR_MOVE = LineupMoveResult(player_id=4, name="Hurt Man", from_slot_id=12, from_slot="BE", to_slot_id=13, to_slot="IR", role="shift")
ADD = DailyActionsAdd(player=DailyActionPlayer(player_id=5, name="Free Agent", team="SAS"), detail="vs LAL", verified=True)


def lineup(outcome, reason=None, moves=MOVES, **more):
    return LineupEvaluationData(outcome=outcome, reason=reason, moves=moves, unfilled=UNFILLED if moves else [], **more)


def actions(outcome, **more):
    return DailyActionsRunData(outcome=outcome, **more)


class World:
    """One team (24, user 11), its settings, the clock, and what the look asked for and left behind."""

    def __init__(self):
        self.now = et(DAY, 17, 30, 1)
        self.account = NotificationPreference(user=11, lineup_alerts_enabled=True, alert_minutes_before=90)
        self.own = None
        self.rows = {}              # (type, day) -> the row of usr.notification_log
        self.lineups, self.actions = [lineup("noop", moves=[])], [actions("noop")]
        self.asked = []             # what ran, in order
        self.sent_before = {}       # what ESPN took of a day that was never told
        self.unanswered = {}        # what was sent and never answered for: what its roster has of it, or how reading it fails
        self.alerts, self.answers = [], []
        self.points = []
        self.busy = False

    def row(self, log_type):
        got = self.rows[log_type, DAY]
        return got["status"], json.loads(got["data"]), got["error"]


@pytest.fixture
def world(monkeypatch):
    w = World()

    async def direct(op, fn, *args):
        return fn(*args)

    @asynccontextmanager
    async def held(namespace, key, *, wait_seconds):
        assert (namespace, key) == (locks.PRE_GAME, 24)
        if w.busy:
            raise locks.StillHeld("held")
        yield

    def switched_on(team_ids=None):
        rows = automation_settings.Rows({11: w.account} if w.account else {}, {(11, 24): w.own} if w.own else {})
        team = Team(team_id=24, user_id=11, league_info=json.dumps({"provider": "espn", "team_name": "Minomjep"}))
        s = rows.of(11, 24)
        return [(team, s)] if s.alerts or s.daily_actions == "act" else [], rows

    def settled(team_ids, days, statuses=pre_game.SETTLED):
        kinds = {"daily_actions": DAILY_ACTIONS, "lineup_alert": LINEUP, "auto_lineup": LINEUP}
        return {24: {(kinds[t], day) for (t, day), row in w.rows.items() if statuses is None or row["status"] in statuses}}

    def keep(user_id, team_id, log_type, day, status, data, error):
        assert (user_id, team_id) == (11, 24)
        w.rows[log_type, day] = {"status": status, "data": data, "error": error}

    def answer(queue):
        got = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(got, Exception):
            raise got
        return got

    async def evaluate(req):
        w.asked.append(("lineup", req.apply))
        assert (req.team_id, req.user_id, req.nba_date) == (24, 11, DAY)
        return LineupEvaluationResp(status=ApiStatus.SUCCESS, message="", data=answer(w.lineups))

    async def run(req):
        w.asked.append("daily_actions")
        assert (req.team_id, req.user_id, req.nba_date) == (24, 11, DAY)
        return DailyActionsRunResp(status=ApiStatus.SUCCESS, message="", data=answer(w.actions))

    async def settle_unanswered(team_id, day, source, load):
        assert (team_id, day) == (24, DAY) and load.args[1:] == (pre_game._load_team_for_job, 24, 11)
        made = {"auto": "lineup", "daily_actions": "actions"}[source]
        got = w.unanswered.get(made)
        if isinstance(got, Exception):
            raise got
        if got is not None:
            w.sent_before[made] = w.unanswered.pop(made)

    async def alert(user_id, key, about):
        assert user_id == 11
        w.alerts.append((key, about))
        return w.answers.pop(0) if w.answers else NotificationResult(True)

    for outcome in ("ok", "refused", "failed"):
        monkeypatch.setattr(pre_game.RUN, outcome, lambda *why, _o=outcome, **about: w.points.append((_o, about["automation"], *why)))
    monkeypatch.setattr(pre_game, "run_db", direct)
    monkeypatch.setattr(pre_game.locks, "held", held)
    monkeypatch.setattr(pre_game, "_now", lambda: w.now.astimezone(timezone.utc))
    monkeypatch.setattr(pre_game, "_switched_on", switched_on)
    monkeypatch.setattr(pre_game, "_game_days", lambda now: DAYS)
    monkeypatch.setattr(pre_game, "_settled", settled)
    monkeypatch.setattr(pre_game, "_made", lambda team_ids, day: {24: {
        ({"lineup": LINEUP, "actions": DAILY_ACTIONS}[made], day) for made in w.sent_before | w.unanswered}})
    monkeypatch.setattr(pre_game, "_keep_row", keep)
    monkeypatch.setattr(pre_game, "_lineup_sent", lambda team_id, day: w.sent_before.get("lineup"))
    monkeypatch.setattr(pre_game, "_actions_sent", lambda team_id, day: w.sent_before.get("actions"))
    monkeypatch.setattr(pre_game, "_lineup_unanswered", lambda team_id, day: lineup("failed", reason="No answer came."))
    monkeypatch.setattr(pre_game.move_door, "settle_unanswered", settle_unanswered)
    monkeypatch.setattr(pre_game.LineupEditorService, "evaluate", staticmethod(evaluate))
    monkeypatch.setattr(pre_game.DailyActionsJob, "run", staticmethod(run))
    monkeypatch.setattr(pre_game.notifier_client, "alert", alert)
    return w


def look(world=None):
    return asyncio.run(pre_game.look(24))


# ---- what a look does and when the next one is ----


def test_a_look_before_its_time_runs_nothing(world):
    world.now = et(DAY, 12)
    got = look()
    assert (got.did, got.due_at) == ([], et(DAY, 17, 30)) and not world.asked and not world.rows


def test_a_team_with_nothing_on_is_not_looked_at_again(world):
    world.account = None
    assert look() == pre_game.Looked([], None)


def test_both_run_in_one_look_daily_actions_first_and_the_next_is_the_next_game_days(world):
    world.account.daily_actions_level = "act"
    got = look()
    assert world.asked == ["daily_actions", ("lineup", False)]
    assert got.did == ["daily_actions: noop", "lineup: noop"] and got.due_at == et(NEXT, 17)
    assert look().did == [] and len(world.asked) == 2       # made again, it does nothing twice


def test_a_failure_of_the_first_doesnt_keep_the_second_waiting(world):
    world.account.daily_actions_level = "act"
    world.actions = [actions("failed", reason="read_failed")]
    got = look()
    assert got.did == ["daily_actions: failed", "lineup: noop"]
    assert got.due_at == world.now + timedelta(minutes=15) and world.row("daily_actions")[0] == "failed"
    world.now, world.actions = world.now + timedelta(minutes=15), [actions("noop")]
    assert look().did == ["daily_actions: noop"] and world.row("daily_actions")[0] == "skipped"
    assert world.points == [("failed", DAILY_ACTIONS, "read_failed"), ("ok", LINEUP), ("ok", DAILY_ACTIONS)]


def test_a_team_another_process_has_is_looked_at_a_minute_later(world):
    world.busy = True
    assert look().due_at == world.now + timedelta(minutes=1) and not world.asked


def test_a_look_never_raises(world, monkeypatch):
    def broken(*args):
        raise RuntimeError("no database")
    monkeypatch.setattr(pre_game, "_game_days", broken)
    assert look().due_at == world.now + timedelta(minutes=5)


# ---- the lineup ----


def test_a_plan_is_suggested_and_settles_the_day(world):
    world.lineups = [lineup("planned")]
    look()
    [(key, about)] = world.alerts
    assert key == f"lineup/24/{DAY}/planned" and about["kind"] == "lineup_alert" and about["team_id"] == 24
    assert "Victor Wembanyama" in about["body"] and "Third Man" in about["body"] and "7:00 PM" in about["body"]
    status, data, error = world.row("lineup_alert")
    assert (status, error) == ("sent", None) and set(data) == {"moves", "unfilled"} and data["moves"][0]["to_slot"] == "UT"


def test_a_plan_answered_while_writes_are_off_goes_as_auto_lineups_alert(world):
    world.account.auto_lineup_enabled, world.lineups = True, [lineup("planned")]
    look()
    assert world.asked == [("lineup", True)] and world.alerts[0][1]["kind"] == "auto_lineup"
    assert world.row("lineup_alert")[0] == "sent"


def test_a_suggestion_that_couldnt_be_sent_is_tried_again(world):
    world.lineups, world.answers = [lineup("planned")], [NotificationResult(False, error="503")]
    got = look()
    assert world.row("lineup_alert")[::2] == ("failed", "503") and got.due_at == world.now + timedelta(minutes=15)
    assert world.points == [("failed", LINEUP, "its owner couldn't be told")]
    world.now = got.due_at
    look()
    assert world.row("lineup_alert")[::2] == ("sent", None)
    assert [key for key, _ in world.alerts] == [f"lineup/24/{DAY}/planned"] * 2          # one alert, whichever try brings it


def test_a_lineup_that_was_set_settles_the_day_whether_or_not_its_owner_could_be_told(world):
    world.account.auto_lineup_enabled, world.lineups = True, [lineup("applied", verified=True)]
    world.answers = [NotificationResult(False, error="bounced")]
    got = look()
    assert world.alerts[0][1]["title"] == "Court Vision set your lineup for Minomjep: 2 move(s)"
    status, data, error = world.row("auto_lineup")
    assert (status, error, data["verified"]) == ("skipped", "bounced", True) and got.due_at == et(NEXT, 18)


def test_a_teams_own_setting_turns_auto_lineup_on(world):
    world.own = NotificationTeamPreference(user=11, team_id=24, auto_lineup_enabled=True)
    look()
    assert world.asked == [("lineup", True)]


def test_nothing_to_move_is_settled_quietly(world):
    look()
    assert world.row("lineup_alert") == ("skipped", {"reason": "nothing_actionable"}, None) and not world.alerts


def test_a_refusal_is_told_at_once_with_why(world):
    world.account.auto_lineup_enabled, world.lineups = True, [lineup("rejected", "Lineup is locked")]
    look()
    about = world.alerts[0][1]
    assert about["kind"] == "auto_lineup" and "Auto-lineup could not apply these moves: Lineup is locked" in about["body"]
    assert "credentials" not in about["body"] and world.row("lineup_alert")[1]["outcome"] == "rejected"
    assert world.points == [("refused", LINEUP, "ESPN said no")]


def test_an_ended_sign_in_is_told_in_its_own_words_and_one_that_sounds_like_it_with_a_hint(world):
    world.account.auto_lineup_enabled = True
    world.lineups = [lineup("rejected", "PROVIDER_AUTH_EXPIRED: Check espn_s2 and SWID in Account."), lineup("rejected", "Not authorized")]
    look()
    body = world.alerts[0][1]["body"]
    assert "moves: Check espn_s2 and SWID in Account." in body and "PROVIDER_AUTH" not in body and "may no longer accept" not in body
    assert world.points == [("refused", LINEUP, "sign-in expired")]
    world.rows.clear()
    look()
    assert "ESPN may no longer accept this league's credentials" in world.alerts[1][1]["body"]


@pytest.mark.parametrize("auto,kind,missing", [
    (True, "auto_lineup", "Auto-lineup couldn't set today's lineup"),
    (False, "lineup_alert", "There are no lineup suggestions for today")])
def test_a_sign_in_that_doesnt_open_the_board_is_told_at_once_without_a_plan(world, auto, kind, missing):
    world.account.auto_lineup_enabled = auto
    world.lineups = [ProviderAuthError("espn", "ESPN rejected this league's credentials — check espn_s2")]
    got = look()
    [(key, about)] = world.alerts
    assert key == f"lineup/24/{DAY}/rejected" and (about["kind"], about["team_id"]) == (kind, 24)
    assert about["title"] == "Court Vision couldn't read Minomjep's lineup"
    assert about["line"] == f"ESPN rejected this league's credentials — check espn_s2. {missing}."
    assert missing in about["body"] and "check espn_s2." in about["body"]
    assert not any(word in about["body"] for word in ("PROVIDER_AUTH", "Suggested", "(0)"))
    assert world.row("lineup_alert")[0] == "sent" and world.points == [("refused", LINEUP, "sign-in expired")]
    assert got.due_at == et(NEXT, 18)


def test_a_lineup_that_couldnt_be_sent_is_tried_until_its_time_is_over_and_told_on_the_last_try(world):
    world.account.auto_lineup_enabled, world.lineups = True, [lineup("failed", "The writer didn't answer")]
    tries = 0
    due_at = world.now
    while due_at < et(DAY, 19):
        world.now, tries = due_at, tries + 1
        due_at = look().due_at
        assert bool(world.alerts) == (tries == 5), tries
    # 5:30, 5:45, 6:00, 6:15 and 6:30 PM and a second; the next would be a second past 6:45
    assert tries == 5 and due_at == et(NEXT, 18)
    key, about = world.alerts[0]
    assert key == f"lineup/24/{DAY}/failed" and "could not apply these moves: The writer didn't answer" in about["body"]
    assert world.row("lineup_alert")[0] == "sent"
    assert world.points == [("failed", LINEUP, "ESPN or the writer didn't take it")] * 5       # its own words stay out of it


def test_a_board_that_couldnt_be_read_is_tried_again_and_never_suggests_nothing(world):
    world.lineups = [ServiceUnavailableError("ESPN_UNAVAILABLE", "ESPN didn't answer")]
    world.now = et(DAY, 18, 40)
    look()
    assert world.row("lineup_alert") == ("failed", {"moves": [], "unfilled": [], "outcome": "failed",
                                                    "reason": "ESPN_UNAVAILABLE"}, "ESPN_UNAVAILABLE")
    assert not world.alerts and world.points == [("failed", LINEUP, "ESPN_UNAVAILABLE")]


def test_a_team_that_cant_be_set_today_settles_with_why(world):
    world.account.auto_lineup_enabled, world.lineups = True, [lineup("skipped", "can_write:season_over")]
    look()
    assert world.row("lineup_alert")[::2] == ("skipped", "can_write:season_over") and not world.alerts


def test_suggestions_picked_off_are_not_worked_out(world):
    world.account.channels = {"lineup_alert": "off"}
    look()
    assert not world.asked and world.row("lineup_alert") == ("skipped", {"reason": "muted"}, None)


def test_a_teams_own_pick_beats_the_accounts(world):
    world.account.channels = {"lineup_alert": "off"}
    world.own = NotificationTeamPreference(user=11, team_id=24, channels={"lineup_alert": "push"})
    look()
    assert world.asked == [("lineup", False)]


def test_with_its_alert_off_auto_lineup_still_sets_the_lineup(world):
    world.account.auto_lineup_enabled, world.account.channels = True, {"lineup_alert": "off", "auto_lineup": "off"}
    world.lineups, world.answers = [lineup("applied")], [NotificationResult(True, muted=True)]
    look()
    assert world.asked == [("lineup", True)] and world.row("auto_lineup")[::2] == ("skipped", None)


def test_a_lineup_set_by_a_process_that_died_is_told_and_not_set_again(world):
    world.account.auto_lineup_enabled = True
    world.sent_before["lineup"] = lineup("applied", verified=False)
    look()
    assert not world.asked and world.alerts[0][0] == f"lineup/24/{DAY}/applied" and world.row("auto_lineup")[0] == "sent"


def test_a_lineup_set_right_before_its_window_closed_is_still_told(world):
    world.account.auto_lineup_enabled = True
    world.sent_before["lineup"], world.now = lineup("applied"), et(DAY, 18, 46)
    got = look()
    assert not world.asked and len(world.alerts) == 1 and got == pre_game.Looked(["lineup: applied"], et(NEXT, 18))
    look()
    assert len(world.alerts) == 1


def test_a_lineup_whose_answer_got_lost_is_told_once_espns_roster_shows_it(world):
    world.account.auto_lineup_enabled = True
    world.unanswered["lineup"] = lineup("applied", verified=True)
    assert look().did == ["lineup: applied"] and not world.asked and world.row("auto_lineup")[0] == "sent"
    look()
    assert [key for key, _ in world.alerts] == [f"lineup/24/{DAY}/applied"]


def test_nothing_is_made_of_a_lineup_without_an_answer_while_the_roster_cant_be_read(world):
    world.account.auto_lineup_enabled = True
    world.unanswered["lineup"], world.now = RuntimeError("ESPN is down"), et(DAY, 18, 40)
    assert look().due_at == et(DAY, 18, 55)                    # past the window's end, and still to be told
    assert not world.asked and not world.alerts and world.row("lineup_alert")[::2] == ("failed", "RuntimeError")
    world.now, world.unanswered["lineup"] = et(DAY, 18, 55), lineup("applied", verified=True)
    assert look().due_at == et(NEXT, 18) and not world.asked and len(world.alerts) == 1


def test_a_refused_sign_in_is_told_whatever_is_without_an_answer(world):
    world.account.auto_lineup_enabled = True
    world.unanswered["lineup"], world.lineups = ProviderAuthError("espn", "ESPN refused it"), [ProviderAuthError("espn", "ESPN refused it")]
    look()
    assert world.asked == [("lineup", True)] and len(world.alerts) == 1 and world.row("lineup_alert")[0] == "sent"


def test_a_lineup_that_espn_doesnt_show_after_the_window_is_told_and_not_tried_again(world):
    world.account.auto_lineup_enabled = True
    world.unanswered["lineup"], world.now = None, et(DAY, 18, 46)
    world.answers = [NotificationResult(False, error="unreachable")]
    assert look().due_at == et(DAY, 19, 1) and world.row("lineup_alert")[::2] == ("failed", "unreachable")
    world.now = et(DAY, 19, 1)
    assert look().due_at == et(NEXT, 18) and world.row("lineup_alert")[0] == "sent" and not world.asked
    assert "Auto-lineup could not apply these moves: No answer came." in world.alerts[-1][1]["body"]


# ---- daily actions ----


@pytest.fixture
def daily(world):
    world.account.lineup_alerts_enabled, world.account.daily_actions_level = False, "act"
    return world


def test_what_daily_actions_made_is_told_and_settles_the_day(daily):
    daily.actions, daily.answers = [actions("applied", ir_moves=[IR_MOVE], adds=[ADD], open_spots=1, held="Kept open")], [
        NotificationResult(False, error="bounced")]
    got = look()
    [(key, about)] = daily.alerts
    assert key == f"daily-actions/24/{DAY}" and about["kind"] == "daily_actions"
    assert "Moved Hurt Man to IR" in about["body"] and "Picked up Free Agent (SAS)" in about["body"]
    status, data, error = daily.row("daily_actions")
    assert (status, error, data["held"], data["open_spots"]) == ("skipped", "bounced", "Kept open", 1)
    assert data["adds"][0]["player"]["name"] == "Free Agent" and got.due_at == et(NEXT, 17)


def test_a_refusal_of_daily_actions_is_told(daily):
    daily.actions = [actions("rejected", reason="Roster is full")]
    look()
    assert len(daily.alerts) == 1 and daily.row("daily_actions")[0] == "sent"


@pytest.mark.parametrize("outcome,reason", [("noop", None), ("skipped", "at_ai")])
def test_nothing_made_settles_the_day_quietly(daily, outcome, reason):
    daily.actions = [actions(outcome, reason=reason)]
    look()
    assert not daily.alerts and daily.row("daily_actions")[::2] == ("skipped", reason)


def test_daily_actions_that_raised_are_tried_again(daily):
    daily.actions = [RuntimeError("boom"), actions("noop")]
    got = look()
    assert daily.row("daily_actions")[::2] == ("failed", "RuntimeError") and got.due_at == daily.now + timedelta(minutes=15)


def test_moves_made_by_a_process_that_died_are_told_with_the_rest(daily):
    daily.sent_before["actions"] = {"ir_moves": [IR_MOVE.model_dump()], "adds": []}
    daily.actions = [actions("applied", adds=[ADD])]
    look()
    body = daily.alerts[0][1]["body"]
    assert "Moved Hurt Man to IR" in body and "Picked up Free Agent" in body
    daily.rows.clear()
    daily.actions = [actions("noop")]
    look()
    assert "Moved Hurt Man to IR" in daily.alerts[1][1]["body"] and daily.row("daily_actions")[0] == "sent"


def test_moves_made_right_before_the_tip_are_still_told(daily):
    daily.sent_before["actions"], daily.now = {"ir_moves": [IR_MOVE.model_dump()], "adds": []}, et(DAY, 19, 1)
    daily.actions = [actions("skipped", reason="after_first_tip")]
    look()
    assert "Moved Hurt Man to IR" in daily.alerts[0][1]["body"] and daily.row("daily_actions")[0] == "sent"


def test_moves_whose_answer_got_lost_are_told_once_espns_roster_shows_them(daily):
    daily.unanswered["actions"], daily.now = RuntimeError("ESPN is down"), et(DAY, 18, 50)
    daily.actions = [actions("skipped", reason="after_first_tip")]
    assert look().due_at == et(DAY, 19, 5) and not daily.asked and not daily.alerts
    daily.unanswered["actions"], daily.now = {"ir_moves": [], "adds": [ADD.model_dump()]}, et(DAY, 19, 5)
    look()
    assert "Picked up Free Agent" in daily.alerts[0][1]["body"] and daily.row("daily_actions")[0] == "sent"
