"""
The little checks: what the AI calls, the league syncs, the Yahoo sign-ins, the late scratches and the scheduled pickups
record about themselves, for the metrics proxy to alert on.

What matters in each is the line between a normal no, which must never alert, and something that went wrong, which must;
and that nothing recorded carries a person's words or a provider's. The harnesses are those of the tests beside each.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import anthropic
import httpx2
import pytest
from cv_core.errors import ProviderAuthError, ProviderTimeout
from metrics_client import recording

from api.v1.internal import yahoo as yahoo_routes
from api.v1.internal.yahoo import yahoo_callback
from schemas.common import FantasyProvider, LeagueInfo
from services.steps import late_scratch_flow as flow
from services.leagues import league_service
from services.moves import scheduled_pickup_service as svc
from services.dime import agent, analyst, conversations
from services.leagues.league_service import LeagueService
from services.leagues.providers.http import SignInRefused
from services.leagues.yahoo import oauth
from services.leagues.yahoo.oauth import YahooOAuthService
from services.leagues.yahoo_service import YahooService
from tests.api import test_internal_yahoo as callback
from tests.unit import test_ai_agent as turns
from tests.unit import test_ai_analyst as reads
from tests.unit import test_late_scratch_flow as scratch
from tests.unit import test_scheduled_pickup_service as pickup
from tests.unit import test_yahoo_oauth_tokens as tokens

pytestmark = pytest.mark.unit

agent_on, recorded = turns.agent_on, turns.recorded
on, ledger, script = reads.on, reads.ledger, reads.script
passes, h, configured, stored = scratch.passes, pickup.h, tokens.configured, callback.stored


def of(points, name):
    return [p for p in points if p["metric"] == name]


def only(points, name):
    (point,) = of(points, name)
    return point


def said(point):
    return point["outcome"], point.get("why")


# ---- AI calls ---------------------------------------------------------------------------


def turned(monkeypatch, *steps, **over):
    turns._client(monkeypatch, steps)
    turn = turns._turn()
    for name, value in over.items():
        setattr(turn, name, value)
    with recording() as points:
        turns._run(turn)
    return only(points, "ai.call")


def test_a_turn_that_answered_carries_its_cost_and_none_of_its_words(agent_on, recorded, monkeypatch):
    point = turned(monkeypatch, turns.msg("end_turn", turns.text("Stream Wembanyama.")))
    assert said(point) == ("ok", None) and point["subject"] == "chat"
    assert point["value"] >= 0 and set(point["labels"]) == {"model"}
    assert point["detail"]["turn"] == 901 and point["detail"]["model_calls"] == 1
    assert point["detail"]["cost_micros"] == recorded.rows[0]["cost_micros"] > 0
    assert "Wembanyama" not in str(point) and "blocks" not in str(point)


def test_a_turn_the_model_declined_is_a_normal_no(agent_on, recorded, monkeypatch):
    assert said(turned(monkeypatch, turns.msg("refusal", turns.text("partial")))) == ("refused", "AI_DECLINED")


def test_a_turn_that_ends_with_nothing_said_failed(agent_on, recorded, monkeypatch):
    """Dec 22's four check-ins in a row."""
    point = turned(monkeypatch, turns.msg("end_turn"), turns.msg("end_turn"), checkin_id=5)
    assert said(point) == ("failed", "AI_INCOMPLETE") and point["subject"] == "checkin"


def test_a_turn_that_blew_up_on_our_side_failed(agent_on, recorded, monkeypatch):
    assert said(turned(monkeypatch, RuntimeError("a bug"))) == ("failed", "INTERNAL_ERROR")


def test_a_turn_cut_off_from_outside_says_nothing(agent_on, recorded, monkeypatch):
    async def hangs(turn, emit, *, final):
        await asyncio.sleep(60)

    async def stopped():
        task = asyncio.create_task(agent.run_turn(turns._turn(), agent.Emitter(), header_line=""))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    monkeypatch.setattr(agent, "_step", hangs)
    with recording() as points:
        asyncio.run(stopped())
    assert points == [] and recorded.rows[0]["outcome"] == "INTERNAL_ERROR"      # the row is written as before


