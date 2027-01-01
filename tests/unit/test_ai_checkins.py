"""
Dime's check-ins in shadow (the Dime autopilot plan, step 3): the schedule (which
check-ins a day owes, when each is due, missed or not counted), the look that
starts them, the brief each one opens with, the calls they log, and the
automations they read. The DB is stubbed here; the claims, the decisions and the
spend line run against the real schema in the integration tests.
"""

import asyncio
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from cv_core.errors import AppError, AuthorizationError, ConflictError, ServiceUnavailableError
from cv_core.nba_calendar import EASTERN
from core.settings import settings
from services.steps import ask_flow, checkin_flow, team_flow
from services.dime import (
    acting,
    agent,
    asks,
    checkin_graph_runs,
    checkins,
    conversations,
    decisions,
    events,
    proposals,
    spend,
    tools,
)
from services.moves import automations
from services.dime.checkin_board import CheckinBoardInput
from services.moves.scheduled_pickup_service import et_at

pytestmark = [pytest.mark.unit]

TUE = date(2026, 11, 10)
MON = date(2026, 11, 9)


def et(d, hh, mm=0):
    return EASTERN.localize(datetime.combine(d, time(hh, mm))).astimezone(timezone.utc)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def freed(monkeypatch):
    """The teams whose asks were told a check-in ended (services/steps/ask_flow.py), with that check-in."""
    told = []

    async def record(team_id, checkin_id):
        told.append((team_id, checkin_id))
    monkeypatch.setattr(ask_flow, "freed", record)
    return told


@pytest.fixture(autouse=True)
def looks(monkeypatch):
    """The teams whose Team object was told to look again (services/steps/team_flow.py), with the check-in."""
    told = []

    async def record(team_id, checkin_id):
        told.append((team_id, checkin_id))
    monkeypatch.setattr(team_flow, "freed", record)
    return told


# ------------------------------- the schedule ------------------------------- #


class TestSlots:
    def test_a_game_day_owes_last_night_s_follow_up_a_morning_and_pre_lock(self):
        slots = checkins.slots_for(TUE, time(19), time(19, 30), matchup_start=MON)
        assert [(s.kind, s.nba_date) for s in slots] == [("night", MON), ("morning", TUE), ("pre_lock", TUE)]
        night, morning, pre_lock = slots
        assert (night.due_at, night.closes_at) == (et(TUE, 6), et(TUE, 12))
        assert (morning.due_at, morning.closes_at) == (et(TUE, 9), et(TUE, 14))
        assert (pre_lock.due_at, pre_lock.closes_at) == (et(TUE, 18, 15), et(TUE, 18, 50))

    def test_a_matchup_s_first_day_is_the_weekly_check_in(self):
        kinds = [s.kind for s in checkins.slots_for(MON, time(19), None, matchup_start=MON)]
        assert kinds == ["weekly", "pre_lock"]

    def test_no_games_means_no_pre_lock_and_no_follow_up_the_next_morning(self):
        assert [s.kind for s in checkins.slots_for(TUE, None, None, matchup_start=MON)] == ["morning"]
        # Out of the season nothing is owed at all
        assert checkins.slots_for(TUE, None, None, matchup_start=None) == []

    def test_an_early_tip_closes_the_morning_before_pre_lock_opens(self):
        slots = {s.kind: s for s in checkins.slots_for(TUE, time(12), None, matchup_start=MON)}
        assert slots["morning"].closes_at == slots["pre_lock"].due_at == et(TUE, 11, 15)
        # A tip so early the morning would close before it opens: only pre-lock
        assert [s.kind for s in checkins.slots_for(TUE, time(9, 30), None, matchup_start=MON)] == ["pre_lock"]


class TestStanding:
    slot = checkins.Slot("morning", TUE, et(TUE, 9), et(TUE, 14))

    def test_due_inside_its_window_and_missed_past_it(self):
        since = et(TUE, 0)
        assert checkins.standing(self.slot, et(TUE, 8, 59), since) is None
        assert checkins.standing(self.slot, et(TUE, 9), since) == "due"
        assert checkins.standing(self.slot, et(TUE, 13, 59), since) == "due"
        assert checkins.standing(self.slot, et(TUE, 14), since) == "missed"

    def test_a_window_that_closed_before_the_switch_was_on_is_never_missed(self):
        assert checkins.standing(self.slot, et(TUE, 15), active_since=et(TUE, 14, 30)) is None
        # Switched on mid-window: still due
        assert checkins.standing(self.slot, et(TUE, 12), active_since=et(TUE, 11)) == "due"


class TestClock:
    def test_the_fantasy_day_turns_at_three_in_the_morning_eastern(self):
        assert checkins.fantasy_day(et(TUE, 2, 59)) == MON
        assert checkins.fantasy_day(et(TUE, 3)) == TUE

    def test_a_manual_run_is_picked_by_the_clock_against_the_first_tip(self):
        tip = time(19)
        assert checkins.default_kind(et(TUE, 10), TUE, tip, MON) == "morning"
        assert checkins.default_kind(et(MON, 10), MON, tip, MON) == "weekly"
        assert checkins.default_kind(et(TUE, 17, 30), TUE, tip, MON) == "pre_lock"
        assert checkins.default_kind(et(TUE, 20), TUE, tip, MON) == "night"
        assert checkins.default_kind(et(TUE, 20), TUE, None, MON) == "morning"

    def test_the_night_follow_up_is_about_the_day_before(self):
        assert checkins.day_of("night", TUE) == MON
        assert checkins.day_of("pre_lock", TUE) == TUE


class TestBrief:
    def test_it_names_the_team_the_day_and_the_shadow_rules(self):
        text = checkins.brief("morning", TUE, 23, manual=False)
        assert text.startswith("[Morning check-in for team_id 23, about Tuesday 2026-11-10.")
        assert "It started on its schedule." in text
        assert "nothing you do reaches ESPN" in text and "log_decision" in text and "holds included" in text
        assert "the board" in text

    def test_each_kind_has_its_own_steps(self):
        assert "The user asked for it from the AI desk." in checkins.brief("pre_lock", TUE, 23, manual=True)
        assert "get_league" in checkins.brief("weekly", MON, 23, manual=False)
        night = checkins.brief("night", MON, 23, manual=False)
        assert "`decisions`" in night and "`night`" in night and "Monday 2026-11-09" in night
        assert "left unjudged" in night
        assert "propose_lineup" in checkins.brief("pre_lock", TUE, 23, manual=False)

    def test_every_kind_says_how_far_to_read_after_its_steps(self):
        for kind in checkins._STEPS:
            text = checkins.brief(kind, TUE, 23, manual=False)
            assert text.index(checkins._STEPS[kind]) < text.index(checkins._READING) < text.index("End with a short note")

    def test_every_kind_but_an_ask_opens_with_its_board(self):
        def ask(kind, day, taken=()):
            name, given = checkins.board_call(kind, 23, day, taken)
            assert name == "get_checkin_board"
            CheckinBoardInput.model_validate(given)
            return given
        assert ask("morning", TUE) == ask("pre_lock", TUE) == {"team_id": 23}
        # The night looks back on its own day, the week's first morning on last night and all of last week's calls
        assert ask("night", MON) == {"team_id": 23, "night": "2026-11-09", "calls_since": "2026-11-09"}
        assert ask("weekly", MON) == {"team_id": 23, "night": "2026-11-08", "calls_since": "2026-11-02"}
        # The morning does too when the night's own follow-up was skipped
        _, given = checkins.board_call("morning", 23, TUE, follow_up=True)
        assert given == {"team_id": 23, "night": "2026-11-09", "calls_since": "2026-11-09"}
        # A card for whoever its events name, once each and no more than a board has
        named = [SimpleNamespace(player_id=pid) for pid in (7, 9, 7, *range(20, 40))]
        assert ask("event", TUE, named)["players"] == [7, 9, *range(20, 28)]

    def test_it_says_what_it_is_asked_about_what_it_missed_and_whose_follow_up_it_does(self):
        text = checkins.brief("pre_lock", TUE, 23, manual=False, events=["- one"], passed_over=["- two"],
                              questions=["- Start Wemby over Embiid (+8.1)"])
        parts = ["What came in since", "- one", "raised nothing new to decide", "- two", "questions, not advice",
                 "- Start Wemby over Embiid (+8.1)", checkins._STEPS["pre_lock"]]
        assert [text.index(p) for p in parts] == sorted(text.index(p) for p in parts)
        morning = checkins.brief("morning", TUE, 23, manual=False, follow_up=True)
        assert "about Monday 2026-11-09 was left for you" in morning
        assert morning.index(checkins._STEPS["night"]) < morning.index(checkins._STEPS["morning"])

    def test_the_title_says_the_kind_and_the_day(self):
        assert checkins.title_of("night", MON) == "Night follow-up · Mon Nov 9"
        assert checkins.title_of("weekly", MON) == "Weekly check-in · Mon Nov 9"


