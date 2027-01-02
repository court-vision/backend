"""
Integration: the user's asks (services/dime/asks.py; migration 0055) against the real schema.

Dime saves an ask from the user's own turn (never a check-in's), for a later time within two weeks,
ten waiting a team at most; the user or Dime cancels one that hasn't run. A due ask runs as a check-in
of kind ask: one at a time per team (a busy team's ask waits), its spend on the check-ins line (a
refused budget skips it), its conversation titled with the ask, its brief the user's words and its
proposals live. One past its hour of grace is missed; one cancelled as it starts leaves no check-in.
The timeline shows the day's waiting asks and the ask beside the check-in that ran it, and a chat's
ask block reads as the ask stands now.

An ask may carry one move, checked as it is saved, which the user lets Dime send (migration 0132): the run
then sends that very move and no other, whatever the team's automations say.
"""

import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from peewee import IntegrityError

from cv_core.errors import ConflictError, NotFoundError
from cv_core.nba_calendar import EASTERN
from core.settings import settings
from db.base import db
from db.migrate import MIGRATIONS_DIR
from db.models.ai_conversations import AiConversation, AiProposal, AiSpend
from db.models.autopilot import AiAsk, AiCheckin, AiDecision, Autopilot, AutopilotAction
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from schemas.flows import CancelAsk, ScheduleAsk, TakeAsk
from services.steps import ask_flow, checkin_flow
from services.clients import flows_client
from services.leagues.owned_teams import OwnedTeamContext
from services.moves import roster_protection
from services.dime import acting, agent, ask_moves, asks, checkins, conversations, proposals, spend, timeline, tools
from tests.unit.test_ai_proposals import board, state

pytestmark = [pytest.mark.integration]


def run(coro):
    return asyncio.run(coro)


def _now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def _user(n):
    return User.create(email=f"ask{n}@courtvision.dev", clerk_user_id=f"user_ask_{n}", created_at=_now())


def _team(user, name="Mine"):
    info = {"provider": "espn", "league_id": 1234, "team_name": name, "year": 2027}
    return Team.create(user_id=user.user_id, team_identifier=f"1234{name}", league_info=json.dumps(info))


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setattr(settings, "ai_enabled", True)
    monkeypatch.setattr(settings, "autopilot_enabled", True)
    monkeypatch.setattr(settings, "autopilot_monthly_budget_usd", 100.0)
    monkeypatch.setattr(settings, "ai_agent_turn_max_usd", 1.0)
    return monkeypatch


@pytest.fixture
def mine(on):
    me = _user(1)
    team = _team(me)
    on.setattr(settings, "ai_agent_user_ids", [me.user_id])
    chat = run(conversations.create(me.user_id, team.team_id, title="Tonight"))
    return me, team, chat


def _ctx(user, conversation, checkin_id=None):
    return tools.ToolContext(user_id=user.user_id, conversation_id=conversation.id, checkin_id=checkin_id)


def _schedule(user, team, conversation, at, what="Check whether Embiid plays; if not, start Herb Jones", **kw):
    out = run(tools.run_tool("schedule_ask", {"team_id": team.team_id, "at": at, "what": what},
                             ctx=_ctx(user, conversation, **kw), allowed=agent.ALLOWED))
    return out, (json.loads(out.content) if not out.is_error else None)


def _ask(user, team, conversation, due_at, what="Swap out Embiid if he sits", state="pending"):
    return AiAsk.create(user_id=user.user_id, team_id=team.team_id, conversation_id=conversation.id, what=what,
                        due_at=due_at, state=state, created_at=due_at - timedelta(hours=3))


def _fake_turn(monkeypatch, act=None):
    """The agent's turn, stubbed: `act(turn)` does what a model would; the reservation is settled and the
    conversation released, as a written turn would."""
    calls = []

    async def run_turn(turn, emit, *, header_line):
        calls.append(turn)
        if act is not None:
            await act(turn)
        await spend.settle(turn.reservation_id, 1000)
        await conversations.release(turn.conversation_id)
        return agent.TurnResult(turn_id=None, outcome="ok", cost=1000)

    async def header(user_id, pinned, now=None, *, conversation_id=None):
        return f"[header {pinned}]"

    monkeypatch.setattr(agent, "run_turn", run_turn)
    monkeypatch.setattr(agent, "header", header)
    return calls