@pytest.mark.parametrize("over, feature", [
    ({}, "chat"),
    ({"checkin_id": 5, "tools": agent.CHECKIN_RUN_TOOLS}, "checkin"),
    ({"checkin_id": 5, "tools": agent.CHECKIN_TOOLS}, "checkin"),         # one that runs the user's ask
    ({"tools": agent.CHECKIN_TOOLS}, "checkin_reply"),
    ({"draft_note_id": 3, "tools": agent.DRAFT_TOOLS}, "draft"),
    ({"tools": agent.DRAFT_TOOLS}, "draft"),
])
def test_a_turn_is_named_as_the_spend_report_names_it(over, feature):
    assert agent.Turn(1, 42, "?", conversations.History(), **over).feature() == feature


def analysed(script, *steps):
    script(*steps)
    with recording() as points:
        try:
            reads.read()
        except Exception:
            pass
    return only(points, "ai.call")


@pytest.mark.parametrize("step, expected", [
    (reads.msg("end_turn", reads.text(reads.answer())), ("ok", None)),
    (reads.msg("refusal"), ("refused", "AI_DECLINED")),
    (reads.msg("max_tokens", reads.text("{")), ("failed", "AI_MALFORMED")),
    (reads.msg("end_turn", reads.text("not json")), ("failed", "AI_MALFORMED")),
    (anthropic.APIConnectionError(request=httpx2.Request("POST", "https://api.anthropic.com")), ("failed", "AI_UNAVAILABLE")),
    (RuntimeError("a bug"), ("failed", "INTERNAL_ERROR")),
], ids=["read", "declined", "cut off", "unreadable", "unreachable", "ours"])
def test_a_read_of_the_analysts(script, step, expected):
    point = analysed(script, step)
    assert said(point) == expected and point["subject"] == "analyst" and point["detail"]["player"] == 7
    assert "Luka" not in str(point)


def test_a_read_there_is_no_money_for_was_never_a_call(on, ledger):
    ledger.room = False
    with recording() as points:
        assert reads.read().outcome == "budget"
    assert points == []


# ---- league syncs -----------------------------------------------------------------------


LEAGUE = LeagueInfo(provider=FantasyProvider.ESPN, league_id=1, team_name="T", year=2027)


@pytest.fixture
def synced(monkeypatch):
    """One sync, with what the provider and the database do."""
    def go(settings=None, save=None):
        async def fetch(*_, **__):
            if isinstance(settings, Exception):
                raise settings
            return SimpleNamespace(provider="espn")

        async def run_db(name, fn, *args):
            if save is not None:
                raise save
            return SimpleNamespace(id=3, scoring_type="points", settings_synced=args[1] is not None)

        monkeypatch.setattr(league_service, "get_provider_adapter",
                            lambda provider: SimpleNamespace(fetch_league_settings=fetch))
        monkeypatch.setattr(league_service, "run_db", run_db)
        with recording() as points:
            asyncio.run(LeagueService.sync_for_team(21, LEAGUE))
        return only(points, "league.sync")
    return go


def test_a_league_synced(synced):
    point = synced()
    assert (said(point), point["subject"], point["labels"]) == (("ok", None), "espn", {"team": "21"})


@pytest.mark.parametrize("error, expected", [
    (ProviderAuthError("espn"), ("refused", "sign-in expired")),
    (KeyError("scoringItems"), ("failed", "KeyError")),
    (ProviderTimeout("espn", "ESPN timed out"), ("failed", ProviderTimeout.error_code)),
])
def test_a_league_whose_settings_did_not_come(synced, error, expected):
    """Recorded once, though the team still gets a row to stand on."""
    assert said(synced(settings=error)) == expected


def test_a_league_that_could_not_be_saved(synced):
    assert said(synced(save=ValueError("odd settings of somebody's league"))) == ("failed", "ValueError")


# ---- Yahoo sign-ins ---------------------------------------------------------------------