# ------------------------------- a look ------------------------------- #


@pytest.fixture
def tick(monkeypatch):
    """run_due over stubbed rows: a switched-on team (23, user 42) on a Tuesday with games."""
    monkeypatch.setattr(settings, "ai_enabled", True)
    monkeypatch.setattr(settings, "autopilot_enabled", True)
    monkeypatch.setattr(settings, "ai_agent_user_ids", [42])
    monkeypatch.setattr(settings, "autopilot_checkins_per_day", 6)
    # Switched on Monday night, after Monday's own check-ins had closed
    state = SimpleNamespace(row=SimpleNamespace(team_id_id=23, user_id_id=42, active_since=et(MON, 23),
                                                paused_at=None, next_checkin_at=None, ai_rows=[], autopilot=False),
                            taken=set(), busy=False, ran=0, ran_scheduled_only=[], claims=[], started=[], swept=[],
                            start_broken=False, running=None, nexts=[], next_game=None, look_broken=False, kicked=[],
                            cleared=[])

    async def live(team_id):
        return state.row if team_id == 23 else None

    async def tips(days):
        return {MON: time(19, 30), TUE: time(19)}

    async def taken(team_id, days):
        return state.taken

    async def busy(team_id):
        return state.busy

    async def ran_since(team_id, since, *, scheduled_only=False):
        state.ran_scheduled_only.append(scheduled_only)
        return state.ran

    async def claim(team_id, user_id, kind, nba_date, due_at, *, manual, now, state="running", reason=None):
        state_.claims.append((kind, nba_date, state, reason))
        return len(state_.claims)

    state_ = state

    async def sweep(team_id, before, now):
        return state.swept

    async def kick_events(row, now):
        state.kicked.append(row.team_id_id)
        return None

    async def start(team_id, user_id, kind, nba_date, due_at, *, manual, now):
        if state.start_broken:
            raise RuntimeError("the database hiccuped")
        # As the claim does: the slot is taken and the team runs it until its stale time
        state.started.append((team_id, kind, nba_date, manual))
        state.taken = state.taken | {(kind, nba_date)}
        state.running = SimpleNamespace(id=900 + len(state.started), stale_at=now + timedelta(minutes=16))
        return 900 + len(state.started)

    async def running(team_id):
        if state.look_broken:
            raise RuntimeError("the database hiccuped")
        return state.running

    async def set_next(team_id, at, waits_on=None):
        state.nexts.append((team_id, at, waits_on))

    async def clear_next(team_id, *, barred):
        state.nexts.append((team_id, None, None))
        state.cleared.append((team_id, barred))

    async def next_game_day(after):
        return state.next_game

    monkeypatch.setattr(checkins, "_live", live)
    monkeypatch.setattr(checkins, "_tips", tips)
    monkeypatch.setattr(checkins, "_taken", taken)
    monkeypatch.setattr(checkins, "_busy", busy)
    monkeypatch.setattr(checkins, "_ran_since", ran_since)
    monkeypatch.setattr(checkins, "_claim", claim)
    monkeypatch.setattr(checkins, "_sweep", sweep)
    monkeypatch.setattr(checkins, "_kick_events", kick_events)
    monkeypatch.setattr(checkins, "_start", start)
    monkeypatch.setattr(checkins, "running_on", running)
    monkeypatch.setattr(checkins, "_set_next", set_next)
    monkeypatch.setattr(checkins, "_clear_next", clear_next)
    monkeypatch.setattr(checkins, "_next_game_day", next_game_day)
    monkeypatch.setattr(checkins.schedule_service, "get_current_matchup",
                        lambda d: {"start_date": MON, "end_date": MON + timedelta(days=6)})
    return state


class TestLook:
    def test_it_starts_one_check_in_at_a_time(self, tick):
        # 09:30: last night's follow-up and the morning are both due; the follow-up goes first
        out = run(checkins.run_due(23, et(TUE, 9, 30)))
        assert tick.started == [(23, "night", MON, False)]
        assert [(s.kind, s.nba_date) for s in out["started"]] == [("night", MON)]
        tick.taken = {("night", MON)}
        run(checkins.run_due(23, et(TUE, 9, 45)))
        assert tick.started[-1] == (23, "morning", TUE, False)

    def test_a_running_check_in_holds_the_next_one_back(self, tick):
        tick.busy = True
        out = run(checkins.run_due(23, et(TUE, 9, 30)))
        assert tick.started == [] and out["started"] == []

    def test_a_closed_window_is_recorded_as_missed(self, tick):
        tick.taken = {("night", MON)}
        out = run(checkins.run_due(23, et(TUE, 14, 30)))
        assert ("morning", TUE, "missed", "window_closed") in tick.claims and out["missed"] == 1
        assert tick.started == []

    def test_the_day_s_cap_skips_rather_than_runs(self, tick):
        tick.ran = settings.autopilot_checkins_per_day
        out = run(checkins.run_due(23, et(TUE, 9, 30)))
        assert tick.started == [] and out["skipped"] >= 1
        assert ("night", MON, "skipped", "daily_cap") in tick.claims

    def test_with_nothing_due_the_team_s_waiting_events_get_their_turn(self, tick):
        # Its check-in died with its process, so nothing kicked the events that came in while it ran
        tick.taken = {("night", MON), ("morning", TUE)}
        run(checkins.run_due(23, et(TUE, 10)))
        assert tick.kicked == [23] and tick.started == []

    def test_each_look_of_a_team_that_listens_reads_its_roster_again(self, tick, monkeypatch):
        """The roster that says what the team hears (usr.autopilot_rosters) follows a move made on ESPN itself
        at the team's next look; a team that doesn't listen isn't read."""
        from services.dime import events
        refreshed = []

        async def refresh_roster(team_id, user_id):
            # After the check-in that is due: it never waits on ESPN
            refreshed.append((team_id, user_id, len(tick.started)))

        monkeypatch.setattr(events, "refresh_roster", refresh_roster)
        tick.row.ai_rows = ["lineup"]
        run(checkins.run_due(23, et(TUE, 9, 30)))
        assert refreshed == []
        tick.row.ai_rows, tick.started = ["late_scratch"], []
        run(checkins.run_due(23, et(TUE, 9, 45)))
        assert refreshed == [(23, 42, 1)]
        # Off, nothing is read: the rosters are dropped while the switches are off
        monkeypatch.setattr(settings, "autopilot_enabled", False)
        run(checkins.run_due(23, et(TUE, 9, 50)))
        assert len(refreshed) == 1

    def test_the_day_s_cap_counts_scheduled_runs_only(self, tick):
        # Runs from the desk never use up a scheduled slot: the look asks for scheduled ones alone
        run(checkins.run_due(23, et(TUE, 9, 30)))
        assert tick.ran_scheduled_only == [True]

    def test_a_start_that_failed_is_tried_again_a_minute_on(self, tick):
        tick.start_broken = True
        out = run(checkins.run_due(23, et(TUE, 9, 30)))
        assert out["started"] == [] and tick.nexts == [(23, et(TUE, 9, 31), None)]

    def test_yesterday_s_check_ins_no_look_reached_are_still_recorded_as_missed(self, tick):
        # The flows were down from Monday morning to past the rollover: Monday's weekly and
        # pre-lock are recorded missed at Tuesday's first look, and Tuesday's follow-up still runs
        tick.row.active_since = et(MON, 0)
        out = run(checkins.run_due(23, et(TUE, 9, 30)))
        assert ("weekly", MON, "missed", "window_closed") in tick.claims
        assert ("pre_lock", MON, "missed", "window_closed") in tick.claims
        assert out["missed"] == 2 and tick.started == [(23, "night", MON, False)]

    def test_switched_on_after_the_window_closed_is_not_missed(self, tick):
        tick.row.active_since = et(TUE, 15)
        tick.taken = set()
        out = run(checkins.run_due(23, et(TUE, 15, 15)))
        assert out["missed"] == 0 and tick.claims == []