def _counts(out):
    """A look's started, waiting and closed."""
    return len(out["started"]), out["waiting"], out["closed"]


async def _drain():
    """With no Restate here, a check-in is run by this process (services/steps/checkin_flow.py)."""
    while checkin_flow._RUNNING:
        await asyncio.gather(*list(checkin_flow._RUNNING))


class TestSaving:
    def test_dime_saves_one_from_the_user_s_turn_and_the_chat_gets_its_block(self, mine):
        me, team, chat = mine
        at = (_now() + timedelta(hours=2)).astimezone(EASTERN).replace(tzinfo=None, second=0)
        out, data = _schedule(me, team, chat, at.isoformat())
        assert not out.is_error, out.content
        row = AiAsk.get_by_id(data["ask_id"])
        # A wall time without an offset is Eastern; stored to the minute, in UTC
        assert row.due_at == EASTERN.localize(at).astimezone(timezone.utc)
        assert (row.state, row.team_id_id, row.conversation_id_id) == ("pending", team.team_id, chat.id)
        block = data[asks.ASK_KEY]
        assert block["state"] == "pending" and block["what"].startswith("Check whether Embiid")
        assert datetime.fromisoformat(block["due_at"]) == row.due_at
        assert data["at_et"] == f"{asks.et_words(row.due_at)} ET" and data["saved"] is True
        assert block["move"] is None and "move" not in data and "note" not in data

    def test_refused_in_a_check_in_in_the_past_too_far_ahead_or_past_ten_waiting(self, mine):
        me, team, chat = mine
        later = (_now() + timedelta(hours=1)).isoformat()
        out, _ = _schedule(me, team, chat, later, checkin_id=5)
        assert out.is_error and "this is a check-in" in out.content
        out, _ = _schedule(me, team, chat, (_now() - timedelta(minutes=5)).isoformat())
        assert out.is_error and "has passed" in out.content
        out, _ = _schedule(me, team, chat, (_now() + timedelta(days=15)).isoformat())
        assert out.is_error and "two weeks" in out.content
        for n in range(asks.PER_TEAM):
            _ask(me, team, chat, _now() + timedelta(hours=n + 1))
        out, _ = _schedule(me, team, chat, later)
        assert out.is_error and "10 asks waiting" in out.content
        assert AiAsk.select().count() == asks.PER_TEAM

    def test_an_ask_that_restate_has_is_stored_whatever_else_is_waiting(self, mine):
        """The user has been told that it is saved: two chats at once may make it eleven, and the chat may be deleted since."""
        me, team, chat = mine
        for n in range(asks.PER_TEAM):
            _ask(me, team, chat, _now() + timedelta(hours=n + 1))
        req = TakeAsk(ask_id=run(asks._next_id()), user_id=me.user_id, conversation_id=chat.id + 1000, what="Start Wemby",
                      due_at=_now() + timedelta(hours=20))
        row = run(asks.admit(team.team_id, req, _now()))
        assert (row.id, row.conversation_id_id) == (req.ask_id, None)
        assert AiAsk.select().where(AiAsk.state == "pending").count() == asks.PER_TEAM + 1

    def test_dime_says_it_is_saved_before_the_row_is_there_and_never_saves_one_twice(self, mine, monkeypatch):
        me, team, chat = mine
        sent = []

        async def hand_over(command, key, message, *, idempotency_key, step):
            sent.append(message)
            if isinstance(comes, Exception):
                raise comes
            return comes
        monkeypatch.setattr(flows_client, "hand_over", hand_over)
        at, comes = (_now() + timedelta(hours=1)).isoformat(), flows_client.HandedOver(None)
        out, data = _schedule(me, team, chat, at)
        assert not out.is_error and data["saved"] is True and data["ask_id"] == sent[0].ask_id
        assert data[asks.ASK_KEY]["state"] == "pending" and AiAsk.select().count() == 0
        with pytest.raises(NotFoundError, match="just saved can take a minute"):
            run(asks.cancel(me.user_id, data["ask_id"]))
        comes = flows_client.FlowsUnavailable()                     # Restate may have it
        out, _ = _schedule(me, team, chat, at)
        assert out.is_error and "Don't save it again" in out.content
        comes = flows_client._untaken()                             # it doesn't
        out, _ = _schedule(me, team, chat, at)
        assert out.is_error and "Don't save it again" not in out.content

    def test_only_for_the_user_s_own_team(self, mine):
        me, _, chat = mine
        them = _user(2)
        theirs = _team(them, "Theirs")
        out, _ = _schedule(me, theirs, chat, (_now() + timedelta(hours=1)).isoformat())
        assert out.is_error and AiAsk.select().count() == 0

    def test_off_on_the_server_it_says_so(self, mine, on):
        me, team, chat = mine
        on.setattr(settings, "autopilot_enabled", False)
        out, _ = _schedule(me, team, chat, (_now() + timedelta(hours=1)).isoformat())
        assert out.is_error and "switched off" in out.content


