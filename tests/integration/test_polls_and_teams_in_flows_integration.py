"""
Integration: migration 0083 (the polls, late scratches and Dime's teams as durable flows, step 5 of Backboard
row `restate-flows`) against the real schema.

When a verdict moved and when it was news; the two functions that say which of Dime's teams hear about a
player or a news item, by the bus's own rule (ops.dime_hears, and the trigger that records dime.news); the
ledger that has a late scratch answered once whichever road brings it; and what the migration takes over from
0067's ledger. Plus the rollback.
"""

import asyncio
import json
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import pytest

from cv_core.nba_calendar import nba_date_et
from db.base import db
from db.migrate import MIGRATIONS_DIR
from db.models.autopilot import Autopilot
from cv_core.db.models.nba.availability import PlayerAvailability
from cv_core.db.models.nba.games import Game
from cv_core.db.models.nba.teams import NBATeam
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from schemas.common import ApiStatus
from schemas.events import EventIn, EventsReq
from schemas.flows import ScratchedPlayer
from schemas.lineup_editor import LineupMoveResult, LineupReactData, LineupReactResp, LineupReactTeam
from services import event_jobs
from services import late_scratch_flow as flow
from services import late_scratch_service as late

pytestmark = [pytest.mark.integration]

FORWARD = (Path(MIGRATIONS_DIR) / "0083__polls_and_teams_in_flows.sql").read_text()
ROLLBACK = (Path(MIGRATIONS_DIR) / "0083__polls_and_teams_in_flows.rollback.sql").read_text()
# Other files roll these back and forward again: the bus's side as 0075 leaves it
DIME = (Path(MIGRATIONS_DIR) / "0075__events_only_when_due.sql").read_text()

WEMBY, CASTLE, FOX = 990041, 990042, 990043


def run(coro):
    return asyncio.run(coro)


def _now():
    return datetime.now(timezone.utc)


def one(sql, args=()):
    return db.execute_sql(sql, args).fetchone()[0]


def rows(sql, args=()):
    return [tuple(r) for r in db.execute_sql(sql, args).fetchall()]


@pytest.fixture(autouse=True)
def schema(integration_db):
    db.execute_sql(DIME)
    db.execute_sql("TRUNCATE ops.events RESTART IDENTITY CASCADE")
    db.execute_sql("TRUNCATE usr.autopilot RESTART IDENTITY CASCADE")
    for pid in (WEMBY, CASTLE, FOX):
        db.execute_sql("INSERT INTO nba.players (id, name, name_normalized, created_at, updated_at)"
                       " VALUES (%s, %s, %s, now(), now())", (pid, f"Test {pid}", f"test {pid}"))
    yield


@pytest.fixture
def user(integration_db):
    return User.create(email="flows5@courtvision.dev", clerk_user_id="user_flows5", created_at=_now())


def _team(user, name="Minomjep"):
    info = {"provider": "espn", "league_id": 552315826, "team_name": name, "year": 2027}
    return Team.create(user_id=user.user_id, team_identifier=f"552315826{name}", league_info=json.dumps(info))


def _dime(user, name, *players, listens=("late_scratch",), switch=False, paused=False, owner=None):
    """One of Dime's teams, with the roster it last read."""
    team, now = _team(user, name), _now()
    Autopilot.create(team_id=team.team_id, user_id=(owner or user).user_id, created_at=now, updated_at=now,
                     active_since=now, paused_at=now if paused else None, paused_by="user" if paused else None,
                     ai_rows=list(listens), autopilot=switch)
    for pid in players:
        db.execute_sql("INSERT INTO usr.autopilot_rosters (team_id, player_id) VALUES (%s, %s)", (team.team_id, pid))
    return team.team_id


def _news(*players, kind="injury", published=timedelta(minutes=10), n=[0]):
    n[0] += 1
    with db.atomic():
        item = one("INSERT INTO nba.news_items (source, source_item_id, headline, kind, published_at)"
                   " VALUES ('test_feed', %s, 'Wemby (ankle) questionable', %s, %s) RETURNING id",
                   (f"f{n[0]}", kind, _now() - published if published is not None else None))
        for pid in players:
            db.execute_sql("INSERT INTO nba.news_item_players (news_item_id, player_id, linked_by)"
                           " VALUES (%s, %s, 'espn_id')", (item, pid))
    return item


# ---- whom Dime's teams hear about --------------------------------------------------------------