def renewed(monkeypatch, answer):
    async def post(*_, **__):
        if isinstance(answer, Exception):
            raise answer
        return dict(tokens.TOKEN_RESPONSE)

    monkeypatch.setattr(oauth, "provider_post", post)
    with recording() as points:
        if isinstance(answer, Exception):
            with pytest.raises(type(answer)) as raised:
                asyncio.run(YahooOAuthService.refresh_access_token("rt-1"))
            assert raised.value is answer
        else:
            asyncio.run(YahooOAuthService.refresh_access_token("rt-1"))
    assert "rt-1" not in str(points) and "at-1" not in str(points)
    return only(points, "yahoo.sign_in")


def no(code):
    return SignInRefused("yahoo", None, f'{{"error":"{code}","error_description":"words of Yahoo\'s"}}')


@pytest.mark.parametrize("answer, expected", [
    (None, ("ok", None)),
    (no("INVALID_REFRESH_TOKEN"), ("refused", "INVALID_REFRESH_TOKEN")),
    (no("something_new"), ("refused", "another refusal")),
    (no("INVALID_CLIENT_SECRET"), ("failed", "INVALID_CLIENT_SECRET")),
    (no("INVALID_CONSUMER_KEY"), ("failed", "INVALID_CONSUMER_KEY")),
    (ProviderTimeout("yahoo", "Yahoo timed out"), ("failed", ProviderTimeout.error_code)),
])
def test_a_sign_in_renewed_or_not(configured, monkeypatch, answer, expected):
    point = renewed(monkeypatch, answer)
    assert said(point) == expected and point["subject"] == "renew"


def connected(code=None, state="signed", error=None):
    with recording() as points:
        asyncio.run(yahoo_callback(code=code, state=state, error=error, error_description="words"))
    assert "words" not in str(points)
    return points


def test_a_yahoo_account_connected(stored):
    point = only(connected("abc"), "yahoo.sign_in")
    assert said(point) == ("ok", None) and point["subject"] == "connect" and "labels" not in point


@pytest.mark.parametrize("error, expected", [
    (no("INVALID_AUTHORIZATION_CODE"), ("refused", "INVALID_AUTHORIZATION_CODE")),      # the page was opened again
    (no("invalid_grant"), ("failed", "INVALID_GRANT")),
    (no("something_new"), ("failed", "another refusal")),
    (ProviderTimeout("yahoo", "Yahoo timed out"), ("failed", ProviderTimeout.error_code)),
])
def test_a_yahoo_account_that_got_no_tokens(stored, monkeypatch, error, expected):
    async def exchange(code):
        raise error
    monkeypatch.setattr(YahooService, "exchange_code_for_tokens", staticmethod(exchange))
    assert said(only(connected("abc"), "yahoo.sign_in")) == expected


def test_a_yahoo_account_whose_tokens_could_not_be_stored(stored, monkeypatch):
    def store(*args, **kwargs):
        raise RuntimeError("the database went away")
    monkeypatch.setattr(yahoo_routes, "_store_tokens_for_clerk_user", store)
    with recording() as points, pytest.raises(RuntimeError):
        asyncio.run(yahoo_callback(code="abc", state="signed", error=None, error_description=None))
    assert said(only(points, "yahoo.sign_in")) == ("failed", "not_stored")


def test_a_yahoo_login_without_the_fantasy_api(stored, monkeypatch):
    async def exchange(code):
        return {**callback.TOKENS, "guid": ""}

    async def guid(token):
        raise ProviderAuthError("yahoo")
    monkeypatch.setattr(YahooService, "exchange_code_for_tokens", staticmethod(exchange))
    monkeypatch.setattr(YahooService, "get_user_guid", staticmethod(guid))
    assert said(only(connected("abc"), "yahoo.sign_in")) == ("failed", "fantasy_not_authorized")


@pytest.mark.parametrize("error, expected", [
    ("access_denied", ("refused", "the user said no")),
    ("invalid_scope", ("failed", "invalid_scope")),
    ("<b>whatever was typed</b>", ("failed", "another error")),
])
def test_a_yahoo_page_that_sent_the_user_back(stored, error, expected):
    assert said(only(connected(error=error), "yahoo.sign_in")) == expected