class TestCancelling:
    def test_the_user_cancels_a_waiting_one_once_and_only_their_own(self, mine):
        me, team, chat = mine
        ask = _ask(me, team, chat, _now() + timedelta(hours=1))
        them = _user(2)
        with pytest.raises(NotFoundError):
            run(asks.cancel(them.user_id, ask.id))
        view = run(asks.cancel(me.user_id, ask.id))
        assert (view["state"], view["reason"]) == ("cancelled", "user")
        with pytest.raises(ConflictError):
            run(asks.cancel(me.user_id, ask.id))

    def test_dime_cancels_one_when_asked_but_not_from_a_check_in(self, mine):
        me, team, chat = mine
        ask = _ask(me, team, chat, _now() + timedelta(hours=1))
        args = {"team_id": team.team_id, "ask_id": ask.id}
        out = run(tools.run_tool("cancel_ask", args, ctx=_ctx(me, chat, checkin_id=9), allowed=agent.CHECKIN_ALLOWED))
        assert out.is_error and AiAsk.get_by_id(ask.id).state == "pending"
        out = run(tools.run_tool("cancel_ask", args, ctx=_ctx(me, chat), allowed=agent.ALLOWED))
        data = json.loads(out.content)
        assert data["cancelled"] is True and data[asks.ASK_KEY]["state"] == "cancelled"
        # A draft note's tools have no asks at all
        out = run(tools.run_tool("cancel_ask", args, ctx=_ctx(me, chat), allowed=agent.DRAFT_ALLOWED))
        assert out.is_error and out.content == "Unknown tool: cancel_ask"