@pytest.fixture
def teams(user):
    other = User.create(email="flows5b@courtvision.dev", clerk_user_id="user_flows5b", created_at=_now())
    return {"late scratches at AI": _dime(user, "A", WEMBY, CASTLE),
            "autopilot": _dime(user, "B", WEMBY, listens=(), switch=True),
            "below AI": _dime(user, "C", WEMBY, FOX, listens=("lineup",)),
            "paused": _dime(user, "D", WEMBY, FOX, paused=True),
            "changed hands": _dime(user, "E", WEMBY, FOX, owner=other)}


def test_the_teams_of_players_are_those_that_listen_as_ops_dime_hears_has_it(teams):
    got = rows("SELECT * FROM usr.dime_teams_of_players(%s)", ([WEMBY, CASTLE, FOX, 1],))
    assert got == sorted([(teams["late scratches at AI"], WEMBY), (teams["late scratches at AI"], CASTLE),
                          (teams["autopilot"], WEMBY)])
    for pid in (WEMBY, CASTLE, FOX, 1):
        assert one("SELECT ops.dime_hears(%s)", (pid,)) is any(p == pid for _, p in got)
    assert rows("SELECT * FROM usr.dime_teams_of_players(%s::integer[])", ([],)) == []


def test_the_teams_of_news_are_told_of_what_the_bus_records_for_dime(teams):
    heard = [_news(WEMBY, FOX), _news(CASTLE, WEMBY, kind="transaction")]
    ignored = [_news(FOX), _news(WEMBY, kind="performance"), _news(WEMBY, published=timedelta(hours=4)),
               _news(WEMBY, published=None), _news()]
    got = rows("SELECT * FROM usr.dime_teams_of_news(%s)", ([*heard, *ignored],))
    a, b = teams["late scratches at AI"], teams["autopilot"]
    assert got == sorted([(a, heard[0]), (b, heard[0]), (a, heard[1]), (b, heard[1])])
    recorded = rows("SELECT keys FROM ops.events WHERE kind = 'dime.news' ORDER BY id")
    assert sorted(i for (keys,) in recorded for i in keys["items"]) == heard


# ---- a late scratch, once ----------------------------------------------------------------------

CHANGED = datetime(2026, 12, 10, 22, 40, tzinfo=timezone.utc)
MOVE = LineupMoveResult(player_id=WEMBY, name="Victor Wembanyama", from_slot_id=0, from_slot="C", to_slot_id=12,
                        to_slot="BE", role="bench")


def _scratch(**over):
    return ScratchedPlayer(**{"player_id": WEMBY, "game_date": date(2026, 12, 10), "verdict": "out",
                              "changed_at": CHANGED, **over})


def test_a_change_is_claimed_once_let_go_of_by_its_holder_and_taken_again_after_its_lease(user):
    req = _scratch()
    held = flow.claim(req)
    assert (held.state, held.tries, held.unfinished) == ("claimed", 1, False) and flow.claim(req).state == "busy"
    # The same verdict changed again later that night is another change
    assert flow.claim(_scratch(changed_at=CHANGED + timedelta(minutes=5))).state == "claimed"

    flow.release(req, flow.Claim("claimed", held.at - timedelta(minutes=20)))      # not its holder (any more)
    assert flow.claim(req).state == "busy"
    flow.release(req, held)
    again = flow.claim(req)
    assert (again.state, again.tries, again.unfinished) == ("claimed", 2, True)

    # One whose process died is taken again once the lease has run out
    db.execute_sql("UPDATE usr.late_scratches SET claimed_at = now() - interval '16 minutes'")
    overtook = flow.claim(req)
    assert (overtook.state, overtook.tries, overtook.unfinished) == ("claimed", 3, True)
    flow.release(req, again)                                                       # overtaken: not its to let go of
    assert flow.claim(req).state == "busy"
    flow.close(req)
    flow.release(req, overtook)
    assert flow.claim(req).state == "done"


def test_a_change_whose_teams_have_their_answer_was_left_unfinished_only_if_it_was_let_go_of(user):
    req, team = _scratch(), _team(user, "A")
    held = flow.claim(req)
    flow.team_answered(req, team.team_id)
    db.execute_sql("UPDATE usr.late_scratches SET claimed_at = now() - interval '16 minutes'")   # its end was lost
    again = flow.claim(req)
    assert (again.tries, again.unfinished) == (held.tries + 1, False)
    flow.release(req, again)                                                        # another team still waits
    assert flow.claim(req).unfinished