class TestNextLook:
    """When a team's schedule is next looked at."""

    def upcoming(self, now):
        # Monday night's follow-up, Tuesday's morning and pre-lock (7 PM tip), Wednesday's follow-up
        days = checkins.slots_for(TUE, time(19), time(19, 30), MON) + \
            checkins.slots_for(TUE + timedelta(days=1), None, time(19), MON)
        return sorted((s for s in days if s.closes_at > now), key=lambda s: s.due_at)

    def test_before_a_check_in_opens_its_opening(self):
        now = et(TUE, 7)
        taken = {("night", MON)}
        assert checkins.next_look(self.upcoming(now), taken, et(MON, 0), now, None) == (et(TUE, 9), False)

    def test_one_due_while_another_runs_waits_on_that_one_s_stale_time(self):
        now = et(TUE, 9)
        running = SimpleNamespace(id=7, stale_at=et(TUE, 9, 16))
        assert checkins.next_look(self.upcoming(now), {("night", MON)}, et(MON, 0), now, running) == \
            (et(TUE, 9, 16), True)

    def test_one_due_on_a_free_team_is_tried_again_in_a_minute(self):
        now = et(TUE, 9, 1)
        at, waits = checkins.next_look(self.upcoming(now), {("night", MON)}, et(MON, 0), now, None)
        assert (at, waits) == (now + timedelta(minutes=1), False)

    def test_check_ins_had_and_windows_closed_before_the_switch_are_passed_over(self):
        now = et(TUE, 10)
        taken = {("night", MON), ("morning", TUE)}
        assert checkins.next_look(self.upcoming(now), taken, et(MON, 0), now, None) == (et(TUE, 18, 15), False)
        # Switched on at 13:00 Tuesday: the morning (closing 14:00) still counts, the night follow-up doesn't
        assert checkins.next_look(self.upcoming(et(TUE, 13)), set(), et(TUE, 13), et(TUE, 13), None)[0] == \
            et(TUE, 13) + timedelta(minutes=1)

    def test_off_an_open_check_in_is_passed_over_for_the_next_opening(self):
        now = et(TUE, 9, 30)
        assert checkins.next_look(self.upcoming(now), {("night", MON)}, et(MON, 0), now, None, off=True) == \
            (et(TUE, 18, 15), False)

    def test_nothing_in_the_look_ahead_is_none(self):
        assert checkins.next_look([], set(), et(MON, 0), et(TUE, 9), None) == (None, False)


class TestTheNextLookWritten:
    def test_the_next_one_due_waits_on_the_one_just_started(self, tick):
        # 09:30: the follow-up starts; the morning, due too, waits on it (its stale time)
        run(checkins.run_due(23, et(TUE, 9, 30)))
        assert tick.started == [(23, "night", MON, False)]
        assert tick.nexts == [(23, et(TUE, 9, 46), 901)]

    def test_with_nothing_due_the_next_opening_is_written(self, tick):
        tick.taken = {("night", MON), ("morning", TUE)}
        run(checkins.run_due(23, et(TUE, 10)))
        assert tick.started == [] and tick.nexts == [(23, et(TUE, 18, 15), None)]

    def test_a_team_that_isn_t_run_any_more_gets_no_next_look(self, tick, monkeypatch):
        monkeypatch.setattr(settings, "ai_agent_user_ids", [])
        run(checkins.run_due(23, et(TUE, 9, 30)))
        run(checkins.run_due(31, et(TUE, 9, 30)))
        assert tick.started == [] and tick.nexts == [(23, None, None), (31, None, None)]
        # 23 is switched on but its account lost CV AI; 31 isn't live (paused, or not its owner's)
        assert tick.cleared == [(23, True), (31, False)]

    def test_off_on_the_server_nothing_starts_and_the_next_opening_is_written(self, tick, monkeypatch):
        monkeypatch.setattr(settings, "autopilot_enabled", False)
        out = run(checkins.run_due(23, et(TUE, 9, 30)))
        assert out["off"] is True and tick.started == [] and tick.nexts == [(23, et(TUE, 18, 15), None)]

    def test_past_the_look_ahead_it_waits_for_the_day_before_the_next_game(self, tick, monkeypatch):
        # The season over: no matchup, no games in the look-ahead
        monkeypatch.setattr(checkins.schedule_service, "get_current_matchup", lambda d: None)

        async def no_tips(days):
            return {}
        monkeypatch.setattr(checkins, "_tips", no_tips)
        tick.next_game = date(2027, 10, 20)
        run(checkins.run_due(23, et(TUE, 10)))
        assert tick.nexts == [(23, et(date(2027, 10, 19), 3), None)]
        tick.next_game, tick.nexts = None, []
        run(checkins.run_due(23, et(TUE, 10)))
        assert tick.nexts == [(23, None, None)]

    def test_a_look_that_can_t_be_written_fails(self, tick):
        # Without a next look the team would never be looked at again: the flow tries this one again
        tick.look_broken = True
        with pytest.raises(RuntimeError, match="hiccuped"):
            run(checkins.run_due(23, et(TUE, 9, 30)))
        assert tick.started == [(23, "night", MON, False)]


# ------------------------------- starting one ------------------------------- #


@pytest.fixture
def starting(monkeypatch):
    monkeypatch.setattr(settings, "autopilot_checkin_timeout_seconds", 60.0)
    state = SimpleNamespace(reservation=55, claim=7, cancelled=[], released=[], settled=[], claims=[],
                            created=[], launched=[], header_error=None, autopilot=None, holds=[], kept=[], keeps=True,
                            create_error=None, row=None, given_back=[], calls=[], ask=None, events=[], handed=[],
                            looked_up=[], seen=None, look=None, looks=[], read=tools.ToolOutcome('{"team_id": 23}', False),
                            reads=[], passed_over=[], follow_up=False)

    async def autopilot_row(team_id):
        return state.autopilot

    async def reserve(user_id):
        return state.reservation

    async def cancel(reservation_id):
        state.cancelled.append(reservation_id)

    async def claim(team_id, user_id, kind, nba_date, due_at, *, manual, now, state="running", reason=None):
        state_.claims.append((kind, state, reason, manual))
        state_.row = SimpleNamespace(id=7, team_id_id=team_id, user_id_id=user_id, kind=kind, nba_date=nba_date,
                                     manual=manual, conversation_id_id=None, runs=0)
        return state_.claim if state == "running" else None

    state_ = state

    async def create(user_id, team_id, *, kind="chat", title=None):
        if state.create_error:
            raise state.create_error
        state.created.append((user_id, team_id, kind, title))
        return SimpleNamespace(id=31)

    async def conv_claim(conversation_id, user_id, hold):
        state.holds.append(hold)
        return True

    async def release(conversation_id, *, unless_pending=False):
        state.released.append((conversation_id, unless_pending))

    async def keep(conversation_id, hold):
        state.kept.append((conversation_id, hold))
        return state.keeps

    async def attach(checkin_id, conversation_id):
        state.row.conversation_id_id = conversation_id

    async def give_back(checkin_id):
        state.given_back.append(checkin_id)

    async def events_of(checkin_id):
        return state.events

    async def looked_at(team_id, now):
        return state.seen

    async def read_board(name, raw, *, ctx=None, allowed=None):
        state.reads.append((name, raw, ctx.user_id, ctx.checkin_id))
        return state.read

    async def before(checkin_id, board, seen, news):
        state.looks.append((checkin_id, board.data, board.named, seen, news))
        if isinstance(state.look, BaseException):
            raise state.look
        return state.look

    async def passed_over(team_id, checkin_id):
        return state.passed_over

    async def follow_up_owed(team_id, nba_date):
        return state.follow_up

    async def ask_of(checkin_ids):
        return {i: state.ask for i in checkin_ids if state.ask is not None}

    async def settle_cut_off(checkin):
        state.looked_up.append((checkin.id, checkin.runs))

    async def calls_so_far(checkin_id):
        assert state.looked_up, "what became of the first run's moves is looked up before the second is told of them"
        return state.calls

    async def hand_over(checkin_id, reservation_id):
        """What the flow does with it: its step begins the check-in and runs it."""
        state.handed.append((checkin_id, reservation_id))
        state.row.runs += 1
        await checkins._go(state.row, reservation_id, retried=True)

    async def header(user_id, pinned, now=None, *, conversation_id=None):
        if state.header_error:
            raise state.header_error
        return f"[header {pinned} {conversation_id}]"

    async def settle(checkin_id, st, reason, turn_id, cost, now, *, run=0):
        state.settled.append((checkin_id, st, reason, turn_id, cost))

    async def fake_run(turn, header_line, checkin_id, team_id, kind, *, retried):
        state.launched.append((turn, header_line, checkin_id))
        return "done"

    monkeypatch.setattr(spend, "reserve_autopilot", reserve)
    monkeypatch.setattr(spend, "cancel", cancel)
    monkeypatch.setattr(checkins, "_claim", claim)
    monkeypatch.setattr(conversations, "create", create)
    monkeypatch.setattr(conversations, "claim", conv_claim)
    monkeypatch.setattr(conversations, "release", release)
    monkeypatch.setattr(checkins, "_attach", attach)
    monkeypatch.setattr(agent, "header", header)
    monkeypatch.setattr(checkins, "_settle", settle)
    monkeypatch.setattr(checkins, "_run", fake_run)
    monkeypatch.setattr(checkins, "_autopilot_row", autopilot_row)
    monkeypatch.setattr(conversations, "keep", keep)
    monkeypatch.setattr(events, "release", give_back)
    monkeypatch.setattr(checkins, "_events_of", events_of)
    monkeypatch.setattr(acting, "settle_cut_off", settle_cut_off)
    monkeypatch.setattr(checkins, "_calls_so_far", calls_so_far)
    monkeypatch.setattr(asks, "_of_checkins", ask_of)
    monkeypatch.setattr(checkin_flow, "hand_over", hand_over)
    monkeypatch.setattr(checkin_graph_runs, "looked_at", looked_at)
    monkeypatch.setattr(checkin_graph_runs, "before", before)
    monkeypatch.setattr(checkins, "run_tool", read_board)
    monkeypatch.setattr(events, "passed_over", passed_over)
    monkeypatch.setattr(checkins, "_follow_up_owed", follow_up_owed)
    return state