class TestRunning:
    def test_a_due_ask_runs_as_a_check_in_with_the_user_s_words_and_live_chips(self, mine, monkeypatch):
        me, team, chat = mine
        ask = _ask(me, team, chat, _now() - timedelta(minutes=1), what="Start Herb Jones if Embiid sits")
        later = _ask(me, team, chat, _now() + timedelta(hours=1))
        seen = {}

        async def act(turn):
            row = AiCheckin.get_by_id(turn.checkin_id)
            seen["state"] = asks.view(AiAsk.get_by_id(ask.id), row)["state"]

        calls = _fake_turn(monkeypatch, act)

        async def go():
            out = await asks.run_team(team.team_id)
            await _drain()
            return out

        assert _counts(run(go())) == (1, 0, 0)
        turn = calls[0]
        assert turn.live_chips is True and turn.tools is agent.CHECKIN_TOOLS
        assert turn.checkin_id is not None and turn.limits == agent.Limits.checkin()
        assert '"Start Herb Jones if Embiid sits"' in turn.message
        assert turn.message.startswith(f"[The user's ask for team_id {team.team_id}")
        assert "No automation is at AI on this team" in turn.message
        checkin = AiCheckin.get_by_id(turn.checkin_id)
        assert (checkin.kind, checkin.manual, checkin.state) == ("ask", True, "done")
        assert AiConversation.get_by_id(checkin.conversation_id_id).title.startswith("You asked: Start Herb Jones")
        row = AiAsk.get_by_id(ask.id)
        assert (row.state, row.checkin_id_id) == ("started", checkin.id)
        assert seen["state"] == "running" and asks.view(row, checkin)["state"] == "done"
        # One Dime turn on the check-ins line, not the desk's
        assert [s.line for s in AiSpend.select()] == ["autopilot"]
        assert AiAsk.get_by_id(later.id).state == "pending"

    def test_a_busy_team_s_ask_waits_for_the_check_in_and_then_runs(self, mine, monkeypatch):
        me, team, chat = mine
        ask = _ask(me, team, chat, _now() - timedelta(minutes=2))
        busy = run(checkins._claim(team.team_id, me.user_id, "morning", date.today(), _now(), manual=False,
                                   now=_now()))
        calls = _fake_turn(monkeypatch)

        async def go():
            out = await asks.run_team(team.team_id)
            await _drain()
            return out

        assert _counts(run(go())) == (0, 1, 0)
        assert AiAsk.get_by_id(ask.id).state == "pending" and calls == []
        # The ask's lost claim left no row and handed back its reservation
        assert AiCheckin.select().where(AiCheckin.kind == "ask").count() == 0
        assert AiSpend.select().where(AiSpend.cost_micros > 0).count() == 0
        run(checkins._settle(busy, "done", None, None, 0, _now()))
        assert len(run(go())["started"]) == 1 and len(calls) == 1

    def test_a_check_in_that_died_with_its_process_is_failed_and_the_ask_runs(self, mine, monkeypatch):
        # A restart mid-turn leaves a check-in running; with check-ins off nothing else sweeps it
        me, team, chat = mine
        ask = _ask(me, team, chat, _now() - timedelta(minutes=1))
        long_ago = _now() - timedelta(seconds=settings.autopilot_checkin_timeout_seconds) - timedelta(minutes=11)
        dead = run(checkins._claim(team.team_id, me.user_id, "morning", date.today(), long_ago, manual=False,
                                   now=long_ago))
        calls = _fake_turn(monkeypatch)

        async def go():
            out = await asks.run_team(team.team_id)
            await _drain()
            return out

        out = run(go())
        assert _counts(out) == (1, 0, 0)
        assert out["started"][0]["ask_id"] == ask.id and out["started"][0]["team_id"] == team.team_id
        assert (AiCheckin.get_by_id(dead).state, AiCheckin.get_by_id(dead).reason) == ("failed", "stale")
        assert AiAsk.get_by_id(ask.id).state == "started" and len(calls) == 1

    def test_two_due_on_one_team_run_one_a_look(self, mine, monkeypatch):
        me, team, chat = mine
        _ask(me, team, chat, _now() - timedelta(minutes=3))
        _ask(me, team, chat, _now() - timedelta(minutes=2))
        _fake_turn(monkeypatch)

        async def go():
            out = await asks.run_team(team.team_id)
            await _drain()
            return out

        assert _counts(run(go())) == (1, 1, 0)
        assert _counts(run(go())) == (1, 0, 0)

    def test_late_not_allowed_or_over_budget_closes_it_instead(self, mine, on, monkeypatch):
        me, team, chat = mine
        late = _ask(me, team, chat, _now() - asks.GRACE - timedelta(minutes=1))
        calls = _fake_turn(monkeypatch)
        run(asks.run_team(team.team_id))
        assert (AiAsk.get_by_id(late.id).state, AiAsk.get_by_id(late.id).reason) == ("missed", "late")

        budget = _ask(me, team, chat, _now() - timedelta(minutes=1))
        on.setattr(settings, "autopilot_monthly_budget_usd", 0.5)
        run(asks.run_team(team.team_id))
        assert (AiAsk.get_by_id(budget.id).state, AiAsk.get_by_id(budget.id).reason) == ("skipped", "budget")

        gone = _ask(me, team, chat, _now() - timedelta(minutes=1))
        on.setattr(settings, "ai_agent_user_ids", [])
        run(asks.run_team(team.team_id))
        assert (AiAsk.get_by_id(gone.id).state, AiAsk.get_by_id(gone.id).reason) == ("skipped", "not_allowed")
        assert calls == [] and AiCheckin.select().count() == 0

    def test_one_cancelled_as_it_starts_leaves_no_check_in(self, mine, monkeypatch):
        me, team, chat = mine
        ask = _ask(me, team, chat, _now() - timedelta(minutes=1))
        calls = _fake_turn(monkeypatch)
        stale = AiAsk.get_by_id(ask.id)          # read before the cancel, as a look would have
        run(asks.cancel(me.user_id, ask.id))
        assert run(checkins.start_ask(stale, _now())) is None
        assert calls == [] and AiCheckin.select().count() == 0
        assert AiAsk.get_by_id(ask.id).state == "cancelled"

    def test_off_on_the_server_a_due_ask_is_skipped(self, mine, on):
        me, team, chat = mine
        ask = _ask(me, team, chat, _now() - timedelta(minutes=1))
        on.setattr(settings, "autopilot_enabled", False)
        assert run(asks.run_team(team.team_id))["off"] is True
        assert (AiAsk.get_by_id(ask.id).state, AiAsk.get_by_id(ask.id).reason) == ("skipped", "off")

    def test_another_team_s_asks_are_left_alone(self, mine, monkeypatch):
        me, team, chat = mine
        elsewhere = _team(me, "Elsewhere")
        ask = _ask(me, elsewhere, chat, _now() - timedelta(minutes=1))
        calls = _fake_turn(monkeypatch)
        assert _counts(run(asks.run_team(team.team_id))) == (0, 0, 0)
        assert calls == [] and AiAsk.get_by_id(ask.id).state == "pending"


