"""
The user's asks (services/dime/asks.py; the Dime desk redesign, step 2): what Dime saves (an Eastern
wall time, the user's words), what the desk shows (the ask's own state, then its check-in's), the
brief its check-in opens with, and the start path that takes the ask and runs it with live chips.
The claims and the clock run against the real schema in the integration tests.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from core.settings import settings
from services.steps import checkin_flow
from services.dime import agent, asks, checkins, conversations, spend, tools
from tests.ai_events import as_said

pytestmark = [pytest.mark.unit]


def run(coro):
    return asyncio.run(coro)


class TestInput:
    def test_a_wall_time_is_eastern_and_an_offset_is_kept(self):
        naive = asks.ScheduleAskInput(team_id=1, at="2026-11-22T18:30", what="check him")
        assert naive.at.astimezone(timezone.utc) == datetime(2026, 11, 22, 23, 30, tzinfo=timezone.utc)
        offset = asks.ScheduleAskInput(team_id=1, at="2026-11-22T18:30:00-05:00", what="check him")
        assert offset.at.astimezone(timezone.utc) == datetime(2026, 11, 22, 23, 30, tzinfo=timezone.utc)

    def test_the_words_are_cleaned_and_bounded(self):
        assert asks.ScheduleAskInput(team_id=1, at="2026-11-22T18:30", what="  swap\n him \x00out ").what == "swap him out"
        with pytest.raises(ValidationError):
            asks.ScheduleAskInput(team_id=1, at="2026-11-22T18:30", what="x" * (asks.WHAT_MAX + 1))
        with pytest.raises(ValidationError):
            asks.ScheduleAskInput(team_id=1, at="2026-11-22T18:30", what="hi", extra=1)

    def test_eastern_words_read_as_the_user_does(self):
        assert asks.et_words(datetime(2026, 11, 22, 23, 30, tzinfo=timezone.utc)) == "Sun Nov 22, 6:30 PM"
        assert asks.et_words(datetime(2026, 11, 23, 15, 5, tzinfo=timezone.utc)) == "Mon Nov 23, 10:05 AM"


def _row(**kw):
    base = dict(id=4, team_id_id=22, user_id_id=42, what="Start Herb Jones if Embiid sits", state="pending",
                reason=None, conversation_id_id=31, checkin_id_id=None, move=None, approved_at=None,
                due_at=datetime(2026, 11, 22, 23, 30, tzinfo=timezone.utc),
                created_at=datetime(2026, 11, 22, 18, 0, tzinfo=timezone.utc))
    return SimpleNamespace(**{**base, **kw})


MOVE = {"kind": "transaction", "date": "2026-11-22", "moves": [],
        "add": {"espn_id": 6450, "nba_player_id": 202695, "name": "Kawhi Leonard", "team": "LAC"},
        "drop": {"espn_id": 4594268, "nba_player_id": 1630162, "name": "Anthony Edwards", "team": "MIN"}}
NAMED = "Add Kawhi Leonard, drop Anthony Edwards, for Sun 11/22"
CALL = "propose_move for day 6 (2026-11-22) with add 202695 (Kawhi Leonard) and drop 1630162 (Anthony Edwards)"


class TestViews:
    def test_the_desk_shows_the_ask_s_own_state_then_its_check_in_s(self):
        assert asks.state_of(_row(), None) == "pending"
        assert asks.state_of(_row(state="cancelled"), None) == "cancelled"
        started = _row(state="started", checkin_id_id=9)
        for state in ("running", "done", "failed"):
            assert asks.state_of(started, SimpleNamespace(state=state)) == state
        assert asks.state_of(started, None) == "done"

    def test_the_block_is_json_ready_and_opens_the_check_in_once_it_ran(self):
        view = asks.view(_row(state="started", checkin_id_id=9),
                         SimpleNamespace(id=9, state="done", conversation_id_id=77))
        block = asks.block_of(view)
        assert block["due_at"] == "2026-11-22T23:30:00+00:00"
        assert (block["state"], block["checkin_id"], block["conversation_id"]) == ("done", 9, 77)
        as_said("block", {"type": "ask", "id": "a1", **block})
        assert view["asked_in"] == 31 and view["move"] is None

    def test_a_named_move_shows_what_it_is_and_whether_dime_may_send_it(self):
        waits = asks.view(_row(move=MOVE, pilot=None))["move"]
        assert waits == {"summary": "Add Kawhi Leonard, drop Anthony Edwards, for Sun 11/22", "date": "2026-11-22",
                         "approved": False, "automatic": False}
        as_said("block", {"type": "ask", "id": "a1", **asks.block_of(asks.view(_row(move=MOVE)))})
        assert asks.view(_row(move=MOVE, approved_at=NOW))["move"]["approved"] is True
        # An automation at AI sends it as it is, so there is nothing to ask the user
        at_ai = SimpleNamespace(ai_rows=["daily_actions"], autopilot=False, paused_at=None)
        assert asks.view(_row(move=MOVE, pilot=at_ai))["move"]["automatic"] is True
        at_ai.paused_at = NOW
        assert asks.view(_row(move=MOVE, pilot=at_ai))["move"]["automatic"] is False

    def test_dime_is_told_every_time_with_its_zone(self):
        said = asks._for_model(asks.view(_row()))
        assert said["at_et"] == "Sun Nov 22, 6:30 PM ET" and "move" not in said


class TestBrief:
    def test_below_ai_every_change_is_a_chip_the_user_sends(self):
        text = checkins.ask_brief(22, "Start Herb Jones if Embiid sits", datetime(2026, 11, 22, 23, 30, tzinfo=timezone.utc),
                                  datetime(2026, 11, 22, 18, 0, tzinfo=timezone.utc), [])
        assert text.startswith("[The user's ask for team_id 22, due Sun Nov 22, 6:30 PM ET; they asked you for it "
                               "in a chat on Sun Nov 22, 1:00 PM ET.")
        assert "No automation is at AI on this team" in text and '"Start Herb Jones if Embiid sits"' in text
        assert checkins._SHADOW not in text

    def test_rows_at_ai_send_and_late_scratches_stay_with_event_check_ins(self):
        at = datetime(2026, 11, 22, 23, 30, tzinfo=timezone.utc)
        text = checkins.ask_brief(22, "Swap him", at, at, ["lineup", "late_scratch"])
        assert "What you do yourself on this team: lineup (slot moves and pins). Those automations are at AI" in text
        assert "late scratches" not in text
        only_late = checkins.ask_brief(22, "Swap him", at, at, ["late_scratch"])
        assert "No automation is at AI on this team" in only_late

    def test_a_move_the_user_approved_is_sent_or_held_and_never_weighed_again(self):
        text = self._named(approved=True)
        assert "you send nothing yourself but the move they approved, below: anything else you propose is a chip" in text
        assert f"- The user named the move and approved it: {NAMED}. You send it yourself" in text
        assert "don't weigh it again, and put no other in its place" in text and f"call {CALL}, and log it" in text
        assert "If it doesn't hold, or you can't tell, log a hold" in text
        assert "run your playbook's checks" not in text

    def test_a_named_move_without_the_approval_waits_for_the_user(self):
        text = self._named()
        assert "so you send nothing yourself: what you propose is a chip" in text and "approved it" not in text
        assert f"The user named the move: {NAMED}." in text
        assert "citing the chip, which waits for them: they haven't let you send it. If it doesn't" in text

    def test_an_automation_at_ai_sends_the_named_move_without_an_approval(self):
        text = self._named(["daily_actions"], automatic=True)
        assert "What you do yourself on this team: daily actions" in text and "haven't let you" not in text

    @staticmethod
    def _named(acting=(), **kw):
        at = datetime(2026, 11, 22, 23, 30, tzinfo=timezone.utc)
        return checkins.ask_brief(22, "Add Kawhi if he isn't out", at, at, list(acting), move=NAMED, call=CALL, **kw)


@pytest.fixture
def starting(monkeypatch):
    monkeypatch.setattr(settings, "autopilot_checkin_timeout_seconds", 60.0)
    state = SimpleNamespace(take=True, taken=[], dropped=[], cancelled=[], created=[], launched=[], events=[],
                            autopilot=None)

    async def reserve(user_id):
        return 55

    async def cancel(reservation_id):
        state.cancelled.append(reservation_id)

    async def claim(team_id, user_id, kind, nba_date, due_at, *, manual, now, state="running", reason=None):
        assert (kind, manual) == ("ask", True)
        state_.row = SimpleNamespace(id=7, team_id_id=team_id, user_id_id=user_id, kind=kind, nba_date=nba_date,
                                     manual=manual, conversation_id_id=31, runs=1)
        return 7

    state_ = state

    async def of_checkins(checkin_ids):
        return {7: _row()}

    async def keep(conversation_id, hold):
        return True

    async def hand_over(checkin_id, reservation_id):
        await checkins._go(state.row, reservation_id, retried=True)

    async def take(ask_id, checkin_id, now):
        state.taken.append((ask_id, checkin_id))
        return state.take

    async def drop(checkin_id):
        state.dropped.append(checkin_id)

    async def create(user_id, team_id, *, kind="chat", title=None):
        state.created.append((kind, title))
        return SimpleNamespace(id=31)

    async def conv_claim(conversation_id, user_id, hold):
        return True

    async def attach(checkin_id, conversation_id):
        pass

    async def header(user_id, pinned, now=None, *, conversation_id=None):
        return "[header]"

    async def autopilot_row(team_id):
        return state.autopilot

    async def events_take(team_id, checkin_id, now, row=None):
        state.events.append(checkin_id)
        return []

    async def fake_run(turn, header_line, checkin_id, team_id, kind, *, retried):
        state.launched.append((turn, kind))
        return "done"

    from services.dime import events
    monkeypatch.setattr(spend, "reserve_autopilot", reserve)
    monkeypatch.setattr(spend, "cancel", cancel)
    monkeypatch.setattr(checkins, "_claim", claim)
    monkeypatch.setattr(asks, "take", take)
    monkeypatch.setattr(checkins, "_drop", drop)
    monkeypatch.setattr(conversations, "create", create)
    monkeypatch.setattr(conversations, "claim", conv_claim)
    monkeypatch.setattr(checkins, "_attach", attach)
    monkeypatch.setattr(agent, "header", header)
    monkeypatch.setattr(checkins, "_autopilot_row", autopilot_row)
    monkeypatch.setattr(events, "take", events_take)
    monkeypatch.setattr(checkins, "_run", fake_run)
    monkeypatch.setattr(asks, "_of_checkins", of_checkins)
    monkeypatch.setattr(conversations, "keep", keep)
    monkeypatch.setattr(checkin_flow, "hand_over", hand_over)
    return state


def _start_ask():
    async def go():
        out = await checkins.start_ask(_row(), datetime(2026, 11, 22, 23, 31, tzinfo=timezone.utc))
        await asyncio.sleep(0)
        return out
    return run(go())


class TestStart:
    def test_it_takes_the_ask_and_runs_it_with_live_chips_and_no_events(self, starting):
        assert _start_ask() == 7
        assert starting.taken == [(4, 7)] and starting.events == []
        turn, kind = starting.launched[0]
        assert turn.opening == ()               # an ask reads what it needs itself
        assert kind == "ask" and turn.live_chips is True and turn.checkin_id == 7
        assert turn.tools is agent.CHECKIN_TOOLS and turn.limits == agent.Limits.checkin()
        assert turn.message.startswith("[The user's ask for team_id 22")
        assert starting.created == [("checkin", "You asked: Start Herb Jones if Embiid sits")]

    def test_an_ask_taken_first_stands_down_and_leaves_no_row(self, starting):
        starting.take = False
        assert _start_ask() is None
        assert starting.dropped == [7] and starting.cancelled == [55] and starting.launched == []


class TestShadow:
    def test_a_check_in_s_proposals_are_shadow_unless_it_runs_an_ask(self):
        assert tools.ToolContext(user_id=1, checkin_id=3).shadow is True
        assert tools.ToolContext(user_id=1, checkin_id=3, live_chips=True).shadow is False
        assert tools.ToolContext(user_id=1).shadow is False


NOW = datetime(2026, 11, 22, 23, 30, 1, tzinfo=timezone.utc)


@pytest.fixture
def team_asks(monkeypatch):
    """One team's asks as rows in memory: `run_team` over them, with the check-ins stubbed."""
    monkeypatch.setattr(settings, "ai_enabled", True)
    monkeypatch.setattr(settings, "autopilot_enabled", True)
    state = SimpleNamespace(rows=[], closed=[], ran=[], swept=[], busy=False, broken=set(), running=None)

    def ask(ask_id, due_at):
        row = SimpleNamespace(id=ask_id, team_id_id=21, user_id_id=42, due_at=due_at, state=asks.PENDING)
        state.rows.append(row)
        return row

    async def waiting_of(team_id):
        return sorted((r for r in state.rows if r.team_id_id == team_id and r.state == asks.PENDING),
                      key=lambda r: (r.due_at, r.id))

    async def close(ask_id, st, reason, now):
        state.closed.append((ask_id, st, reason))
        next(r for r in state.rows if r.id == ask_id).state = st
        return True

    async def run_one(row, now):
        if row.id in state.broken:
            raise RuntimeError("the database hiccuped")
        state.ran.append(row.id)
        if row.due_at < now - asks.GRACE:
            await close(row.id, asks.MISSED, None, now)
            return None
        if state.busy:
            return None
        row.state, state.busy = asks.STARTED, True
        return 700 + row.id

    async def get(ask_id, user_id=None):
        return next(r for r in state.rows if r.id == ask_id)

    async def sweep_team(team_id, now):
        state.swept.append(team_id)
        return []

    async def running_on(team_id):
        return state.running

    monkeypatch.setattr(asks, "waiting_of", waiting_of)
    monkeypatch.setattr(asks, "close", close)
    monkeypatch.setattr(asks, "run_one", run_one)
    monkeypatch.setattr(asks, "get", get)
    monkeypatch.setattr(checkins, "sweep_team", sweep_team)
    monkeypatch.setattr(checkins, "running_on", running_on)
    state.ask = ask
    return state