@pytest.mark.parametrize("sent", [{"error": "invalid_scope"}, {"code": "abc"}, {}, {"error": "invalid_scope", "state": None}])
def test_a_callback_we_did_not_send_anyone_to_is_not_measured(stored, monkeypatch, sent):
    monkeypatch.setattr(YahooService, "validate_state", staticmethod(lambda state: None))
    assert connected(**sent) == []


# ---- late scratches ---------------------------------------------------------------------


def answered(**over):
    with recording() as points:
        scratch.answer(**over)
    return of(points, "late_scratch.answer")


@pytest.mark.parametrize("teams, expected", [
    ([("applied", None), ("skipped", "not_rostered")], ("ok", None)),
    ([("noop", "no_better_bench_player")], ("ok", None)),
    ([("applied", None), ("rejected", "Victor Wembanyama is locked.")], ("ok", None)),
    ([("rejected", "Victor Wembanyama is locked.")], ("refused", "ESPN said no")),
    ([("rejected", "PROVIDER_AUTH_EXPIRED: reconnect it")], ("refused", "sign-in expired")),
    ([("applied", None), ("failed", "write_uncertain")], ("failed", "write_uncertain")),
    ([("failed", "The writer is down for Victor Wembanyama")], ("failed", "writer_unavailable")),
])
def test_a_late_scratch_answered(passes, teams, expected):
    passes["teams"] = [scratch.team(21 + i, outcome, reason) for i, (outcome, reason) in enumerate(teams)]
    (point,) = answered()
    assert said(point) == expected and point["value"] == 60 and "Wembanyama" not in str(point)
    if expected[0] == "failed":
        assert point["detail"]["teams"] == [20 + len(teams)]


@pytest.mark.parametrize("now, seconds", [
    (datetime(2026, 12, 10, 11, 0, 40, tzinfo=timezone.utc), 40),       # 6:00:40 AM ET
    (datetime(2026, 12, 9, 23, 11, tzinfo=timezone.utc), 0),            # answered the evening before
])
def test_a_verdict_from_the_day_before_waits_from_the_morning_of_his_game(passes, now, seconds):
    passes["teams"] = [scratch.team(21, "applied")]
    passes["now"] = now
    known = datetime(2026, 12, 9, 23, 10, tzinfo=timezone.utc)
    passes["stands"] = flow.Standing("out", known, scratch.TIP)
    (point,) = answered(changed_at=known)
    assert point["value"] == seconds


def test_a_late_scratch_no_team_had_a_lineup_for(passes):
    passes["teams"] = [scratch.team(21, "skipped", "not_rostered"), scratch.team(22, "skipped", "locked")]
    assert answered() == []
    passes["claim"] = flow.Claim("done")
    assert answered() == []


def test_a_team_asked_about_again_fails_only_once_nothing_can_be_done(passes):
    passes["teams"] = [scratch.team(23, "failed", "read_failed"), scratch.team(24, "skipped", "busy")]
    assert answered() == []                         # there is another pass
    passes["then"] = scratch.TIP                    # his game tipped while this one ran
    (point,) = answered()
    assert said(point) == ("failed", "read_failed") and point["detail"]["teams"] == [23, 24]


def test_a_change_left_open_until_his_game_started(passes):
    passes["now"] = scratch.TIP
    assert answered() == []                         # it reached us too late to do anything
    passes["claim"] = flow.Claim("claimed", scratch.NOW, 2)
    assert answered() == []                         # every team was answered, and only the change's own mark was lost
    passes["claim"] = flow.Claim("claimed", scratch.NOW, 4, unfinished=True)
    (point,) = answered()
    assert said(point) == ("failed", "his game started first") and point["detail"]["tries"] == 4


def test_a_failure_is_kept_when_the_next_teams_answer_cannot_be_stored(passes, monkeypatch):
    def team_answered(req, team_id):
        if team_id == 22:
            raise RuntimeError("the database went away")
    monkeypatch.setattr(flow, "team_answered", team_answered)
    passes["teams"] = [scratch.team(21, "failed", "write_uncertain"), scratch.team(22, "planned")]
    (point,) = answered()                           # the next pass skips team 21
    assert said(point) == ("failed", "write_uncertain") and point["detail"]["teams"] == [21]