KAWHI = {"espn_id": 6450, "nba_player_id": 202695, "name": "Kawhi Leonard", "team": "LAC"}
EDWARDS = {"espn_id": 4594268, "nba_player_id": 1630162, "name": "Anthony Edwards", "team": "MIN"}


def _move(**kw):
    return {"kind": "transaction", "date": checkins.fantasy_day(_now()).isoformat(), "add": KAWHI, "drop": EDWARDS,
            "moves": [], **kw}


class TestTheApprovedMove:
    """From the chat to ESPN's door, with the model, the board and the door stood in for."""

    @pytest.fixture
    def league(self, mine, monkeypatch):
        """The team's league as tools.py and acting.py read it, and what reached ESPN's door."""
        me, team, _ = mine
        sent = []

        async def read_team(*args, **kw):
            return OwnedTeamContext(team.team_id, me.user_id, team.league_info, None, None), None

        async def read_board(*args, **kw):
            return state(board())

        async def check(team, league_info, args, at):
            return _move(add={**KAWHI, "nba_player_id": args.add}, drop={**EDWARDS, "nba_player_id": args.drop})

        async def send(team, league_info, row, checkin):
            sent.append((row.add_name, row.drop_name))
            return f"Added {row.add_name}, dropped {row.drop_name}", None

        async def no_seed(team_id, user_id):
            return []

        monkeypatch.setattr(roster_protection, "seed_for", no_seed)     # it reads the league's draft
        monkeypatch.setattr(tools, "_owned", read_team)
        monkeypatch.setattr(ask_moves, "check", check)
        monkeypatch.setattr(acting, "_team", read_team)
        monkeypatch.setattr(proposals, "_board", read_board)
        monkeypatch.setattr(acting, "_send", send)
        monkeypatch.setattr(settings, "roster_writes_enabled", True)
        return sent

    def _proposes(self, me, team, **kw):
        """What the model does when the time comes: it proposes a move and logs it as its change."""
        async def act(turn):
            fields = dict(user_id=me.user_id, conversation_id=turn.conversation_id, team_id=team.team_id,
                          kind="transaction", day=1, scoring_period_id=20, nba_date=checkins.fantasy_day(_now()),
                          add_player_id=KAWHI["espn_id"], add_name="Kawhi Leonard", drop_player_id=EDWARDS["espn_id"],
                          drop_name="Anthony Edwards", reason="He isn't out", summary="Add Kawhi Leonard, drop Anthony Edwards",
                          state="proposed", expires_at=_now() + timedelta(hours=8))
            chip = AiProposal.create(**{**fields, **kw})
            ctx = tools.ToolContext(user_id=me.user_id, conversation_id=turn.conversation_id, checkin_id=turn.checkin_id,
                                    checkin_run=turn.checkin_run, live_chips=turn.live_chips)
            out = await tools.run_tool("log_decision", {"team_id": team.team_id, "area": "adds_drops", "call": "change",
                                                        "summary": "Add Kawhi Leonard", "reason": "He isn't out",
                                                        "proposal_id": chip.id}, ctx=ctx, allowed=agent.CHECKIN_ALLOWED)
            assert not out.is_error, out.content
        return act

    def _run(self, team):
        async def go():
            out = await asks.run_team(team.team_id)
            await _drain()
            return out
        assert _counts(run(go())) == (1, 0, 0)

    def _due(self, ask_id):
        """The ask's time comes."""
        AiAsk.update(due_at=_now() - timedelta(minutes=1)).where(AiAsk.id == ask_id).execute()

    def _saved(self, me, team, chat):
        out = run(tools.run_tool("schedule_ask", {
            "team_id": team.team_id, "at": (_now() + timedelta(hours=1)).isoformat(), "what": "Add Kawhi if he isn't out",
            "move": {"add": 202695, "drop": 1630162}}, ctx=_ctx(me, chat), allowed=agent.ALLOWED))
        assert not out.is_error, out.content
        return json.loads(out.content)

    def test_an_approved_pickup_that_is_due_at_once_goes_before_its_action_is_written(self, mine, league, monkeypatch):
        """Restate may ask for the pickup while the check-in still sends it: Dime is off on this team, and may make it all the
        same."""
        me, team, chat = mine
        monkeypatch.setattr(checkins, "allowed", lambda team_id, user_id: True)
        data = self._saved(me, team, chat)
        run(asks.approve(me.user_id, data["ask_id"], True))
        self._due(data["ask_id"])
        asked = []

        async def send(team_, league_info, row, checkin):
            await proposals.name_pickup(row.id, checkin.id, checkin.runs or 0, 900)
            assert AutopilotAction.select().count() == 0
            asked.append((await acting.pickup_block(team.team_id, me.user_id, 900), await acting.approved_as_is(900)))
            return "Pickup of Kawhi Leonard scheduled", None
        monkeypatch.setattr(acting, "_send", send)
        _fake_turn(monkeypatch, self._proposes(me, team, kind="scheduled"))
        self._run(team)
        assert asked == [(None, True)] and AutopilotAction.get().capability == "ask"
        assert run(acting.approved_as_is(900)) is True                 # and after it is written
        assert run(acting.pickup_block(team.team_id, me.user_id, 901))[0] == acting.P_PAUSED       # no chip names it

    def test_the_user_s_press_lets_dime_send_it_and_nothing_is_at_ai(self, mine, league, monkeypatch):
        me, team, chat = mine
        data = self._saved(me, team, chat)
        assert data["note"] == asks.NEEDS_THE_PRESS
        assert data["move"] == data[asks.ASK_KEY]["move"]
        assert data["move"]["approved"] is False and data["move"]["summary"].startswith("Add Kawhi Leonard, drop Anthony Edwards, for ")
        view = run(asks.approve(me.user_id, data["ask_id"], True))
        assert (view["state"], view["move"]["approved"]) == ("pending", True)

        self._due(data["ask_id"])
        calls = _fake_turn(monkeypatch, self._proposes(me, team))
        self._run(team)
        assert "The user named the move and approved it: Add Kawhi Leonard, drop Anthony Edwards, for " in calls[0].message
        assert league == [("Kawhi Leonard", "Anthony Edwards")] and Autopilot.select().count() == 0
        action = AutopilotAction.get()
        assert (action.capability, action.outcome, action.adds) == ("ask", "sent", 1)
        assert action.decision_id_id == AiDecision.get().id
        # What was approved is over with the ask
        with pytest.raises(ConflictError, match="done already"):
            run(asks.approve(me.user_id, data["ask_id"], False))

    @pytest.mark.parametrize("case", ["never pressed", "taken back", "another player", "another drop", "no move on it"])
    def test_anything_else_waits_for_the_user(self, mine, league, monkeypatch, case):
        me, team, chat = mine
        ask_id = self._saved(me, team, chat)["ask_id"]
        if case != "never pressed":
            run(asks.approve(me.user_id, ask_id, True))
        if case == "taken back":
            assert run(asks.approve(me.user_id, ask_id, False))["move"]["approved"] is False
        if case == "no move on it":
            AiAsk.update(move=None, approved_at=None).where(AiAsk.id == ask_id).execute()
        other = {"another player": dict(add_player_id=99, add_name="Somebody Else"),
                 "another drop": dict(drop_player_id=3112335, drop_name="Nikola Jokic")}.get(case, {})
        self._due(ask_id)
        _fake_turn(monkeypatch, self._proposes(me, team, **other))
        self._run(team)
        assert league == [] and AutopilotAction.select().count() == 0
        assert AiProposal.get().state == "proposed" and AiDecision.get().call == "change"

    def test_an_automation_at_ai_sends_it_without_the_press(self, mine, league, monkeypatch):
        me, team, chat = mine
        Autopilot.create(team_id=team.team_id, user_id=me.user_id, ai_rows=["daily_actions"])
        ask_id = self._saved(me, team, chat)["ask_id"]
        assert [a["move"]["automatic"] for a in run(asks.team_asks(me.user_id, team.team_id))["waiting"]] == [True]
        self._due(ask_id)
        _fake_turn(monkeypatch, self._proposes(me, team))
        self._run(team)
        assert league == [("Kawhi Leonard", "Anthony Edwards")] and AutopilotAction.get().capability == "daily_actions"

    def test_only_the_user_s_own_waiting_ask_that_names_a_move_is_approved(self, mine):
        me, team, chat = mine
        later = _now() + timedelta(hours=1)
        plain, named = _ask(me, team, chat, later), _ask(me, team, chat, later)
        AiAsk.update(move=_move()).where(AiAsk.id == named.id).execute()
        with pytest.raises(ConflictError, match="names no move"):
            run(asks.approve(me.user_id, plain.id, True))
        with pytest.raises(NotFoundError):
            run(asks.approve(_user(2).user_id, named.id, True))
        run(asks.cancel(me.user_id, named.id))
        with pytest.raises(ConflictError, match="cancelled already"):
            run(asks.approve(me.user_id, named.id, True))
        assert AiAsk.select().where(AiAsk.approved_at.is_null(False)).count() == 0

    def test_the_database_keeps_an_approval_with_its_move(self, mine):
        me, team, chat = mine
        ask = _ask(me, team, chat, _now() + timedelta(hours=1))
        with pytest.raises(IntegrityError), db.atomic():
            AiAsk.update(approved_at=_now()).where(AiAsk.id == ask.id).execute()


