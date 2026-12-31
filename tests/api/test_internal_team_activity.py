"""
GET /v1/internal/teams/{id}/activity over the test app.

The rules behind the log are services.desks.team_activity_service's
(tests/unit/test_team_activity_service.py, and the read in
tests/integration/test_team_activity_integration.py); here the route is checked for the team
it asks for, its window and cap, its envelope, and the shape the frontend generates its
types from. A team that isn't the caller's is tests/api/test_ownership.py's.
"""

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from schemas.common import ApiStatus
from schemas.scheduled_pickup import ScheduledPickup, ScheduledPickupPlayer
from schemas.stream_lane import StreamLaneEvent
from schemas.team_activity import (
    ActivityCheckin,
    ActivityEmail,
    ActivityEntry,
    ActivityEspn,
    ActivityMove,
    ActivityWrite,
    TeamActivityData,
    TeamActivityResp,
)
from services.desks import team_activity_service as svc

DAY = date(2026, 11, 19)
NOW = datetime(2026, 11, 20, 3, 0, tzinfo=timezone.utc)


@pytest.fixture
def owned(monkeypatch):
    from api import deps
    from services.accounts import user_sync_service
    user = MagicMock()
    user.user_id = 42
    monkeypatch.setattr(user_sync_service.UserSyncService, "get_or_create_user", staticmethod(lambda c, e: user))
    monkeypatch.setattr(deps, "ensure_team_owned",
                        lambda team_id, user_id: SimpleNamespace(team_id=team_id, user_id_id=user_id))


def _log() -> TeamActivityResp:
    at = NOW - timedelta(hours=1)
    entries = [
        ActivityEntry(id="w:812", at=at, nba_date=DAY, by="auto_lineup", kind="write", write=ActivityWrite(
            audit_id=812, kind="lineup", status="applied", emailed=True,
            moves=[ActivityMove(player_id=501, nba_player_id=1501, name="Ayo Dosunmu", action="start",
                                from_slot="BE", to_slot="UT", note="vs LAL")])),
        ActivityEntry(id="p:44", at=at, nba_date=DAY, by="stream_lane", kind="pickup", pickup=ScheduledPickup(
            id=44, team_id=7, scoring_period_id=31, nba_date=DAY, status="executed",
            add=ScheduledPickupPlayer(player_id=501, name="Ayo Dosunmu", team="CHI"),
            not_before_at=at, created_at=at, executed_at=at, lane_id=3)),
        ActivityEntry(id="l:9", at=at, nba_date=DAY, by="stream_lane", kind="lane", spot="Kyle Anderson",
                      lane_event=StreamLaneEvent(id=9, action="keep", created_at=at)),
        ActivityEntry(id="c:31", at=at, nba_date=DAY, by="dime", kind="checkin", conversation_id=91,
                      checkin=ActivityCheckin(checkin_id=31, kind="morning", state="done", decisions=4, changes=1,
                                              sent=1)),
        ActivityEntry(id="e:abc", at=at, nba_date=DAY, by="alerts", kind="email",
                      email=ActivityEmail(type="lineup_alert", moves=2, unfilled=1)),
    ]
    return TeamActivityResp(status=ApiStatus.SUCCESS, message="Team activity retrieved", data=TeamActivityData(
        team_id=7, as_of=NOW, since=NOW - timedelta(days=7), entries=entries, more=False))


def _stub(monkeypatch):
    calls = []

    async def fake(team, **kwargs):
        calls.append((team.team_id, team.user_id, kwargs))
        return _log()
    monkeypatch.setattr(svc.TeamActivityService, "for_team", staticmethod(fake))
    return calls


@pytest.mark.api
def test_the_log_is_read_for_the_owned_team_over_a_week(authed_client, owned, monkeypatch):
    calls = _stub(monkeypatch)

    r = authed_client.get("/v1/internal/teams/7/activity")

    assert r.status_code == 200
    assert calls == [(7, 42, {"days": svc.DEFAULT_DAYS, "limit": svc.DEFAULT_LIMIT, "espn": False})]
    body = r.json()
    assert (body["status"], body["data"]["team_id"], body["data"]["more"]) == ("success", 7, False)
    assert [(e["id"], e["by"], e["kind"]) for e in body["data"]["entries"]] == [
        ("w:812", "auto_lineup", "write"), ("p:44", "stream_lane", "pickup"), ("l:9", "stream_lane", "lane"),
        ("c:31", "dime", "checkin"), ("e:abc", "alerts", "email"),
    ]


