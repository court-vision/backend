"""
services.leagues.espn_transactions: ESPN's own list of a league's roster moves, parsed and kept.

The payload below has the shape ESPN answered with on a public points league of the
2025-26 season (`view=mTransactions2&scoringPeriodId=N`), every field kept and the ids made
up. The rules that decide which of these are Court Vision's own are the activity log's
(tests/unit/test_team_activity_service.py).
"""

import asyncio
from datetime import datetime, timezone

import pytest

from schemas.common import LeagueInfo
from services.leagues import espn_transactions as tx
from services.leagues.providers import http

pytestmark = pytest.mark.unit

TODAY = 40


def _raw(id, type, items, *, team=3, period=31, made=1763657313053, status="EXECUTED", **extra):
    return {"bidAmount": 0, "executionType": "CANCEL" if status == "CANCELED" else "EXECUTE", "id": id,
            "isActingAsTeamOwner": False, "isLeagueManager": False, "isPending": False, "items": items,
            "memberId": "{00000000-0000-0000-0000-000000000000}", "proposedDate": made, "rating": 0,
            "scoringPeriodId": period, "status": status, "teamId": team, "type": type, **extra}


def _item(type, player, frm, to, *, from_team=0, to_team=0):
    return {"fromLineupSlotId": frm, "fromTeamId": from_team, "isKeeper": False, "overallPickNumber": 0,
            "playerId": player, "toLineupSlotId": to, "toTeamId": to_team, "type": type}


def payload(*rows, period=31):
    return {"draftDetail": {"drafted": True, "inProgress": False}, "gameId": 2, "id": 993431466,
            "scoringPeriodId": period, "seasonId": 2026, "segmentId": 0, "status": {}, "transactions": list(rows)}


ADD_DROP = _raw("f63f2ee3", "FREEAGENT", [_item("ADD", 501, -1, 12, to_team=3),
                                          _item("DROP", 502, 11, -1, from_team=3)])
SET_AHEAD = _raw("9b270fb8", "FUTURE_ROSTER", [_item("LINEUP", 503, 2, 11), _item("LINEUP", 504, 11, 2)], period=33)
DROP_AND_SEAT = _raw("7154169c", "ROSTER", [_item("LINEUP", 505, 13, 3), _item("DROP", 506, 3, -1, from_team=3)])
WITHDRAWN = _raw("b8de4981", "WAIVER", [_item("ADD", 507, -1, -1, to_team=3), _item("DROP", 508, 12, -1, from_team=3)],
                 status="CANCELED", relatedTransactionId="920d1c7b")


def info(**over):
    return LeagueInfo(**{"league_id": 993431466, "team_name": "A team", "year": 2026, "espn_s2": "s2", "swid": "{me}",
                         "espn_team_id": 3, **over})


@pytest.fixture(autouse=True)
def _nothing_kept():
    tx.forget()
    yield
    tx.forget()


# ------------------------------- the parse ------------------------------- #


def test_a_day_s_transactions_are_read_as_espn_filed_them():
    add, ahead, both, withdrawn = tx.parse(payload(ADD_DROP, SET_AHEAD, DROP_AND_SEAT, WITHDRAWN))

    assert (add.id, add.team_id, add.scoring_period_id, add.type, add.status) == \
        ("f63f2ee3", 3, 31, "FREEAGENT", "EXECUTED")
    assert add.at == datetime(2025, 11, 20, 16, 48, 33, 53000, tzinfo=timezone.utc)
    # -1 is off the roster: an add comes from nowhere into a slot, a drop leaves one for nowhere
    assert add.items == (tx.Item("add", 501, None, 12), tx.Item("drop", 502, 11, None))
    assert (ahead.type, ahead.scoring_period_id) == ("FUTURE_ROSTER", 33)
    assert ahead.items == (tx.Item("lineup", 503, 2, 11), tx.Item("lineup", 504, 11, 2))
    assert [i.kind for i in both.items] == ["lineup", "drop"]
    assert (withdrawn.type, withdrawn.status) == ("WAIVER", "CANCELED")
    assert withdrawn.items[0] == tx.Item("add", 507, None, None)
    assert (withdrawn.related_id, add.related_id) == ("920d1c7b", None)       # the claim it took back