class TestSteps:
    """The Ask object's steps (services/steps/ask_flow.py), as the flows service calls them."""

    def _req(self, me, team, chat, at, **kw):
        fields = dict(ask_id=run(asks._next_id()), user_id=me.user_id, conversation_id=chat.id,
                      what="Start Wemby if he plays", due_at=at)
        return TakeAsk(**{**fields, **kw})

    def test_write_is_an_upsert_by_id_and_says_when_the_next_one_is_due(self, mine):
        me, team, chat = mine
        soon, later = _now() + timedelta(hours=1), _now() + timedelta(hours=2)
        second = self._req(me, team, chat, later)
        assert run(ask_flow.write(team.team_id, second)).due_at == later
        first = self._req(me, team, chat, soon, move=_move())
        for _ in range(2):
            got = run(ask_flow.write(team.team_id, first))
            assert (got.outcome, got.due_at) == ("stored", soon)
        assert AiAsk.select().count() == 2 and AiAsk.get_by_id(first.ask_id).move == _move()
        assert AiAsk.select().where(AiAsk.move.is_null(True)).count() == 1
        team_gone = self._req(me, team, chat, soon)
        assert run(ask_flow.write(team.team_id + 1000, team_gone)).outcome == "not_found"
        got = run(ask_flow.cancel_step(team.team_id, CancelAsk(ask_id=first.ask_id)))
        assert (got.outcome, got.due_at) == ("cancelled", later)

    def test_one_sent_before_the_new_command_never_lands_past_its_caller(self, mine):
        me, team, chat = mine
        req = ScheduleAsk(**self._req(me, team, chat, _now() + timedelta(hours=1)).model_dump(), team_id=team.team_id,
                          good_until=_now() - timedelta(seconds=1))
        assert run(ask_flow.store(team.team_id, req)).outcome == "late" and AiAsk.select().count() == 0

    def test_a_look_behind_a_running_check_in_comes_back_at_its_stale_time(self, mine, monkeypatch):
        me, team, chat = mine
        _ask(me, team, chat, _now() - timedelta(minutes=2))
        busy = run(checkins._claim(team.team_id, me.user_id, "morning", date.today(), _now(), manual=False,
                                   now=_now()))
        _fake_turn(monkeypatch)
        got = run(ask_flow.run(team.team_id))
        assert got.outcome == "looked" and got.due_at == AiCheckin.get_by_id(busy).stale_at

    def test_a_check_in_s_end_tells_the_team_s_ask_object(self, mine, monkeypatch):
        me, team, chat = mine
        told = []

        async def send(command, key, message, *, idempotency_key):
            if command.object == "Checkin":     # not served: it runs here
                return False
            told.append((command.object, command.handler, key))
            return True
        monkeypatch.setattr(flows_client, "send", send)
        ran = _ask(me, team, chat, _now() - timedelta(minutes=3))
        _ask(me, team, chat, _now() - timedelta(minutes=2))
        _fake_turn(monkeypatch)

        async def go():
            await asks.run_team(team.team_id)
            await _drain()
        run(go())
        assert AiAsk.get_by_id(ran.id).state == "started" and told == [("Ask", "look", team.team_id)]