def _start(manual=False, kind="morning"):
    return run(checkins._start(23, 42, kind, TUE, et(TUE, 9), manual=manual, now=et(TUE, 9, 5)))


class TestStart:
    def test_it_opens_a_check_in_conversation_with_the_check_in_s_tools_and_bounds(self, starting):
        assert _start() == 7
        assert starting.created == [(42, 23, "checkin", "Morning check-in · Tue Nov 10")]
        turn, header_line, checkin_id = starting.launched[0]
        assert (checkin_id, header_line) == (7, "[header 23 31]")
        assert turn.tools is agent.CHECKIN_RUN_TOOLS and turn.allowed == agent.CHECKIN_RUN_ALLOWED
        assert turn.opening == (("get_checkin_board", {"team_id": 23}),)
        assert turn.checkin_id == 7 and turn.reservation_id == 55 and turn.conversation_id == 31
        assert turn.limits == agent.Limits.checkin()
        assert turn.message.startswith("[Morning check-in for team_id 23")

    def test_acting_on_nothing_is_step_3_s_brief_and_rows_at_ai_say_so(self, starting):
        _start()
        shadow = starting.launched[0][0].message
        assert shadow == checkins.brief("morning", TUE, 23, manual=False)
        assert checkins._SHADOW in shadow and "What you do yourself" not in shadow
        # A row at AI is acted on from then: no server switch stands between
        starting.autopilot = SimpleNamespace(paused_at=None, ai_rows=["lineup"], autopilot=False)
        _start()
        acting = starting.launched[1][0].message
        assert "What you do yourself on this team: lineup (slot moves and pins). Those automations are at AI" in acting
        assert checkins._SHADOW not in acting and "what you sent, what you left for them" in acting
        # The autopilot switch: every row that offers AI
        starting.autopilot = SimpleNamespace(paused_at=None, ai_rows=[], autopilot=True)
        _start()
        assert "lineup (slot moves and pins), daily actions" in starting.launched[2][0].message
        # A paused team only reviews, whatever is at AI
        starting.autopilot = SimpleNamespace(paused_at=datetime(2025, 11, 10, tzinfo=timezone.utc), ai_rows=["lineup"],
                                             autopilot=True)
        _start()
        assert starting.launched[3][0].message == shadow

    def test_every_check_in_is_told_to_steer_an_automation_rather_than_work_around_it(self, starting):
        # Steering has no switch: the review step names the chips in every brief
        for kind in ("morning", "weekly"):
            assert "steer it rather than work around it" in checkins.brief(kind, TUE, 23, manual=False)
        assert "steer it: a pin, or an override at zero" in checkins.brief("event", TUE, 23, manual=False,
                                                                          events=["- X ruled out (player_id 1)"])

    def test_a_spent_budget_skips_a_scheduled_one_and_refuses_a_manual_one(self, starting):
        starting.reservation = None
        assert _start() is None
        assert starting.claims == [("morning", "skipped", "budget", False)] and starting.created == []
        with pytest.raises(ServiceUnavailableError) as err:
            _start(manual=True)
        assert err.value.error_code == "AI_AUTOPILOT_BUDGET_REACHED"

    def test_a_slot_another_tick_took_hands_the_reservation_back(self, starting):
        starting.claim = None
        assert _start() is None
        assert starting.cancelled == [55] and starting.created == []

    def test_a_failure_before_the_turn_settles_it_failed_and_frees_everything(self, starting):
        starting.header_error = RuntimeError("teams unavailable")
        assert _start() == 7
        assert starting.cancelled == [55] and starting.released == [(31, True)]
        assert starting.settled == [(7, "failed", "start_failed", None, 0)] and starting.launched == []

    def test_what_waits_for_the_team_hears_of_a_run_that_couldn_t_start(self, starting, freed, looks):
        starting.header_error = RuntimeError("teams unavailable")
        _start()
        assert freed == looks == [(23, 7)]

    def test_the_team_s_asks_hear_of_a_start_that_failed(self, starting, freed):
        starting.create_error = RuntimeError("no conversation")
        _start()
        assert freed == [(23, 7)] and starting.handed == []
        assert starting.settled == [(7, "failed", "start_failed", None, 0)] and starting.cancelled == [55]

    def test_the_team_is_looked_at_again_only_after_a_start_from_outside_its_look_failed(self, starting, looks):
        """A scheduled one starts inside the look at the team, which times the next itself: told as well,
        a team whose starts keep failing would be looked at again and again."""
        starting.create_error = RuntimeError("no conversation")
        _start()
        assert looks == []
        with pytest.raises(RuntimeError):
            _start(manual=True)
        assert looks == [(23, 7)]


def _row(**has):
    return SimpleNamespace(**{"id": 7, "team_id_id": 23, "user_id_id": 42, "kind": "morning", "nba_date": TUE,
                              "manual": False, "conversation_id_id": 31, "runs": 1} | has)


class TestTheStep:
    """A claimed check-in, begun once or again after a restart cut it off (`_go`; the lock and the count are
    the integration tests')."""

    @pytest.fixture(autouse=True)
    def open_window(self, monkeypatch):
        self.open = True

        async def still_open(row, now):
            return self.open
        monkeypatch.setattr(checkins, "_still_open", still_open)

    def _go(self, starting, reservation_id=55, **has):
        starting.row = _row(**has)
        return run(checkins._go(starting.row, reservation_id, retried=True)).outcome

    def test_the_first_run_uses_what_its_start_put_by(self, starting):
        starting.reservation = 56
        assert self._go(starting) == "done"
        turn = starting.launched[0][0]
        assert (turn.reservation_id, turn.conversation_id, turn.checkin_run) == (55, 31, 1) and starting.created == []
        assert "cut it off" not in turn.message
        # Its own claim on the conversation, not a second one's
        assert [c for c, _ in starting.kept] == [31]
        assert starting.looked_up == []         # nothing was sent before it

    def test_a_second_run_is_told_what_the_first_decided_and_pays_for_itself(self, starting):
        starting.reservation = 56
        starting.calls = ["- change: Start Herb Jones over Embiid (sent)", "- hold: No add today"]
        assert self._go(starting, runs=2) == "done"
        turn = starting.launched[0][0]
        assert (turn.reservation_id, turn.checkin_run) == (56, 2)
        assert turn.message.startswith("[Morning check-in for team_id 23")
        assert "a restart of the app cut it off" in turn.message
        assert "- change: Start Herb Jones over Embiid (sent)\n- hold: No add today" in turn.message

    def test_one_that_had_decided_nothing_does_all_of_it(self, starting):
        self._go(starting, runs=2)
        assert "You had logged no decision yet, so do all of it" in starting.launched[0][0].message

    def test_a_third_run_isn_t_begun(self, starting, freed, looks):
        assert self._go(starting, runs=3) == "failed"
        assert starting.settled == [(7, "failed", "cut_off", None, 0)] and starting.launched == []
        assert starting.looked_up == [(7, 3)]           # what the second run sent still counts as a move
        # Its conversation is given back, and what waited goes on. Not its events: they would only start another
        # check-in to die on. The first run's budget stays charged: what that one had spent, nobody knows
        assert (starting.cancelled, starting.given_back, starting.released) == ([], [], [(31, True)])
        assert freed == looks == [(23, 7)]

    def test_one_cut_off_whose_window_has_closed_since_isn_t_run_again(self, starting):
        self.open = False
        assert self._go(starting, runs=2) == "failed"
        assert starting.settled == [(7, "failed", "cut_off", None, 0)]
        assert starting.given_back == [7]               # the next check-in weighs what came in
        assert self._go(starting) == "done"             # the first run is what its start found due

    @pytest.mark.parametrize("kind, ask, title", [
        ("morning", None, checkins.title_of("morning", TUE)),
        ("ask", "Swap out Embiid if he sits", "You asked: Swap out Embiid if he sits")])
    def test_one_whose_conversation_the_user_is_using_gets_another(self, starting, kind, ask, title):
        starting.keeps = False
        if ask is not None:
            starting.ask = SimpleNamespace(what=ask, due_at=et(TUE, 18), created_at=et(MON, 20), move=None, approved_at=None)
        assert self._go(starting, kind=kind, runs=2, conversation_id_id=30) == "done"
        assert [c for c, _ in starting.kept] == [30] and starting.released == []
        assert starting.created == [(42, 23, conversations.CHECKIN, title)]
        assert starting.launched[0][0].conversation_id == starting.row.conversation_id_id == 31

    def test_a_second_run_the_budget_refuses_ends_there(self, starting):
        starting.reservation = None
        assert self._go(starting, runs=2) == "failed"
        assert starting.settled == [(7, "failed", "budget", None, 0)] and starting.cancelled == []

    def test_an_event_check_in_whose_events_are_gone_is_skipped(self, starting):
        assert self._go(starting, kind="event") == "skipped"
        assert starting.settled == [(7, "skipped", "no_events", None, 0)]

    def test_an_ask_runs_with_the_user_s_words_and_live_chips(self, starting):
        starting.ask = SimpleNamespace(what="Swap out Embiid if he sits", due_at=et(TUE, 18), created_at=et(MON, 20),
                                       move=None, approved_at=None)
        assert self._go(starting, kind="ask", manual=True, runs=2) == "done"
        turn = starting.launched[0][0]
        assert "Swap out Embiid if he sits" in turn.message and "cut it off" in turn.message
        assert turn.live_chips and turn.opening == () and turn.tools is agent.CHECKIN_TOOLS

    def test_one_claimed_for_an_ask_it_never_took_leaves_it_to_the_next(self, starting, freed):
        assert self._go(starting, kind="ask", manual=True) == "failed"
        assert starting.settled == [(7, "failed", "cut_off", None, 0)] and freed == [(23, 7)]