class TestRunTeam:
    def test_the_oldest_due_ask_starts_and_the_rest_wait_for_its_check_in(self, team_asks):
        team_asks.ask(6, NOW - timedelta(seconds=1))
        team_asks.ask(5, NOW - timedelta(minutes=2))
        team_asks.ask(7, NOW + timedelta(minutes=5))
        out = run(asks.run_team(21, NOW))
        assert team_asks.ran == [5] and out["started"] == [{"ask_id": 5, "team_id": 21, "checkin_id": 705}]
        assert out["waiting"] == 1 and team_asks.swept == [21]     # a check-in that died is swept first

    def test_one_past_its_grace_is_missed_even_while_another_just_started(self, team_asks):
        team_asks.ask(4, NOW - asks.GRACE - timedelta(minutes=2))
        team_asks.ask(5, NOW - timedelta(minutes=1))
        out = run(asks.run_team(21, NOW))
        assert team_asks.closed == [(4, asks.MISSED, None)] and out["closed"] == 1
        assert [s["ask_id"] for s in out["started"]] == [5]

    def test_a_busy_team_s_ask_waits(self, team_asks):
        team_asks.ask(5, NOW - timedelta(seconds=1))
        team_asks.busy = True
        out = run(asks.run_team(21, NOW))
        assert out["started"] == [] and out["waiting"] == 1 and team_asks.closed == []

    def test_nothing_due_reads_nothing_more(self, team_asks):
        team_asks.ask(5, NOW + timedelta(seconds=30))
        assert run(asks.run_team(21, NOW))["started"] == [] and team_asks.swept == [] and team_asks.ran == []

    def test_off_on_the_server_a_due_ask_is_skipped_rather_than_left_waiting(self, team_asks, monkeypatch):
        monkeypatch.setattr(settings, "ai_enabled", False)
        team_asks.ask(5, NOW - timedelta(seconds=1))
        team_asks.ask(6, NOW + timedelta(minutes=5))
        out = run(asks.run_team(21, NOW))
        assert out["off"] is True and team_asks.closed == [(5, asks.SKIPPED, asks.OFF)] and team_asks.ran == []

    def test_an_ask_that_couldn_t_run_fails_the_step_after_the_rest_had_their_turn(self, team_asks):
        team_asks.ask(5, NOW - timedelta(seconds=2))
        team_asks.ask(6, NOW - timedelta(seconds=1))
        team_asks.broken = {5}
        with pytest.raises(RuntimeError, match=r"\[5\]"):
            run(asks.run_team(21, NOW))
        assert team_asks.ran == [6]


class TestNextLook:
    def test_it_is_the_soonest_ask_s_time_and_nothing_with_none_waiting(self, team_asks):
        assert run(asks.next_look(21, NOW)) is None
        team_asks.ask(6, NOW + timedelta(hours=2))
        team_asks.ask(5, NOW + timedelta(hours=1))
        assert run(asks.next_look(21, NOW)) == NOW + timedelta(hours=1)

    def test_a_due_ask_waits_for_the_running_check_in_s_stale_time(self, team_asks):
        team_asks.ask(5, NOW - timedelta(minutes=1))
        team_asks.running = SimpleNamespace(stale_at=NOW + timedelta(minutes=16))
        assert run(asks.next_look(21, NOW)) == NOW + timedelta(minutes=16)

    @pytest.mark.parametrize("running", [None, SimpleNamespace(stale_at=None),
                                         SimpleNamespace(stale_at=NOW - timedelta(minutes=1))])
    def test_with_none_running_it_is_a_minute_on(self, team_asks, running):
        team_asks.ask(5, NOW - timedelta(minutes=1))
        team_asks.running = running
        assert run(asks.next_look(21, NOW)) == NOW + timedelta(minutes=1)