class TestViews:
    def test_the_timeline_shows_the_day_s_waiting_asks_and_the_ask_beside_its_check_in(self, mine, monkeypatch):
        me, team, chat = mine
        now = _now()
        today = checkins.fantasy_day(now)
        start, end = timeline.bounds(today)
        ran = _ask(me, team, chat, now - timedelta(minutes=1), what="Ran already")
        _fake_turn(monkeypatch)

        async def go():
            await asks.run_team(team.team_id)
            await _drain()

        run(go())
        waiting = _ask(me, team, chat, min(now + timedelta(minutes=30), end - timedelta(minutes=1)), what="Later")
        tomorrow = _ask(me, team, chat, end + timedelta(hours=1), what="Tomorrow")
        day = run(timeline.day(me.user_id, team.team_id, today, now=now))
        assert [a["ask_id"] for a in day["asks"]] == [waiting.id]
        assert day["asks"][0]["state"] == "pending"
        mine_ran = [c for c in day["checkins"] if c["kind"] == "ask"]
        assert len(mine_ran) == 1 and mine_ran[0]["ask"]["ask_id"] == ran.id and mine_ran[0]["ask"]["state"] == "done"
        assert mine_ran[0]["title"].startswith("Your ask")
        listed = run(asks.team_asks(me.user_id, team.team_id))
        assert [a["ask_id"] for a in listed["waiting"]] == [waiting.id, tomorrow.id]
        assert [a["ask_id"] for a in listed["recent"]] == [ran.id]

    def test_a_chat_s_ask_block_reads_as_the_ask_stands_now(self, mine):
        me, team, chat = mine
        _, data = _schedule(me, team, chat, (_now() + timedelta(hours=1)).isoformat())
        part = {"kind": "block", "block": {"type": "ask", "id": "a1", **data[asks.ASK_KEY]}}
        run(asks.cancel(me.user_id, data["ask_id"]))
        history = run(asks.refresh_history([[part, {"kind": "text", "text": "Saved"}]], me.user_id))
        fresh, text = history[0]
        assert fresh["block"]["state"] == "cancelled" and fresh["block"]["id"] == "a1" and text["text"] == "Saved"
        # Someone else's history never reads this user's asks
        them = _user(2)
        other = run(asks.refresh_history([[part]], them.user_id))[0][0]
        assert other["block"]["state"] == "pending"

    def test_get_automations_lists_the_waiting_ones_for_dime(self, mine):
        me, team, chat = mine
        ask = _ask(me, team, chat, _now() + timedelta(hours=1))
        _ask(me, team, chat, _now() + timedelta(hours=2), state="cancelled")
        listed = run(asks.waiting_for_model(team.team_id, me.user_id))
        assert [a["ask_id"] for a in listed] == [ask.id] and listed[0]["at_et"] == f"{asks.et_words(ask.due_at)} ET"