FORK = SimpleNamespace(asks="Start Wemby over Embiid", why="+8.1, 30% of the starter's night")
NEWS = SimpleNamespace(summary="Wemby cleared to play", player_id=1641705)


class TestQuiet:
    """A check-in between two mornings runs only when its board holds something Claude hasn't looked at."""

    @pytest.mark.parametrize("kind", ["pre_lock", "night", "event"])
    def test_with_nothing_new_it_is_skipped_without_a_turn(self, starting, freed, looks, kind):
        starting.seen, starting.look, starting.events = {"q"}, [], [NEWS]
        starting.row = _row(kind=kind, conversation_id_id=None)
        assert run(checkins._go(starting.row, 55, retried=True)).outcome == "skipped"
        assert starting.settled == [(7, "skipped", "nothing_new", None, 0)] and starting.launched == []
        assert starting.reads == [(*checkins.board_call(kind, 23, TUE, [NEWS]), 42, 7)]
        assert starting.looks == [(7, {"team_id": 23}, (1641705,), {"q"}, {1641705})]
        # Nothing was spent and no chat is left behind. It keeps its news: given back, that would start the next
        # check-in at once, for the same answer
        assert (starting.cancelled, starting.created, starting.released, starting.given_back) == ([55], [], [], [])
        assert freed == looks == [(23, 7)]

    def test_a_new_question_is_put_to_claude_with_the_board_that_raised_it(self, starting):
        starting.seen, starting.look, starting.passed_over = set(), [FORK, SimpleNamespace(asks="Read it", why="")], [NEWS]
        starting.row = _row(kind="pre_lock", conversation_id_id=None)
        assert run(checkins._go(starting.row, 55, retried=True)).outcome == "done"
        turn = starting.launched[0][0]
        assert turn.message == checkins.brief(
            "pre_lock", TUE, 23, manual=False, passed_over=["- Wemby cleared to play (player_id 1641705)"],
            questions=["- Start Wemby over Embiid (+8.1, 30% of the starter's night)", "- Read it"])
        assert turn.opened == {"get_checkin_board": starting.read} and turn.opening[0][0] == "get_checkin_board"
        assert starting.created == [(42, 23, "checkin", "Pre-lock check-in · Tue Nov 10")] and starting.cancelled == []

    @pytest.mark.parametrize("look,read,opened", [
        (None, tools.ToolOutcome('{"team_id": 23}', False), True),                  # Jev can't be asked
        (RuntimeError("down"), tools.ToolOutcome('{"team_id": 23}', False), True),
        ([], tools.ToolOutcome("ESPN is down", True), False),                       # its turn reads it again
    ])
    def test_whatever_the_look_can_t_tell_runs(self, starting, look, read, opened):
        starting.seen, starting.look, starting.read = set(), look, read
        starting.row = _row(kind="night")
        assert run(checkins._go(starting.row, 55, retried=True)).outcome == "done"
        assert bool(starting.launched[0][0].opened) == opened

    def test_the_news_of_the_ones_skipped_before_it_counts_too(self, starting):
        starting.seen, starting.look, starting.row = {"q"}, [], _row(kind="pre_lock")
        starting.passed_over = [NEWS]
        assert run(checkins._go(starting.row, 55, retried=True)).outcome == "skipped"
        assert starting.looks == [(7, {"team_id": 23}, (), {"q"}, {1641705})]       # its card isn't asked for again

    @pytest.mark.parametrize("about,ends", [(10, "skipped"), (11, "done")])
    def test_with_news_about_more_players_than_a_board_has_cards_for_it_runs(self, starting, about, ends):
        starting.seen, starting.look, starting.row = {"q"}, [], _row(kind="event")
        starting.events = [SimpleNamespace(**{**vars(NEWS), "player_id": i}) for i in range(about)]
        assert run(checkins._go(starting.row, 55, retried=True)).outcome == ends
        assert len(starting.reads) == (ends == "skipped")

    def test_a_look_that_takes_too_long_is_given_up_on(self, starting, monkeypatch):
        async def slow(checkin_id, board, seen, news):
            await asyncio.sleep(5)
        monkeypatch.setattr(checkin_graph_runs, "before", slow)
        monkeypatch.setattr(checkins, "_SCREEN_FOR", timedelta(milliseconds=20))
        starting.seen, starting.row = set(), _row(kind="night")
        assert run(checkins._go(starting.row, 55, retried=True)).outcome == "done"

    @pytest.mark.parametrize("has", [
        {"kind": "morning"}, {"kind": "weekly"}, {"kind": "pre_lock", "manual": True}, {"kind": "pre_lock", "runs": 2}])
    def test_the_morning_the_user_s_own_and_a_second_run_never_look(self, starting, monkeypatch, has):
        async def still_open(row, now):
            return True
        monkeypatch.setattr(checkins, "_still_open", still_open)
        starting.seen, starting.look, starting.row = set(), [], _row(**has)
        assert run(checkins._go(starting.row, 55, retried=True)).outcome == "done" and starting.reads == []

    def test_before_claude_s_first_look_of_the_day_nothing_is_read_for_it(self, starting):
        starting.look, starting.row = [], _row(kind="pre_lock")
        assert run(checkins._go(starting.row, 55, retried=True)).outcome == "done" and starting.reads == []

    def test_one_stopped_in_its_look_hands_back_its_budget_and_stays_for_the_next_run(self, starting):
        starting.seen, starting.look, starting.row = set(), asyncio.CancelledError(), _row(kind="pre_lock")
        with pytest.raises(asyncio.CancelledError):
            run(checkins._go(starting.row, 55, retried=True))
        assert starting.cancelled == [55] and starting.settled == []

    def test_one_that_may_be_skipped_has_no_chat_until_it_runs(self, starting):
        starting.seen, starting.look = set(), []
        assert _start(kind="pre_lock") == 7 and starting.created == []
        assert _start(kind="pre_lock", manual=True) == 7 and len(starting.created) == 1

    def test_the_morning_follows_up_on_a_night_that_was_skipped(self, starting):
        starting.follow_up = True
        _start()
        turn = starting.launched[0][0]
        assert turn.opening == (checkins.board_call("morning", 23, TUE, follow_up=True),)
        assert turn.message == checkins.brief("morning", TUE, 23, manual=False, follow_up=True)


def test_a_scheduled_one_is_run_again_only_while_its_window_is_open(monkeypatch):
    async def calendar(now, ahead=1):
        return checkins.Calendar(today=TUE, tips={TUE: time(19), MON: time(19)}, matchup_start=MON)
    monkeypatch.setattr(checkins, "calendar", calendar)

    def still(now, **has):
        return run(checkins._still_open(_row(**has), now))
    assert still(et(TUE, 9, 20)) and not still(et(TUE, 14))
    assert still(et(TUE, 9), kind="night", nba_date=MON) and not still(et(TUE, 12), kind="night", nba_date=MON)
    assert not still(et(TUE, 9), nba_date=MON)          # yesterday's
    # What the user or the news started has no window
    assert still(et(TUE, 23), manual=True) and still(et(TUE, 23), kind="event")