def test_an_item_of_a_kind_not_seen_yet_is_counted_not_kept():
    trade = _raw("t-1", "TRADE_ACCEPT", [_item("TRADE", 501, 3, 3, from_team=3, to_team=5),
                                         _item("DROP", 502, 12, -1, from_team=3), "junk",
                                         {"type": "ADD", "playerId": "five"}])
    [found] = tx.parse(payload(trade))
    assert (found.type, found.items, found.unread_items) == ("TRADE_ACCEPT", (tx.Item("drop", 502, 12, None),), 3)


@pytest.mark.parametrize("broken", [
    {**ADD_DROP, "id": None}, {**ADD_DROP, "teamId": "3"}, {**ADD_DROP, "scoringPeriodId": None},
    {**ADD_DROP, "proposedDate": "yesterday"}, {**ADD_DROP, "proposedDate": 10 ** 20}, "junk", None,
])
def test_a_row_missing_what_every_row_has_is_left_out_and_the_rest_stand(broken):
    assert [t.id for t in tx.parse(payload(broken, SET_AHEAD))] == ["9b270fb8"]


@pytest.mark.parametrize("body", [None, [], {}, {"transactions": None}, {"transactions": {"a": 1}}])
def test_a_day_with_nothing_filed_or_a_body_that_is_not_a_league_is_no_transactions(body):
    assert tx.parse(body) == ()


def test_a_row_without_items_or_a_type_is_kept_for_the_caller_to_judge():
    [found] = tx.parse(payload({k: v for k, v in ADD_DROP.items() if k not in ("items", "type", "status")}))
    assert (found.type, found.status, found.items) == ("", "", ())


# ------------------------------- the read ------------------------------- #


def espn(monkeypatch, days, *, down=()):
    """ESPN answering with `days` ({period: rows}); the periods in `down` fail. Returns the calls made."""
    calls = []

    async def provider_get(provider, url, *, params=None, cookies=None, timeout=None, **kw):
        calls.append((params["scoringPeriodId"], cookies["SWID"]))
        assert (provider, params["view"], url.endswith("/seasons/2026/segments/0/leagues/993431466")) == \
            ("espn", ["mTransactions2"], True)
        assert timeout == tx.READ_TIMEOUT_S
        if params["scoringPeriodId"] in down:
            raise RuntimeError("espn is down")
        return payload(*days.get(params["scoringPeriodId"], []), period=params["scoringPeriodId"])
    monkeypatch.setattr(http, "provider_get", provider_get)
    return calls


def clock(monkeypatch, start=1000.0):
    now = [start]
    monkeypatch.setattr(tx.time, "monotonic", lambda: now[0])
    return now


def test_a_window_s_days_are_each_one_read_with_the_team_s_cookies(monkeypatch):
    calls = espn(monkeypatch, {31: [ADD_DROP], 33: [SET_AHEAD]})

    found, read = asyncio.run(tx.read_days(info(), range(31, 34), today=TODAY))

    assert (sorted(t.id for t in found), read) == (["9b270fb8", "f63f2ee3"], True)
    assert sorted(calls) == [(31, "{me}"), (32, "{me}"), (33, "{me}")]


def test_days_before_the_season_are_not_asked_for(monkeypatch):
    calls = espn(monkeypatch, {})
    assert asyncio.run(tx.read_days(info(), [-1, 0, 1], today=TODAY)) == ([], True)
    assert calls == [(1, "{me}")]
    assert asyncio.run(tx.read_days(info(), [], today=TODAY)) == ([], True)