def test_0055_rollback_applies_and_the_forward_file_restores_it(integration_db):
    forward = (Path(MIGRATIONS_DIR) / "0055__dime_asks.sql").read_text()
    rollback = (Path(MIGRATIONS_DIR) / "0055__dime_asks.rollback.sql").read_text()
    try:
        db.execute_sql(rollback)
        assert db.execute_sql("SELECT to_regclass('usr.ai_asks')").fetchone()[0] is None
    finally:
        db.execute_sql(forward)
    assert db.execute_sql("SELECT to_regclass('usr.ai_asks')").fetchone()[0] is not None
    check = db.execute_sql("SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                           "WHERE conname = 'ai_checkins_kind_check'").fetchone()[0]
    assert "'ask'" in check and "'event'" in check


def test_0132_rollback_applies_and_the_forward_file_restores_it(integration_db):
    def there():
        return db.execute_sql("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'usr' "
                              "AND table_name = 'ai_asks' AND column_name IN ('move', 'approved_at')").fetchone()[0]
    files = [(Path(MIGRATIONS_DIR) / f"0132__a_move_the_user_approved{end}").read_text() for end in (".rollback.sql", ".sql")]
    try:
        db.execute_sql(files[0])
        assert there() == 0
    finally:
        db.execute_sql(files[1])
    assert there() == 2
    check = db.execute_sql("SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                           "WHERE conname = 'autopilot_actions_capability_check'").fetchone()[0]
    assert "'ask'" in check and "'late_scratch'" in check