def test_each_teams_answer_stays_with_the_change_and_goes_with_the_team(user):
    req, first, second = _scratch(), _team(user, "A"), _team(user, "B")
    flow.claim(req)
    for team_id in (first.team_id, second.team_id, second.team_id):
        flow.team_answered(req, team_id)
    assert flow.answered_teams(req) == {first.team_id, second.team_id}
    assert flow.answered_teams(_scratch(changed_at=CHANGED + timedelta(minutes=5))) == frozenset()
    Team.delete().where(Team.team_id == second.team_id).execute()
    assert flow.answered_teams(req) == {first.team_id}


@pytest.fixture
def tonight(monkeypatch):
    """Wemby is out for a game that tips in some hours, and the swap answers whatever `answers` says."""
    for abbrev in ("SAS", "OKC"):
        NBATeam.get_or_create(id=abbrev, defaults={"name": abbrev, "city": abbrev, "conference": "West",
                                                   "division": "Southwest"})
    night, changed = nba_date_et() + timedelta(days=1), _now().replace(microsecond=0) - timedelta(minutes=2)
    Game.create(game_id="0022600777", game_date=night, season="2026-27", home_team="SAS", away_team="OKC",
                start_time_et=time(20), status="scheduled")
    PlayerAvailability.create(player=WEMBY, game_date=night, game_id="0022600777", verdict="out",
                              previous_verdict="available", changed_at=changed)
    state = {"answers": [], "skips": [], "mailed": [], "night": night,
             "req": _scratch(game_date=night, changed_at=changed)}

    async def react(req, skip=frozenset()):
        state["skips"].append(set(skip))
        return LineupReactResp(status=ApiStatus.SUCCESS, message="ok", data=LineupReactData(
            player_id=req.player_id, verdict=req.verdict, teams=[t for t in state["answers"] if t.team_id not in skip]))

    async def send(req, team):
        state["mailed"].append(team.team_id)
        return True
    monkeypatch.setattr(late.LateScratchService, "react", staticmethod(react))
    monkeypatch.setattr(flow, "_send", send)
    return state


def _event(state, event_id=1):
    req = state["req"]
    change = {"player_id": req.player_id, "game_date": req.game_date.isoformat(), "verdict": req.verdict,
              "previous_verdict": "available", "changed_at": req.changed_at.isoformat()}
    return EventsReq(events=[EventIn(id=event_id, kind="verdict.reaction", keys={"changes": [change]})])


def test_the_flow_and_the_old_event_job_never_answer_a_team_twice(user, tonight):
    a, b = _team(user, "A").team_id, _team(user, "B").team_id
    swapped = LineupReactTeam(team_id=a, user_id=user.user_id, level="act", outcome="applied", moves=[MOVE])
    unread = LineupReactTeam(team_id=b, user_id=user.user_id, level="act", outcome="failed", reason="read_failed")
    tonight["answers"] = [swapped, unread]
    first = run(flow.answer(tonight["req"]))                              # the flow brings it: B's board won't read
    assert (first.outcome, first.teams, first.applied) == ("again", 1, 1) and first.due_at > _now()

    tonight["answers"][1] = swapped.model_copy(update={"team_id": b})
    second = run(event_jobs.late_scratch(_event(tonight)))                # then the bus does
    assert second.status == ApiStatus.SUCCESS and [r.teams for r in second.data.answered] == [1]
    assert tonight["skips"] == [set(), {a}] and tonight["mailed"] == [a, b]

    assert run(flow.answer(tonight["req"])).outcome == "known"
    assert run(event_jobs.late_scratch(_event(tonight, 2))).data.already_answered == 1
    assert tonight["mailed"] == [a, b] and len(tonight["skips"]) == 2


def test_a_change_the_table_has_moved_past_or_whose_game_tipped_calls_for_nothing(user, tonight):
    req = tonight["req"]
    PlayerAvailability.update(verdict="available", changed_at=_now()).where(PlayerAvailability.player == WEMBY).execute()
    assert run(flow.answer(req)).outcome == "superseded" and run(flow.answer(req)).outcome == "known"
    newer = PlayerAvailability.get(PlayerAvailability.player == WEMBY).changed_at
    Game.update(status="live").where(Game.game_id == "0022600777").execute()
    assert run(flow.answer(req.model_copy(update={"verdict": "available", "changed_at": newer}))).outcome == "known"
    assert tonight["skips"] == []


# ---- the migration -----------------------------------------------------------------------------