class TestRun:
    def _run(self, monkeypatch, result):
        settled = []

        async def settle(checkin_id, st, reason, turn_id, cost, now, *, run=0):
            assert run == 1
            settled.append((checkin_id, st, reason, turn_id, cost))

        async def run_turn(turn, emit, *, header_line):
            return result
        monkeypatch.setattr(checkins, "_settle", settle)
        monkeypatch.setattr(agent, "run_turn", run_turn)
        turn = SimpleNamespace(checkin_run=1, cost=0, decisions=2, proposals=[1], user_id=42)
        self.state = run(checkins._run(turn, "[h]", 7, 23, "morning"))
        return settled

    @pytest.mark.parametrize("waits", [0.0, 60.0])
    @pytest.mark.parametrize("retried", [True, False])
    def test_cut_off_it_stays_running_only_for_a_run_that_comes_next(self, monkeypatch, freed, retried, waits):
        settled, cancelled, given_back = [], [], []

        async def settle(checkin_id, st, reason, turn_id, cost, now, *, run=0):
            settled.append((st, reason))

        async def prefix_wait():
            return waits

        async def run_turn(turn, emit, *, header_line):
            await asyncio.sleep(60)

        async def cancel(reservation_id):
            cancelled.append(reservation_id)

        async def give_back(checkin_id):
            given_back.append(checkin_id)

        async def release(conversation_id):
            pass
        monkeypatch.setattr(checkins, "_settle", settle)
        monkeypatch.setattr(checkins, "_prefix_wait", prefix_wait)
        monkeypatch.setattr(agent, "run_turn", run_turn)
        monkeypatch.setattr(spend, "cancel", cancel)
        monkeypatch.setattr(events, "release", give_back)
        monkeypatch.setattr(conversations, "release", release)
        turn = SimpleNamespace(checkin_run=1, cost=0, decisions=0, proposals=[], user_id=42, asked=False,
                               reservation_id=55, conversation_id=31)

        async def go():
            task = asyncio.create_task(checkins._run(turn, "[h]", 7, 23, "morning", retried=retried))
            await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        run(go())
        if retried:
            assert settled == given_back == freed == []         # the next run finds it as it was
        else:
            assert settled == [("failed", "start_failed")] and given_back == [7] and freed == [(23, 7)]
        assert cancelled == ([55] if waits else [])             # a turn that began settles its own

    def test_a_finished_turn_settles_it_done_with_its_cost(self, monkeypatch, freed, looks):
        assert self._run(monkeypatch, agent.TurnResult(turn_id=80, outcome="ok", cost=41_000)) == \
            [(7, "done", None, 80, 41_000)]
        assert freed == looks == [(23, 7)]      # what fell due while it ran goes now: asks, a check-in

    def test_a_failed_turn_settles_it_failed_with_the_outcome(self, monkeypatch):
        assert self._run(monkeypatch, agent.TurnResult(turn_id=81, outcome="AI_TIMEOUT", cost=900_000)) == \
            [(7, "failed", "AI_TIMEOUT", 81, 900_000)]

    def test_the_graph_runs_beside_a_finished_one_and_can_t_hurt_it(self, monkeypatch, looks):
        teams = []

        async def beside(team_id, now):
            teams.append((team_id, list(looks)))
            raise RuntimeError("no such table")
        monkeypatch.setattr(checkin_graph_runs, "beside", beside)
        assert self._run(monkeypatch, agent.TurnResult(turn_id=80, outcome="ok", cost=41_000))[0][1] == "done"
        assert teams == [(23, [(23, 7)])]       # once everything that waits on the check-in has been told
        self._run(monkeypatch, agent.TurnResult(turn_id=81, outcome="AI_TIMEOUT", cost=900_000))
        assert len(teams) == 1


class TestStagger:
    """Check-ins started together wait for the first one's cached prefix instead of each writing it."""

    @pytest.fixture(autouse=True)
    def fifteen(self, monkeypatch):
        monkeypatch.setattr(settings, "autopilot_checkin_stagger_seconds", 15.0)

    def test_the_first_after_a_quiet_spell_starts_at_once(self):
        assert checkins._stagger(1_000.0) == 0.0

    def test_one_started_with_it_waits_the_stagger_past_the_leader(self):
        checkins._stagger(1_000.0)
        assert checkins._stagger(1_000.2) == pytest.approx(14.8)
        # Every follower waits for the same leader, so the waits never add up past the stagger
        assert checkins._stagger(1_001.0) == pytest.approx(14.0)

    def test_one_started_after_the_stagger_has_passed_starts_at_once(self):
        checkins._stagger(1_000.0)
        assert checkins._stagger(1_030.0) == 0.0
        # ...and is no new leader: the prefix the leader wrote is still cached
        assert checkins._stagger(1_030.5) == 0.0

    def test_a_start_past_the_quiet_spell_leads_again(self):
        checkins._stagger(1_000.0)
        assert checkins._stagger(1_000.0 + checkins._QUIET_S + 1) == 0.0
        assert checkins._stagger(1_000.0 + checkins._QUIET_S + 2) == pytest.approx(14.0)

    def test_zero_starts_every_check_in_at_once(self, monkeypatch):
        monkeypatch.setattr(settings, "autopilot_checkin_stagger_seconds", 0.0)
        assert checkins._stagger(1_000.0) == 0.0
        assert checkins._stagger(1_000.1) == 0.0

    def test_a_follower_sleeps_before_its_turn_and_logs_the_wait(self, monkeypatch):
        events = []

        async def sleep(seconds):
            events.append(("sleep", seconds))

        async def run_turn(turn, emit, *, header_line):
            events.append(("turn", header_line))
            return agent.TurnResult(turn_id=80, outcome="ok", cost=41_000)

        async def settle(*args, run=0):
            pass

        async def after(team_id, user_id):
            pass
        clock = iter([1_000.0, 1_003.0])
        monkeypatch.setattr(checkins, "monotonic", lambda: next(clock))
        monkeypatch.setattr(checkins.asyncio, "sleep", sleep)
        monkeypatch.setattr(agent, "run_turn", run_turn)
        monkeypatch.setattr(checkins, "_settle", settle)
        monkeypatch.setattr(checkins, "_after", after)
        logged = []
        monkeypatch.setattr(checkins, "get_logger",
                            lambda: SimpleNamespace(info=lambda event, **kw: logged.append((event, kw)),
                                                    exception=lambda *a, **k: None))
        turn = SimpleNamespace(checkin_run=1, cost=0, decisions=0, proposals=[], user_id=42)
        run(checkins._run(turn, "[a]", 7, 23, "morning"))
        run(checkins._run(turn, "[b]", 8, 24, "morning"))
        assert events == [("turn", "[a]"), ("sleep", 12.0), ("turn", "[b]")]
        assert [kw["waited_s"] for event, kw in logged if event == "ai_checkin"] == [0.0, 12.0]

    def test_one_cancelled_in_its_wait_hands_back_what_its_start_took(self, monkeypatch):
        from services.dime import events
        real_sleep = asyncio.sleep
        handed, settled, turns = [], [], []

        async def sleep(seconds):
            if seconds > 0:
                raise asyncio.CancelledError  # a shutdown, mid-wait
            await real_sleep(seconds)

        async def run_turn(turn, emit, *, header_line):
            turns.append(header_line)
            turn.asked = True

        async def cancel(reservation_id):
            handed.append(("reservation", reservation_id))

        async def release_events(checkin_id):
            handed.append(("events", checkin_id))

        async def release(conversation_id):
            handed.append(("conversation", conversation_id))

        async def settle(checkin_id, st, reason, turn_id, cost, now, *, run=0):
            settled.append((checkin_id, st, reason, turn_id, cost))

        async def after(team_id, user_id):
            pass
        clock = iter([1_000.0, 1_003.0])
        monkeypatch.setattr(checkins, "monotonic", lambda: next(clock))
        monkeypatch.setattr(checkins.asyncio, "sleep", sleep)
        monkeypatch.setattr(agent, "run_turn", run_turn)
        monkeypatch.setattr(spend, "cancel", cancel)
        monkeypatch.setattr(events, "release", release_events)
        monkeypatch.setattr(conversations, "release", release)
        monkeypatch.setattr(checkins, "_settle", settle)
        monkeypatch.setattr(checkins, "_after", after)
        leader, follower = (SimpleNamespace(checkin_run=1, cost=0, decisions=0, proposals=[], user_id=42,
                                            reservation_id=r, conversation_id=c, asked=False)
                            for r, c in ((55, 31), (56, 32)))
        run(checkins._run(leader, "[a]", 7, 23, "morning"))
        with pytest.raises(asyncio.CancelledError):
            run(checkins._run(follower, "[b]", 8, 24, "morning"))
        # The leader's turn ran (and settles its own); the follower's never did
        assert turns == ["[a]"]
        assert handed == [("reservation", 56), ("events", 8), ("conversation", 32)]
        assert settled[-1] == (8, "failed", "start_failed", None, 0)

    @pytest.mark.parametrize("asked, handed, reason", [(False, [("events", 7)], "start_failed"), (True, [], "crashed")])
    def test_one_cancelled_in_its_opening_reads_hands_its_events_back(self, monkeypatch, asked, handed, reason):
        """The turn settles its own spend and conversation. Once the model has been called it may have acted
        on the events, so they stay its own."""
        from services.dime import events
        given, settled = [], []

        async def run_turn(turn, emit, *, header_line):
            turn.asked = asked
            raise asyncio.CancelledError  # a shutdown, mid-turn

        async def release_events(checkin_id):
            given.append(("events", checkin_id))

        async def never(*args):
            raise AssertionError("the turn's own to settle")

        async def settle(checkin_id, st, reason, turn_id, cost, now, *, run=0):
            settled.append((checkin_id, st, reason))

        async def after(team_id, user_id):
            pass
        monkeypatch.setattr(agent, "run_turn", run_turn)
        monkeypatch.setattr(spend, "cancel", never)
        monkeypatch.setattr(conversations, "release", never)
        monkeypatch.setattr(events, "release", release_events)
        monkeypatch.setattr(checkins, "_settle", settle)
        monkeypatch.setattr(checkins, "_after", after)
        turn = SimpleNamespace(checkin_run=1, cost=0, decisions=0, proposals=[], user_id=42, reservation_id=56,
                               conversation_id=32, asked=False)
        with pytest.raises(asyncio.CancelledError):
            run(checkins._run(turn, "[b]", 7, 23, "event"))
        assert given == handed and settled == [(7, "failed", reason)]

    def test_one_cancelled_while_asking_who_leads_still_raises_its_cancel(self, monkeypatch):
        """A cancel during the shared leader's lookup (before any wait is known) is the cancel the
        caller sees, not an error from the log of what it waited."""
        from services.dime import events
        settled = []

        async def prefix_wait():
            raise asyncio.CancelledError  # a shutdown, while Redis is asked

        async def handed_back(*args):
            pass

        async def settle(checkin_id, st, reason, turn_id, cost, now, *, run=0):
            settled.append((checkin_id, st, reason))

        monkeypatch.setattr(checkins, "_prefix_wait", prefix_wait)
        monkeypatch.setattr(spend, "cancel", handed_back)
        monkeypatch.setattr(events, "release", handed_back)
        monkeypatch.setattr(conversations, "release", handed_back)
        monkeypatch.setattr(checkins, "_settle", settle)
        turn = SimpleNamespace(checkin_run=1, cost=0, decisions=0, proposals=[], user_id=42, reservation_id=56,
                               conversation_id=32, asked=False)
        with pytest.raises(asyncio.CancelledError):
            run(checkins._run(turn, "[b]", 8, 24, "morning"))
        assert settled == [(8, "failed", "start_failed")]

    def test_the_leader_is_every_workers_when_redis_is_there(self, monkeypatch, shared_redis):
        """Check-ins started in two worker processes wait on one leader, by the wall clock."""
        def no_local_clock():
            raise AssertionError("the process's own leader is not asked")

        monkeypatch.setattr(checkins, "monotonic", no_local_clock)
        clock = iter([1_000.0, 1_003.0, 1_000.0 + checkins._QUIET_S + 1])
        monkeypatch.setattr(checkins, "wall_clock", lambda: next(clock))
        assert run(checkins._prefix_wait()) == 0.0
        assert run(checkins._prefix_wait()) == pytest.approx(12.0)
        shared_redis.now += checkins._QUIET_S                     # the leader's mark expires
        assert run(checkins._prefix_wait()) == 0.0

    def test_with_redis_down_the_process_keeps_its_own_leader(self, monkeypatch, shared_redis):
        shared_redis.fail = True
        clock = iter([1_000.0, 1_003.0])
        monkeypatch.setattr(checkins, "monotonic", lambda: next(clock))
        assert run(checkins._prefix_wait()) == 0.0
        assert run(checkins._prefix_wait()) == pytest.approx(12.0)

    def test_zero_asks_no_one(self, monkeypatch, shared_redis):
        monkeypatch.setattr(settings, "autopilot_checkin_stagger_seconds", 0.0)
        assert run(checkins._prefix_wait()) == 0.0
        assert shared_redis.calls == 0

    def test_the_conversation_is_held_through_the_wait(self, starting):
        # The turn's deadline (60 s here), its longest wait for the prefix, and the margin
        _start()
        assert starting.holds == [timedelta(seconds=60 + 15 + 30)]