# ---- pickups ----------------------------------------------------------------------------


def settled(h, *, r=None, now=pickup.NOW):
    with recording() as points:
        pickup.execute(h, r, now)
    assert "Kawhi" not in str(points) and "Edwards" not in str(points)
    return of(points, "pickup.settled")


def test_a_pickup_made(h):
    pickup.arrange_day_before(h)
    (point,) = settled(h)
    assert said(point) == ("ok", None) and (point["subject"], point["labels"]) == ("scheduled", {"team": "21"})
    assert point["value"] == 300 and point["detail"] == {"pickup": 1, "attempts": 1}


def test_a_pickup_that_was_gone_is_a_normal_no(h):
    pickup.arrange_day_before(h)
    h.pool = {}
    (point,) = settled(h)
    assert said(point) == ("refused", "unavailable")


def test_a_pickup_put_off_has_not_ended(h):
    pickup.arrange_day_before(h)
    h.boards[None] = RuntimeError("espn 503")
    assert settled(h) == []


@pytest.mark.parametrize("waiting, expected", [
    (lambda h: h.pool.update({pickup.KAWHI: pickup.pool(status="WAIVERS")}), ("refused", "deadline: add_on_waivers")),
    (lambda h: h.boards.update({None: RuntimeError("espn 503")}), ("failed", "deadline: provider_error")),
])
def test_a_pickup_out_of_time_failed_unless_it_waited_for_something_normal(h, waiting, expected):
    pickup.arrange_day_before(h)
    waiting(h)
    (point,) = settled(h, r=pickup.row(deadline_at=pickup.NOW + timedelta(minutes=5)))
    assert said(point) == expected


def test_a_pickup_first_tried_too_late(h):
    pickup.arrange_day_before(h)
    (point,) = settled(h, r=pickup.row(deadline_at=pickup.NOW))
    assert said(point) == ("failed", "deadline")


@pytest.mark.parametrize("over, reason", [({"deadline_at": pickup.NOW}, "deadline"), ({"scoring_period_id": 1}, "day_passed")])
@pytest.mark.parametrize("put_off_for, outcome", [("add_on_waivers", "refused"), ("provider_error", "failed")])
def test_a_try_just_past_its_time_goes_by_what_it_was_put_off_for(h, over, reason, put_off_for, outcome):
    pickup.arrange_day_before(h)
    (point,) = settled(h, r=pickup.row(**over, put_off_for=put_off_for))
    assert said(point) == (outcome, f"{reason}: {put_off_for}")


def test_a_pickup_out_of_attempts(h):
    pickup.arrange_day_before(h)
    h.boards[None] = RuntimeError("espn 503")
    (point,) = settled(h, r=pickup.row(attempts=svc.MAX_ATTEMPTS))
    assert said(point) == ("failed", "max_attempts: provider_error")

    # ... and one whose attempts died, which the claim settled
    spent = pickup.row(status="failed", reason="max_attempts", detail="in_progress", attempts=svc.MAX_ATTEMPTS)
    with recording() as points:
        pickup.run(svc.ScheduledPickupService.attempt_claimed(spent, pickup.NOW))
    assert said(only(points, "pickup.settled")) == ("failed", "max_attempts")


def test_a_pickup_whose_write_never_showed(h):
    pickup.arrange_day_before(h)
    (point,) = settled(h, r=pickup.row(audit_id=1))
    assert said(point) == ("failed", "interrupted")


def test_a_pickup_that_is_another_attempts_now_is_left_to_it(h):
    pickup.arrange_day_before(h)
    h.pool, h.held = {}, False
    assert settled(h) == []


@pytest.mark.parametrize("over, by", [({}, "scheduled"), ({"made_by_autopilot": True}, "autopilot"),
                                      ({"lane_id": 4, "made_by_autopilot": True}, "lane")])
def test_whose_pickup_it_was(over, by):
    with recording() as points:
        svc._record(pickup.row(not_before_at=None, **over), pickup.NOW, svc.EXECUTED, None)
    assert points[0]["subject"] == by and "value" not in points[0]