@pytest.mark.api
def test_every_entry_carries_every_slot_so_the_desk_reads_the_one_that_is_set(authed_client, owned, monkeypatch):
    _stub(monkeypatch)

    entries = authed_client.get("/v1/internal/teams/7/activity").json()["data"]["entries"]

    for entry in entries:
        slots = {k: entry[k] for k in ("write", "pickup", "lane_event", "checkin", "email", "espn")}
        assert [k for k, v in slots.items() if v is not None] == [
            {"write": "write", "pickup": "pickup", "lane": "lane_event", "checkin": "checkin",
             "email": "email"}[entry["kind"]]]
    write = entries[0]["write"]
    assert (write["emailed"], write["trigger"], write["error"]) == (True, None, None)
    assert write["moves"] == [{"player_id": 501, "nba_player_id": 1501, "name": "Ayo Dosunmu", "action": "start",
                               "from_slot": "BE", "to_slot": "UT", "note": "vs LAL"}]
    assert entries[3]["conversation_id"] == 91
    assert [e["spot"] for e in entries] == [None, None, "Kyle Anderson", None, None]
    assert entries[0]["at"].endswith(("Z", "+00:00"))


@pytest.mark.api
def test_the_window_and_the_cap_are_the_caller_s_within_bounds(authed_client, owned, monkeypatch):
    calls = _stub(monkeypatch)

    assert authed_client.get("/v1/internal/teams/7/activity?days=14&limit=200").status_code == 200
    assert calls == [(7, 42, {"days": 14, "limit": 200, "espn": False})]
    for query in ("days=0", "days=15", "limit=0", "limit=201", "days=soon", "espn=perhaps"):
        assert authed_client.get(f"/v1/internal/teams/7/activity?{query}").status_code == 422
    assert len(calls) == 1


@pytest.mark.api
def test_espn_s_side_is_the_caller_s_to_ask_for(authed_client, owned, monkeypatch):
    calls = _stub(monkeypatch)

    assert authed_client.get("/v1/internal/teams/7/activity?espn=true").status_code == 200
    assert calls == [(7, 42, {"days": svc.DEFAULT_DAYS, "limit": svc.DEFAULT_LIMIT, "espn": True})]


@pytest.mark.api
def test_a_move_made_on_espn_is_an_entry_of_its_own_kind(authed_client, owned, monkeypatch):
    at = NOW - timedelta(hours=2)

    async def fake(team, **kwargs):
        log = _log()
        log.data.espn_read = True
        log.data.entries.append(ActivityEntry(
            id="x:f63f2ee3", at=at, nba_date=DAY, by="espn", kind="espn", espn=ActivityEspn(
                transaction_id="f63f2ee3", how="free_agent",
                moves=[ActivityMove(player_id=501, nba_player_id=1501, name="Ayo Dosunmu", action="add", to_slot="BE"),
                       ActivityMove(player_id=502, name="Kyle Anderson", action="drop", from_slot="UT")])))
        return log
    monkeypatch.setattr(svc.TeamActivityService, "for_team", staticmethod(fake))

    data = authed_client.get("/v1/internal/teams/7/activity?espn=true").json()["data"]

    assert data["espn_read"] is True
    entry = data["entries"][-1]
    assert (entry["id"], entry["by"], entry["kind"], entry["write"]) == ("x:f63f2ee3", "espn", "espn", None)
    assert entry["espn"] == {"transaction_id": "f63f2ee3", "how": "free_agent", "moves": [
        {"player_id": 501, "nba_player_id": 1501, "name": "Ayo Dosunmu", "action": "add", "from_slot": None,
         "to_slot": "BE", "note": None},
        {"player_id": 502, "nba_player_id": None, "name": "Kyle Anderson", "action": "drop", "from_slot": "UT",
         "to_slot": None, "note": None}]}


@pytest.mark.api
def test_the_route_reads_stored_rows_only(authed_client, owned, monkeypatch):
    """No provider read unless asked: the real service runs over an empty read and never loads credentials."""
    from api import deps
    seen = []

    def read(team_id, since, facts):
        seen.append(team_id)
        return svc.Found()
    monkeypatch.setattr(svc, "_read", read)
    monkeypatch.setattr(svc, "run_db", deps.run_db)      # which takes no connection here (conftest.py)
    monkeypatch.setattr(deps, "load_owned_league_info", MagicMock(side_effect=AssertionError("no credentials")))

    r = authed_client.get("/v1/internal/teams/7/activity")

    assert r.status_code == 200
    assert seen == [7]
    assert (r.json()["data"]["entries"], r.json()["data"]["espn_read"]) == ([], None)