def test_a_day_is_kept_by_where_it_stands_against_today(monkeypatch):
    now = clock(monkeypatch)
    calls = espn(monkeypatch, {})
    days = [TODAY - 2, TODAY - 1, TODAY, TODAY + 1]

    def read():
        asyncio.run(tx.read_days(info(), days, today=TODAY))
        asked, calls[:] = sorted(p for p, _ in calls), []
        return asked

    assert read() == days
    now[0] += tx.TODAY_TTL_S - 1
    assert read() == []
    now[0] += 2                                    # today's, and yesterday's until ESPN's day turns
    assert read() == [TODAY - 1, TODAY]
    now[0] += tx.AHEAD_TTL_S
    assert read() == [TODAY - 1, TODAY, TODAY + 1]
    now[0] += tx.SETTLED_TTL_S
    assert read() == days


def test_a_day_that_can_still_change_is_read_again_once_the_league_has(monkeypatch):
    calls = espn(monkeypatch, {})
    days = [TODAY - 2, TODAY - 1, TODAY, TODAY + 1]

    def read(mark):
        asyncio.run(tx.read_days(info(), days, today=TODAY, mark=mark))
        asked, calls[:] = sorted(p for p, _ in calls), []
        return asked

    assert read("version 12") == days and read("version 12") == []
    assert read("version 13") == days[1:]                    # nothing is filed under a settled day any more


def test_what_one_account_read_is_never_handed_to_another(monkeypatch):
    calls = espn(monkeypatch, {31: [ADD_DROP]})
    asyncio.run(tx.read_days(info(), [31], today=TODAY))
    asyncio.run(tx.read_days(info(), [31], today=TODAY))
    asyncio.run(tx.read_days(info(swid="{them}"), [31], today=TODAY))
    assert calls == [(31, "{me}"), (31, "{them}")]


def test_a_day_that_fails_costs_only_itself_and_the_read_says_so(monkeypatch):
    espn(monkeypatch, {31: [ADD_DROP], 33: [SET_AHEAD]}, down=(32,))
    found, read = asyncio.run(tx.read_days(info(), [31, 32, 33], today=TODAY))
    assert (sorted(t.id for t in found), read) == (["9b270fb8", "f63f2ee3"], False)


def test_a_league_whose_read_just_failed_is_left_alone_for_a_while_but_keeps_what_was_read(monkeypatch):
    now = clock(monkeypatch)
    calls = espn(monkeypatch, {31: [ADD_DROP]}, down=(32,))
    asyncio.run(tx.read_days(info(), [31, 32], today=TODAY))
    calls.clear()

    found, read = asyncio.run(tx.read_days(info(), [31, 32], today=TODAY))
    assert ([t.id for t in found], read, calls) == (["f63f2ee3"], False, [])

    now[0] += tx.FAILED_PAUSE_S + 1
    asyncio.run(tx.read_days(info(), [31, 32], today=TODAY))
    assert calls == [(32, "{me}")]


def test_a_day_not_in_by_the_deadline_is_given_up_on(monkeypatch):
    monkeypatch.setattr(tx, "DEADLINE_S", 0.05)

    async def provider_get(provider, url, *, params=None, **kw):
        if params["scoringPeriodId"] == 32:
            await asyncio.sleep(5)
        return payload(ADD_DROP) if params["scoringPeriodId"] == 31 else payload()
    monkeypatch.setattr(http, "provider_get", provider_get)

    found, read = asyncio.run(tx.read_days(info(), [31, 32], today=TODAY))
    assert ([t.id for t in found], read) == (["f63f2ee3"], False)


def test_only_a_few_days_are_read_at_once(monkeypatch):
    live, most = [0], [0]

    async def provider_get(provider, url, **kw):
        live[0] += 1
        most[0] = max(most[0], live[0])
        await asyncio.sleep(0.01)
        live[0] -= 1
        return payload()
    monkeypatch.setattr(http, "provider_get", provider_get)

    asyncio.run(tx.read_days(info(), range(1, 15), today=TODAY))
    assert most[0] == tx.AT_ONCE


def test_the_days_kept_are_bounded(monkeypatch):
    monkeypatch.setattr(tx, "MAX_KEPT", 5)
    espn(monkeypatch, {})
    asyncio.run(tx.read_days(info(), range(1, 13), today=TODAY))
    assert len(tx._kept) <= 5