class TestRunNow:
    @pytest.fixture
    def now_stubs(self, tick, monkeypatch):
        async def owns(team_id, user_id):
            return team_id == 23 and user_id == 42

        async def get(checkin_id):
            return SimpleNamespace(id=checkin_id)
        monkeypatch.setattr(checkins, "_owns", owns)
        monkeypatch.setattr(checkins, "_get", get)
        return tick

    def test_it_runs_off_the_schedule_picked_by_the_clock(self, now_stubs):
        row = run(checkins.run_now(42, 23, now=et(TUE, 18)))
        assert row.id == 901 and now_stubs.started == [(23, "pre_lock", TUE, True)]
        run(checkins.run_now(42, 23, "night", now=et(TUE, 10)))
        assert now_stubs.started[-1] == (23, "night", MON, True)

    def test_a_check_in_whose_process_died_does_not_hold_the_team(self, now_stubs, freed, looks):
        now_stubs.swept = [5]
        assert run(checkins.run_now(42, 23, now=et(TUE, 10))).id == 901
        assert freed == looks == [(23, 5)]

    def test_refused_off_the_allowlist_while_one_runs_and_past_the_cap(self, now_stubs, monkeypatch):
        with pytest.raises(AppError) as err:
            run(checkins.run_now(42, 99, now=et(TUE, 10)))
        assert err.value.error_code == "TEAM_NOT_FOUND"
        now_stubs.busy = True
        with pytest.raises(ConflictError):
            run(checkins.run_now(42, 23, now=et(TUE, 10)))
        now_stubs.busy, now_stubs.ran = False, settings.autopilot_checkins_per_day
        with pytest.raises(AppError) as err:
            run(checkins.run_now(42, 23, now=et(TUE, 10)))
        assert err.value.error_code == "AI_CHECKIN_DAILY_LIMIT"
        monkeypatch.setattr(settings, "ai_agent_user_ids", [])
        with pytest.raises(AuthorizationError):
            run(checkins.run_now(42, 23, now=et(TUE, 10)))

    def test_a_run_from_the_desk_counts_every_check_in_toward_the_day_s_cap(self, now_stubs):
        run(checkins.run_now(42, 23, now=et(TUE, 10)))
        assert now_stubs.ran_scheduled_only == [False]

    def test_one_started_between_the_check_and_the_claim_is_refused_as_running(self, now_stubs, monkeypatch):
        async def lost(*args, **kwargs):
            return None
        monkeypatch.setattr(checkins, "_start", lost)
        with pytest.raises(ConflictError) as err:
            run(checkins.run_now(42, 23, now=et(TUE, 10)))
        assert err.value.error_code == "AI_CHECKIN_RUNNING"


class TestNextSlot:
    def test_the_next_one_still_open_today_or_tomorrow_s_first(self, monkeypatch):
        monkeypatch.setattr(checkins.schedule_service, "get_current_matchup",
                            lambda d: {"start_date": MON, "end_date": MON + timedelta(days=6)})
        cal = checkins.Calendar(today=TUE, tips={MON: time(19), TUE: time(19)}, matchup_start=MON)
        row = SimpleNamespace(paused_at=None, active_since=et(MON, 0))
        assert checkins.next_slot(cal, row, {("night", MON)}, et(TUE, 9, 30)).kind == "morning"
        assert checkins.next_slot(cal, row, {("night", MON), ("morning", TUE)}, et(TUE, 9, 30)).kind == "pre_lock"
        after = checkins.next_slot(cal, row, set(), et(TUE, 19))
        assert (after.kind, after.nba_date) == ("night", TUE)
        assert checkins.next_slot(cal, SimpleNamespace(paused_at=et(TUE, 1), active_since=et(MON, 0)), set(),
                                  et(TUE, 9)) is None