def test_what_0067_s_ledger_holds_is_taken_over(user):
    """A deploy in the middle of a night: a change answered before it, a team answered on one still open, and a
change nobody can read any more."""
    team = _team(user).team_id
    at = "2026-12-10T22:40:00+00:00"

    def change(pid, **over):
        return {"player_id": pid, "game_date": "2026-12-10", "verdict": "out", "changed_at": at, **over}
    event = one("SELECT ops.emit_event('verdict.reaction', %s::jsonb)", (json.dumps(
        {"changes": [change(WEMBY), change(CASTLE), change(FOX, changed_at="soon"), change(1)]}),))
    for item, answered in ((f"{WEMBY}:2026-12-10", True), (f"{CASTLE}:2026-12-10", False),
                           (f"{CASTLE}:2026-12-10:team:{team}", True), (f"{CASTLE}:2026-12-10:team:999999", True),
                           (f"{FOX}:2026-12-10", True)):
        db.execute_sql("INSERT INTO ops.event_answers (event_id, job, item, claimed_at, answered_at)"
                       " VALUES (%s, 'late-scratch', %s, now(), CASE WHEN %s THEN now() END)", (event, item, answered))
    for _ in range(2):      # safe to run again
        db.execute_sql(FORWARD)
        assert rows("SELECT player_id, changed_at, verdict, answered_at IS NOT NULL FROM usr.late_scratches"
                    " ORDER BY player_id") == [(WEMBY, CHANGED, "out", True), (CASTLE, CHANGED, "out", False)]
        assert rows("SELECT player_id, team_id FROM usr.late_scratch_teams") == [(CASTLE, team)]
    assert flow.claim(_scratch()).state == "done"
    assert flow.claim(_scratch(player_id=CASTLE)).state == "busy"
    assert flow.answered_teams(_scratch(player_id=CASTLE)) == {team}


def test_a_change_without_a_time_of_its_own_is_taken_over_by_its_event_s(user, tonight):
    """As the event job reads one: brought again after the deploy, it was answered."""
    team, req = _team(user).team_id, tonight["req"]
    day = req.game_date.isoformat()
    keys = {"changes": [{"player_id": WEMBY, "game_date": day, "verdict": "out"},
                        {"player_id": CASTLE, "game_date": day, "verdict": "out", "changed_at": None}]}
    event = one("SELECT ops.emit_event('verdict.reaction', %s::jsonb)", (json.dumps(keys),))
    for item in (f"{WEMBY}:{day}", f"{CASTLE}:{day}", f"{CASTLE}:{day}:team:{team}"):
        db.execute_sql("INSERT INTO ops.event_answers (event_id, job, item, claimed_at, answered_at)"
                       " VALUES (%s, 'late-scratch', %s, now(), now())", (event, item))
    db.execute_sql(FORWARD)
    at = one("SELECT at FROM ops.events WHERE id = %s", (event,))
    assert rows("SELECT player_id, changed_at FROM usr.late_scratches ORDER BY player_id") == [(WEMBY, at), (CASTLE, at)]
    assert rows("SELECT player_id, changed_at, team_id FROM usr.late_scratch_teams") == [(CASTLE, at, team)]
    again = run(event_jobs.late_scratch(EventsReq(events=[EventIn(id=event, kind="verdict.reaction", keys=keys, at=at)])))
    assert again.data.already_answered == 2 and tonight["mailed"] == [] and tonight["skips"] == []


def test_0083_rollback_and_forward(teams):
    def there():
        return (one("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'nba' AND"
                    " table_name = 'player_availability' AND column_name IN ('moved_at', 'news_at')"),
                one("SELECT count(*) FROM pg_indexes WHERE indexname IN"
                    " ('player_availability_moved_at', 'player_availability_news_at')"),
                one("SELECT count(*) FROM pg_class WHERE relname IN"
                    " ('late_scratches', 'late_scratch_teams', 'settings_saves')"),
                one("SELECT count(*) FROM pg_proc WHERE proname IN ('dime_teams_of_players', 'dime_teams_of_news')"))
    assert there() == (2, 2, 3, 2)
    try:
        db.execute_sql(ROLLBACK)
        assert there() == (0, 0, 0, 0)
        assert one("SELECT ops.dime_hears(%s)", (WEMBY,)) is True       # the bus's own rule stands
    finally:
        db.execute_sql(FORWARD)
    assert there() == (2, 2, 3, 2)
    assert len(rows("SELECT * FROM usr.dime_teams_of_players(%s)", ([WEMBY],))) == 2