class TestTeamView:
    def test_the_switch_and_the_automations_table_with_lineup_from_the_preferences(self):
        prefs = SimpleNamespace(lineup_alerts_enabled=True, auto_lineup_enabled=True, alert_minutes_before=30)
        row = SimpleNamespace(paused_at=None, paused_by=None, paused_reason=None, active_since=et(MON, 0),
                              ai_rows=["daily_actions"], autopilot=False)
        view = checkins.team_view(23, row, None, prefs, None)
        assert view["on"] is True and view["autopilot"] is False and view["next"] is None
        assert {r["row"]: r["level"] for r in view["rows"]} == {
            "lineup": "act", "daily_actions": "ai", "lanes": "act", "late_scratch": "off", "checkins": "ai"}
        never = checkins.team_view(23, None, None, None, None)
        assert never["on"] is False and never["rows"][0]["level"] == "off"
        # No preferences saved: lineup is off, and every level is still the team's to pick
        assert all(o["available"] for o in never["rows"][0]["options"])


# ------------------------------- decisions ------------------------------- #


def _args(**kw):
    base = {"team_id": 23, "area": "lineup", "automation": "auto_lineup", "call": "hold",
            "summary": "Keep auto-lineup's fill", "reason": "Every starter plays tonight"}
    return decisions.LogDecisionInput(**{**base, **kw})


class TestLogDecisionInput:
    def test_a_change_to_the_lineup_or_the_roster_cites_its_proposal(self):
        with pytest.raises(ValidationError, match="propose_lineup or propose_move first"):
            _args(call="change")
        with pytest.raises(ValidationError, match="propose_lineup or propose_move first"):
            _args(area="adds_drops", automation="none", call="change")
        assert _args(call="change", proposal_id=5).proposal_id == 5
        # A lane change has no tool yet: its summary says it
        assert _args(area="streaming", automation="stream_lane", call="change").proposal_id is None

    def test_a_hold_cites_nothing_and_words_are_squeezed(self):
        with pytest.raises(ValidationError, match="only a change cites a proposal"):
            _args(proposal_id=5)
        assert _args(summary="  Keep   the  fill ").summary == "Keep the fill"
        with pytest.raises(ValidationError):
            _args(summary="ok")


@pytest.fixture
def logging_stubs(monkeypatch):
    state = SimpleNamespace(checkin=SimpleNamespace(id=7, state="running", team_id_id=23, conversation_id_id=31,
                                                    runs=None),
                            count=0, proposal=None, inserted=[])

    async def checkin(checkin_id, user_id):
        return state.checkin if checkin_id == 7 and user_id == 42 else None

    async def count(checkin_id):
        return state.count

    async def proposal(proposal_id, conversation_id):
        return state.proposal if conversation_id == 31 else None

    async def insert(**fields):
        state.inserted.append(fields)
        return SimpleNamespace(id=60, proposal_id_id=fields.get("proposal_id"), **{k: v for k, v in fields.items()
                                                                                  if k != "proposal_id"},
                               verdict=None)
    monkeypatch.setattr(decisions, "_checkin", checkin)
    monkeypatch.setattr(decisions, "_count", count)
    monkeypatch.setattr(decisions, "_proposal", proposal)
    monkeypatch.setattr(decisions, "_insert", insert)
    return state


class TestLogDecision:
    def test_it_logs_the_call_and_hands_the_desk_its_block(self, logging_stubs):
        out = run(decisions.log_decision(42, 7, _args()))
        assert out["logged"] is True and out["decision_id"] == 60 and out["move"] is None
        block = out[decisions.DECISION_KEY]
        assert block == {"decision_id": 60, "area": "lineup", "automation": "auto_lineup", "call": "hold",
                         "summary": "Keep auto-lineup's fill", "reason": "Every starter plays tonight",
                         "proposal_id": None, "verdict": None, "action": None}
        assert "action" not in out          # a hold commits nothing
        assert logging_stubs.inserted[0]["team_id"] == 23 and logging_stubs.inserted[0]["checkin_id"] == 7

    def test_the_tool_logs_for_the_run_its_turn_is(self, logging_stubs):
        logging_stubs.checkin.runs = 2

        def call(checkin_run):
            ctx = tools.ToolContext(user_id=42, conversation_id=31, checkin_id=7, checkin_run=checkin_run)
            return run(tools.run_tool("log_decision", _args().model_dump(exclude_none=True), ctx=ctx,
                                      allowed=agent.CHECKIN_RUN_ALLOWED))
        assert call(2).is_error is False and call(1).is_error is True and len(logging_stubs.inserted) == 1

    def test_only_a_running_check_in_on_its_own_team_logs(self, logging_stubs):
        with pytest.raises(AppError, match="Only a check-in logs decisions"):
            run(decisions.log_decision(42, None, _args()))
        with pytest.raises(AppError, match="team_id 23"):
            run(decisions.log_decision(42, 7, _args(team_id=24)))
        logging_stubs.count = decisions.PER_CHECKIN
        with pytest.raises(AppError, match="as many decisions"):
            run(decisions.log_decision(42, 7, _args()))
        logging_stubs.count, logging_stubs.checkin.runs = 0, 2
        with pytest.raises(AppError, match="no longer running"):        # a later run has taken it over
            run(decisions.log_decision(42, 7, _args(), run=1))
        logging_stubs.checkin.state = "done"
        with pytest.raises(AppError, match="no longer running"):
            run(decisions.log_decision(42, 7, _args()))
        assert logging_stubs.inserted == []

    def test_a_change_cites_a_proposal_made_in_this_check_in(self, logging_stubs):
        with pytest.raises(AppError, match="wasn't made in this check-in"):
            run(decisions.log_decision(42, 7, _args(call="change", proposal_id=5)))
        assert logging_stubs.inserted == []

    def test_a_proposal_for_another_of_the_user_s_teams_isn_t_cited(self, logging_stubs):
        logging_stubs.proposal = SimpleNamespace(id=5, team_id_id=24)
        with pytest.raises(AppError, match="for another team"):
            run(decisions.log_decision(42, 7, _args(area="adds_drops", automation="none", call="change",
                                                    proposal_id=5)))
        assert logging_stubs.inserted == []


class TestRefreshHistory:
    def test_decision_blocks_carry_the_verdict_as_it_stands(self, monkeypatch):
        row = SimpleNamespace(id=60, area="lineup", automation="auto_lineup", call="hold", summary="Keep it",
                              reason="All play", proposal_id_id=None, verdict="agree")

        async def of_conversation(conversation_id, user_id):
            return [row]

        async def actions_of(decision_ids):
            assert decision_ids == [60]
            return {60: {"outcome": "sent", "rule": None, "message": "Sent by Dime", "at": None}}
        monkeypatch.setattr(decisions, "_of_conversation", of_conversation)
        monkeypatch.setattr(decisions.acting, "actions_of", actions_of)
        part = {"kind": "block", "block": {"type": "decision", "id": "d1", "decision_id": 60, "verdict": None}}
        text = {"kind": "text", "text": "hi"}
        out = run(decisions.refresh_history([[text, part]], 31, 42))
        assert out[0][0] == text
        assert out[0][1]["block"]["verdict"] == "agree" and out[0][1]["block"]["id"] == "d1"
        assert out[0][1]["block"]["type"] == "decision"
        assert out[0][1]["block"]["action"]["outcome"] == "sent"      # what Dime did about it, as it stands

    def test_a_chat_without_decisions_reads_nothing(self, monkeypatch):
        async def boom(*a):
            raise AssertionError("no read")
        monkeypatch.setattr(decisions, "_of_conversation", boom)
        history = [[{"kind": "text", "text": "hi"}]]
        assert run(decisions.refresh_history(history, 31, 42)) is history


class TestVerdict:
    def test_only_agree_or_disagree(self):
        with pytest.raises(AppError):
            run(decisions.set_verdict(60, 42, "maybe"))


# ------------------------------- shadow proposals ------------------------------- #


class TestShadowProposals:
    def test_a_shadow_chip_says_it_was_logged_not_sent(self):
        words = proposals.summary_of("transaction", "Herb Jones", "Kris Dunn", TUE, shadow=True)
        assert words == "Add Herb Jones, drop Kris Dunn, today. Logged in shadow, not sent."
        moves = [{"name": "Herb Jones", "role": "start", "to_slot": "SF"}]
        assert proposals.lineup_summary(moves, TUE, today=False, shadow=True).endswith(
            "Tue 11/10. Logged in shadow, not sent.")

    def test_a_shadow_chip_is_never_stageable(self):
        row = SimpleNamespace(state="shadow", expires_at=et(TUE, 19))
        assert proposals.state_of(row, et(TUE, 20)) == "shadow"
        assert "can't be sent" in proposals._NOT_PENDING["shadow"]


# ------------------------------- the automations ------------------------------- #


def test_the_check_in_window_math_matches_et_at():
    # The slots are built from the same ET-to-UTC helper the scheduled pickups use
    assert et(TUE, 9) == et_at(TUE, time(9))
