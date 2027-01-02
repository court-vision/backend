"""
services.desks.team_activity_service without Postgres: the rules that turn a team's stored rows
into its log (`entries_of`). What made a write, which rows a pickup stands for, which lane
events are a pickup's echo, when an in-flight write is listed, where an email goes, and the
order and the cap. The read itself is tests/integration/test_team_activity_integration.py.
ESPN's side: which of ESPN's transactions are ours (`is_ours`), what a move made on ESPN
itself becomes, and which of ESPN's days the service asks for (`for_team` with `espn`).
"""

import asyncio
import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from services.desks import team_activity_service as svc
from services.leagues.espn_transactions import Item, Transaction
from services.sports import Basketball, Football

pytestmark = pytest.mark.unit

DAY = date(2026, 11, 19)
NOW = datetime(2026, 11, 20, 3, 0, tzinfo=timezone.utc)
BE, UT, IR = 12, 11, 13


def ago(minutes):
    return NOW - timedelta(minutes=minutes)


def write(id, source, *, kind="lineup", status="applied", moves=None, at=None, error=None, nba_date=DAY,
          trigger=None, period=None):
    return SimpleNamespace(id=id, source=source, kind=kind, status=status, moves=moves or [], error=error,
                           nba_date=nba_date, created_at=at or ago(60), trigger_player_id=trigger,
                           scoring_period_id=period)


def start(player_id, note="vs LAL · 7:30 PM"):
    return {"player_id": player_id, "from_slot_id": BE, "to_slot_id": UT, "role": "start", "note": note}


def pickup(id, *, status="executed", lane_id=None, by_dime=False, audit_id=None, lineup_audit_id=None, at=None,
           claim_id=None):
    at = at or ago(30)
    return SimpleNamespace(
        id=id, team_id=7, add_player_id=501, add_name="Ayo Dosunmu", add_team="CHI", drop_player_id=502,
        drop_name="Kyle Anderson", drop_team="MIA", scoring_period_id=31, nba_date=DAY, not_before_at=at,
        deadline_at=None, next_attempt_at=None, attempts=1, status=status,
        reason="add_unavailable" if status == "skipped" else None, detail=None, audit_id=audit_id,
        lineup_audit_id=lineup_audit_id, seated_slot_id=UT if status == "executed" else None, created_at=ago(600),
        updated_at=at, executed_at=at if status == "executed" else None, lane_id=lane_id, made_by_autopilot=by_dime,
        claim_id=claim_id)


def lane_event(id, action, *, pickup_id=None, at=None, reason=None):
    return SimpleNamespace(id=id, lane_id=3, scoring_period_id=31, nba_date=DAY, action=action, add_player_id=None,
                           add_name=None, drop_player_id=None, drop_name=None, projected_player_id=None,
                           projected_name=None, reason=reason, detail=None, pickup_id=pickup_id,
                           created_at=at or ago(45))


def checkin(id, *, kind="morning", state="done", started=None, finished=None, conversation=91, manual=False,
            reason=None):
    started = started or ago(120)
    return SimpleNamespace(id=id, kind=kind, state=state, manual=manual, reason=reason, nba_date=DAY,
                           started_at=started, finished_at=finished, conversation_id_id=conversation)


def email(id, type, *, day=DAY, data=None, at=None, status="sent"):
    at = (at or ago(50)).replace(tzinfo=None)                    # the log keeps naive UTC
    return SimpleNamespace(id=id, notification_type=type, notification_date=day, status=status,
                           alert_data=json.dumps(data) if data is not None else None, sent_at=at, created_at=at)


def log(**rows):
    entries, _ = svc.entries_of(svc.Found(**rows), now=NOW)
    return entries


def ids(entries):
    return [e.id for e in entries]


# ------------------------------- writes ------------------------------- #


def test_a_write_says_what_made_it():
    made = log(writes=[write(1, "manual"), write(2, "auto"), write(3, "availability"), write(4, "daily_actions"),
                       write(5, "autopilot")])
    assert {e.id: e.by for e in made} == {"w:1": "you", "w:2": "auto_lineup", "w:3": "late_scratch",
                                          "w:4": "daily_actions", "w:5": "dime"}
    assert all(e.kind == "write" and e.nba_date == DAY for e in made)


def test_a_lineup_move_is_named_from_nba_players_and_its_slots_spelled():
    [entry] = log(writes=[write(1, "auto", moves=[start(501), {"player_id": 502, "from_slot_id": UT,
                                                               "to_slot_id": IR, "role": "bench", "note": "OUT"}])],
                  names={501: (1501, "Ayo Dosunmu")})
    first, second = entry.write.moves
    assert (first.name, first.nba_player_id, first.action, first.from_slot, first.to_slot) == \
        ("Ayo Dosunmu", 1501, "start", "BE", "UT")
    assert first.note == "vs LAL · 7:30 PM"
    # A player nba.players doesn't know keeps his ESPN id for a name rather than vanishing
    assert (second.name, second.nba_player_id, second.to_slot, second.note) == ("502", None, "IR", "OUT")


def test_an_add_and_drop_keep_the_names_the_row_stored():
    [entry] = log(writes=[write(1, "manual", kind="transaction",
                                moves=[{"player_id": 501, "action": "add", "name": "Ayo Dosunmu"},
                                       {"player_id": 502, "action": "drop", "name": "Kyle Anderson"}])])
    assert [(m.action, m.name, m.from_slot) for m in entry.write.moves] == [("add", "Ayo Dosunmu", None),
                                                                           ("drop", "Kyle Anderson", None)]


def test_a_move_the_log_cannot_word_is_dropped_not_guessed():
    [entry] = log(writes=[write(1, "manual", moves=[{"player_id": 501, "role": "teleport"}, "junk", start(502)])])
    assert [m.player_id for m in entry.write.moves] == [502]


def test_a_refusal_keeps_its_reason_and_a_success_carries_none():
    refused, fine = log(writes=[write(1, "manual", status="rejected", error="ROSTER_LOCKED", at=ago(5)),
                                write(2, "manual", error="left over", at=ago(9))])
    assert (refused.write.status, refused.write.error) == ("rejected", "ROSTER_LOCKED")
    assert fine.write.error is None


def test_a_late_scratch_names_the_player_whose_status_changed():
    [entry] = log(writes=[write(1, "availability", trigger=2544)], triggers={2544: "LeBron James"})
    assert entry.write.trigger == "LeBron James"


def test_a_write_dime_made_opens_the_check_in_that_made_it():
    dime, mine = log(writes=[write(5, "autopilot", at=ago(5)), write(6, "manual", at=ago(9))], conversations={5: 91})
    assert (dime.by, dime.conversation_id) == ("dime", 91)
    assert mine.conversation_id is None


def test_an_automation_that_found_nothing_to_change_is_listed_as_that():
    [entry] = log(writes=[write(1, "auto", status="noop")])
    assert (entry.by, entry.write.status, entry.write.moves) == ("auto_lineup", "noop", [])


def test_a_write_still_in_flight_waits_and_one_that_never_finished_says_so():
    young = write(1, "manual", status="failed", error=svc.IN_FLIGHT, at=ago(1))
    old = write(2, "manual", status="failed", error=svc.IN_FLIGHT, at=ago(30))
    [entry] = log(writes=[young, old])
    assert (entry.id, entry.write.status, entry.write.error) == ("w:2", "failed", "in_flight")


def test_a_source_the_log_does_not_know_is_left_out():
    assert log(writes=[write(1, "mystery")]) == []


# ------------------------------- pickups ------------------------------- #


def test_a_pickup_is_the_entry_and_its_own_writes_are_not_listed_again():
    made = log(writes=[write(10, "scheduled", kind="transaction"), write(11, "scheduled"), write(12, "manual")],
               pickups=[pickup(4, audit_id=10, lineup_audit_id=11)])
    assert ids(made) == ["p:4", "w:12"]
    assert (made[0].by, made[0].kind, made[0].pickup.status, made[0].pickup.seated_slot) == \
        ("scheduled_pickup", "pickup", "executed", "UT")


def test_a_pickup_dime_scheduled_hides_its_autopilot_writes_too():
    made = log(writes=[write(10, "autopilot", kind="transaction"), write(11, "autopilot"),
                       write(12, "autopilot", at=ago(90))],
               pickups=[pickup(4, by_dime=True, audit_id=10, lineup_audit_id=11)])
    assert ids(made) == ["p:4", "w:12"]            # the write no pickup names is still Dime's own
    assert made[0].by == "dime"


def test_a_lane_s_pickup_is_the_lane_s_even_when_dime_steers_the_lane():
    [entry] = log(pickups=[pickup(4, lane_id=3, by_dime=True)])
    assert (entry.by, entry.pickup.lane_id) == ("stream_lane", 3)


@pytest.mark.parametrize("status", ["skipped", "failed", "expired"])
def test_a_pickup_that_did_not_go_through_is_listed_with_why(status):
    [entry] = log(pickups=[pickup(4, status=status)])
    assert entry.pickup.status == status
    assert entry.at == ago(30)                     # no executed_at: when it settled


@pytest.mark.parametrize("status", ["pending", "cancelled"])
def test_a_pending_or_cancelled_pickup_is_not_activity_but_still_owns_its_writes(status):
    assert log(writes=[write(10, "autopilot", status="failed", error="boom")],
               pickups=[pickup(4, status=status, audit_id=10)]) == []


def test_a_pickup_carries_the_nba_ids_the_read_found():
    [entry] = log(pickups=[pickup(4)], names={501: (1501, "Ayo Dosunmu"), 502: (None, "Kyle Anderson")})
    assert (entry.pickup.add.nba_player_id, entry.pickup.drop.nba_player_id) == (1501, None)


# ------------------------------- lanes ------------------------------- #


def test_a_lane_s_switch_is_its_pickup_and_the_rest_of_its_history_is_listed():
    made = log(lane_events=[lane_event(1, "started", at=ago(300)), lane_event(2, "switch", pickup_id=4),
                            lane_event(3, "keep", at=ago(20)), lane_event(5, "paused", at=ago(10), reason="no_adds")],
               pickups=[pickup(4, lane_id=3)])
    assert ids(made) == ["l:5", "l:3", "p:4", "l:1"]
    assert all(e.by == "stream_lane" for e in made)
    assert made[0].lane_event.reason == "no_adds"


def test_a_lane_s_entries_name_the_spot_it_streams():
    made = log(lane_events=[lane_event(3, "keep", at=ago(20))], pickups=[pickup(4, lane_id=3), pickup(5, at=ago(90))],
               lanes={3: "Kyle Anderson"})
    assert [(e.id, e.spot) for e in made] == [("l:3", "Kyle Anderson"), ("p:4", "Kyle Anderson"), ("p:5", None)]


def test_a_blocked_event_that_repeats_a_listed_pickup_is_left_out():
    made = log(lane_events=[lane_event(6, "blocked", pickup_id=4, at=ago(29)),
                            lane_event(7, "blocked", at=ago(15), reason="missed")],
               pickups=[pickup(4, status="failed", lane_id=3)])
    assert ids(made) == ["l:7", "p:4"]


def test_a_blocked_event_stays_when_its_pickup_is_not_listed():
    made = log(lane_events=[lane_event(6, "blocked", pickup_id=4)], pickups=[pickup(4, status="cancelled", lane_id=3)])
    assert ids(made) == ["l:6"]
    assert made[0].lane_event.pickup_status == "cancelled"


# ------------------------------- Dime's check-ins ------------------------------- #


def test_a_check_in_is_listed_when_it_ended_with_its_calls_counted():
    done = checkin(31, started=ago(120), finished=ago(117))
    missed = checkin(32, kind="pre_lock", state="missed", started=ago(40), conversation=None, reason="window_closed")
    made = log(checkins=[done, missed, checkin(33, state="running", started=ago(1))],
               tallies={31: {"decisions": 4, "changes": 1, "sent": 1, "events": []}})
    assert ids(made) == ["c:32", "c:31"]
    first = made[1]
    assert (first.by, first.at, first.conversation_id) == ("dime", ago(117), 91)
    assert (first.checkin.kind, first.checkin.decisions, first.checkin.changes, first.checkin.sent) == \
        ("morning", 4, 1, 1)
    assert (made[0].checkin.state, made[0].checkin.reason, made[0].conversation_id, made[0].checkin.decisions) == \
        ("missed", "window_closed", None, 0)


# ------------------------------- emails ------------------------------- #


def test_auto_lineup_s_summary_email_marks_that_day_s_write_and_is_not_an_entry():
    yesterday = DAY - timedelta(days=1)
    made = log(writes=[write(1, "auto", at=ago(60)), write(2, "auto", nba_date=yesterday, at=ago(1500))],
               emails=[email("a", "auto_lineup")])
    assert ids(made) == ["w:1", "w:2"]
    assert [e.write.emailed for e in made] == [True, False]


def test_an_auto_lineup_email_with_no_write_to_mark_is_its_own_entry():
    made = log(writes=[write(1, "auto", status="noop")], emails=[email("a", "auto_lineup", data={"moves": [1, 2]})])
    assert ids(made) == ["e:a", "w:1"]
    sent = made[0]
    assert (sent.by, sent.email.type, sent.email.moves) == ("auto_lineup", "auto_lineup", 2)


def test_a_lineup_alert_email_counts_what_it_named():
    [entry] = log(emails=[email("b", "lineup_alert", data={"moves": [{}, {}, {}], "unfilled": [{}],
                                                           "outcome": "rejected", "reason": "ROSTER_LOCKED"})])
    assert (entry.by, entry.kind, entry.nba_date) == ("alerts", "email", DAY)
    assert (entry.email.moves, entry.email.unfilled, entry.email.outcome, entry.email.reason) == \
        (3, 1, "rejected", "ROSTER_LOCKED")
    assert entry.at == ago(50)                     # the log's naive time read as UTC


@pytest.mark.parametrize("raw", [None, "not json", "[1, 2]", '{"moves": "many", "unfilled": true}'])
def test_an_email_whose_details_cannot_be_read_is_still_listed(raw):
    row = email("b", "lineup_alert")
    row.alert_data = raw
    [entry] = log(emails=[row])
    assert (entry.email.moves, entry.email.unfilled, entry.email.outcome) == (0, 0, None)


def test_only_emails_that_went_out_are_listed():
    assert log(emails=[email("b", "lineup_alert", status="skipped"), email("c", "weekly_digest")]) == []


# ------------------------------- rows it can't say ------------------------------- #


def test_a_row_the_schema_does_not_know_is_left_out_and_the_rest_of_the_log_stands():
    made = log(writes=[write(1, "manual", status="half_applied", at=ago(5)), write(2, "manual", at=ago(9)),
                       write(3, "auto", kind="trade", at=ago(11))],
               pickups=[pickup(4, at=ago(30))],
               lane_events=[lane_event(5, "rerouted", at=ago(20)), lane_event(6, "keep", at=ago(25))],
               checkins=[checkin(31, kind="halftime", started=ago(40)), checkin(32, started=ago(50))])
    assert ids(made) == ["w:2", "l:6", "p:4", "c:32"]


def test_an_email_never_marks_a_write_that_was_left_out():
    made = log(writes=[write(1, "auto", kind="trade")], emails=[email("a", "auto_lineup")])
    assert ids(made) == ["e:a"]


# ------------------------------- ESPN's side ------------------------------- #

PERIOD = 31


def item(kind, player_id, frm=None, to=None):
    return Item(kind=kind, player_id=player_id, from_slot_id=frm, to_slot_id=to)


def espn(id, items, *, type="FREEAGENT", status="EXECUTED", at=None, period=PERIOD, related=None):
    return Transaction(id=id, team_id=4, at=at or ago(60), scoring_period_id=period, type=type, status=status,
                       items=tuple(items), related_id=related)


ADD_DROP = [item("add", 501, None, BE), item("drop", 502, UT, None)]
OUR_ADD_DROP = [{"player_id": 501, "action": "add", "name": "Ayo Dosunmu"},
                {"player_id": 502, "action": "drop", "name": "Kyle Anderson"}]


def test_a_move_made_on_espn_is_a_line_of_its_own():
    [entry] = log(espn=[espn("t-1", ADD_DROP, at=ago(20))], espn_days={PERIOD: DAY},
                  names={501: (1501, "Ayo Dosunmu"), 502: (1502, "Kyle Anderson")})
    assert (entry.id, entry.by, entry.kind, entry.at, entry.nba_date) == ("x:t-1", "espn", "espn", ago(20), DAY)
    assert (entry.espn.transaction_id, entry.espn.how) == ("t-1", "free_agent")
    add, drop = entry.espn.moves
    assert (add.action, add.name, add.nba_player_id, add.from_slot, add.to_slot) == \
        ("add", "Ayo Dosunmu", 1501, None, "BE")
    assert (drop.action, drop.name, drop.from_slot, drop.to_slot) == ("drop", "Kyle Anderson", "UT", None)


def test_a_move_court_vision_sent_is_on_espn_s_list_too_and_stays_one_line():
    ours = write(1, "manual", kind="transaction", moves=OUR_ADD_DROP, at=ago(20))
    made = log(writes=[ours], espn=[espn("t-1", ADD_DROP, at=ago(20) + timedelta(seconds=4))])
    assert ids(made) == ["w:1"]


def test_a_write_minutes_away_does_not_claim_an_espn_move():
    ours = write(1, "manual", kind="transaction", moves=OUR_ADD_DROP, at=ago(30))
    made = log(writes=[ours], espn=[espn("t-1", ADD_DROP, at=ago(20))])
    assert ids(made) == ["x:t-1", "w:1"]


def test_a_write_claims_only_the_players_it_names():
    ours = write(1, "manual", kind="transaction", moves=OUR_ADD_DROP[:1], at=ago(20))
    made = log(writes=[ours], espn=[espn("t-1", ADD_DROP, at=ago(20))])
    assert ids(made) == ["x:t-1", "w:1"]


@pytest.mark.parametrize("status", ["rejected", "failed", "noop"])
def test_a_write_that_did_not_go_through_claims_nothing(status):
    ours = write(1, "manual", kind="transaction", status=status, moves=OUR_ADD_DROP, at=ago(20))
    made = log(writes=[ours], espn=[espn("t-1", ADD_DROP, at=ago(20) + timedelta(seconds=4))])
    assert "x:t-1" in ids(made)


def test_a_pickup_s_own_writes_claim_espn_s_record_of_it():
    # The pickup is the entry and its writes are hidden, yet they are what ESPN recorded
    add = write(1, "scheduled", kind="transaction", moves=OUR_ADD_DROP, at=ago(30))
    seat = write(2, "scheduled", moves=[start(501)], at=ago(30), period=PERIOD)
    made = log(writes=[add, seat], pickups=[pickup(4, audit_id=1, lineup_audit_id=2, at=ago(30))],
               espn=[espn("t-1", ADD_DROP, at=ago(30)),
                     espn("t-2", [item("lineup", 501, BE, UT)], type="ROSTER", at=ago(30))])
    assert ids(made) == ["p:4"]


def test_a_waiver_claim_is_its_pickup_s_line_from_the_evening_it_went_in():
    # Dime's pickups write under its own source, and a claim taken back leaves two writes the pickup doesn't name
    writes = [write(i, source, kind=kind, moves=OUR_ADD_DROP, at=ago(300))
              for i, (source, kind) in enumerate([("scheduled", "claim"), ("autopilot", "claim"), ("autopilot", "claim_cancel")])]
    assert log(writes=writes, pickups=[pickup(4, status="pending", claim_id="c-1")]) == []
    # ESPN gives him to the team overnight, in a row that names the claim
    won = espn("t-1", ADD_DROP, type="WAIVER", at=ago(60), related="c-1")
    assert ids(log(writes=writes, pickups=[pickup(4, claim_id="c-1")], espn=[won])) == ["p:4"]


@pytest.mark.parametrize("related", [None, "c-2"])
def test_a_waiver_claim_made_on_espn_is_espn_s_line(related):
    # ... though a claim of ours on the same two went in a moment before
    ours = write(1, "scheduled", kind="claim", moves=OUR_ADD_DROP, at=ago(60))
    won = espn("t-1", ADD_DROP, type="WAIVER", at=ago(60), related=related)
    assert ids(log(writes=[ours], pickups=[pickup(4, status="pending", claim_id="c-1")], espn=[won])) == ["x:t-1"]


def test_two_writes_of_ours_claim_what_espn_filed_as_one():
    drop = write(1, "manual", kind="transaction", moves=OUR_ADD_DROP[1:], at=ago(20))
    seat = write(2, "manual", moves=[{"player_id": 503, "from_slot_id": IR, "to_slot_id": UT}], at=ago(20))
    both = espn("t-1", [item("lineup", 503, IR, UT), item("drop", 502, UT, None)], type="ROSTER", at=ago(20))
    assert ids(log(writes=[drop, seat], espn=[both])) == ["w:2", "w:1"]
    assert ids(log(writes=[drop], espn=[both])) == ["x:t-1", "w:1"]


def test_a_lineup_of_ours_for_another_day_does_not_claim_one_set_on_espn():
    ours = write(1, "manual", moves=[start(501)], at=ago(20), period=PERIOD)
    same_day = espn("t-1", [item("lineup", 501, BE, UT)], type="ROSTER", at=ago(20))
    next_day = espn("t-2", [item("lineup", 501, BE, UT)], type="FUTURE_ROSTER", at=ago(20), period=PERIOD + 1)
    assert ids(log(writes=[ours], espn=[same_day, next_day])) == ["x:t-2", "w:1"]


def test_a_lineup_move_of_ours_does_not_claim_its_undoing_on_espn_a_minute_later():
    ours = write(1, "manual", moves=[start(501)], at=ago(20), period=PERIOD)
    sent = espn("t-1", [item("lineup", 501, BE, UT)], type="ROSTER", at=ago(20))
    undone = espn("t-2", [item("lineup", 501, UT, BE)], type="ROSTER", at=ago(19))
    assert ids(log(writes=[ours], espn=[sent, undone])) == ["x:t-2", "w:1"]


def test_a_drop_of_ours_does_not_claim_the_same_player_added_back_on_espn():
    ours = write(1, "manual", kind="transaction", moves=OUR_ADD_DROP[1:], at=ago(20))
    back = espn("t-1", [item("add", 502, None, BE)], at=ago(19))
    assert ids(log(writes=[ours], espn=[back])) == ["x:t-1", "w:1"]


def test_an_add_of_ours_does_not_claim_a_lineup_change_made_on_espn():
    ours = write(1, "manual", kind="transaction", moves=OUR_ADD_DROP, at=ago(20))
    made = log(writes=[ours], espn=[espn("t-1", [item("lineup", 501, BE, UT)], type="ROSTER", at=ago(19))])
    assert ids(made) == ["x:t-1", "w:1"]


def test_a_lineup_move_made_on_espn_is_a_start_a_sit_or_a_shift_by_its_slots():
    [entry] = log(espn=[espn("t-1", [item("lineup", 501, BE, UT), item("lineup", 502, UT, BE),
                                     item("lineup", 503, BE, IR), item("lineup", 504, UT, 3),
                                     item("lineup", 505, IR, BE), item("lineup", 506, None, UT)],
                             type="FUTURE_ROSTER")])
    assert entry.espn.how == "roster"
    assert [(m.action, m.from_slot, m.to_slot) for m in entry.espn.moves] == [
        ("start", "BE", "UT"), ("bench", "UT", "BE"), ("shift", "BE", "IR"), ("shift", "UT", "PF"),
        ("shift", "IR", "BE"), ("shift", None, "UT")]
    # A player nba.players doesn't know keeps his ESPN id for a name, as on a write
    assert entry.espn.moves[0].name == "501"


def test_a_waiver_claim_that_went_through_is_listed_as_one():
    [entry] = log(espn=[espn("t-1", ADD_DROP, type="WAIVER")])
    assert entry.espn.how == "waiver"


def test_what_did_not_happen_or_is_not_known_yet_is_left_out_and_counted():
    listed = [espn("t-1", ADD_DROP, type="WAIVER", status="CANCELED"),
              espn("t-2", ADD_DROP, type="WAIVER", status="PENDING"),
              espn("t-3", ADD_DROP, type="TRADE_ACCEPT"),
              espn("t-4", [], type="ROSTER"),
              espn("t-5", ADD_DROP, at=ago(5))]
    found = svc.Found(espn=listed, writes=[write(1, "manual", kind="transaction", moves=OUR_ADD_DROP, at=ago(60))])
    shown, ours, left_out = svc.espn_split(found)
    assert ([t.id for t in shown], ours) == (["t-5"], 0)
    assert left_out == {"WAIVER/CANCELED": 1, "WAIVER/PENDING": 1, "TRADE_ACCEPT/EXECUTED": 1, "ROSTER/EXECUTED": 1}
    assert ids(log(espn=listed)) == ["x:t-5"]


def test_espn_s_own_replay_of_a_lineup_set_ahead_is_nobody_s_move():
    """As a day begins ESPN files the lineup set for it again, under no day (0)."""
    lineup = [item("lineup", 501, BE, UT), item("lineup", 502, UT, BE)]
    set_ahead = espn("t-1", lineup, type="FUTURE_ROSTER", at=ago(600))
    replay = espn("t-2", lineup, type="ROSTER", at=ago(60), period=0)
    assert svc.is_replay(replay) and not svc.is_replay(set_ahead)
    shown, ours, left_out = svc.espn_split(svc.Found(espn=[set_ahead, replay]))
    assert ([t.id for t in shown], ours, left_out) == (["t-1"], 0, {"ROSTER/EXECUTED/replay": 1})
    assert ids(log(espn=[set_ahead, replay])) == ["x:t-1"]
    # the replay of a lineup of ours is left out too: the write, hours earlier, is the line
    sent = write(1, "manual", moves=[{"player_id": 501, "to_slot_id": UT}, {"player_id": 502, "to_slot_id": BE}],
                 at=ago(600))
    made = svc.Found(writes=[sent], espn=[espn("t-1", lineup, type="FUTURE_ROSTER", at=ago(600)), replay])
    assert svc.espn_split(made) == ([], 1, {"ROSTER/EXECUTED/replay": 1})


def test_espn_s_moves_are_merged_by_when_they_were_made_and_count_toward_the_cap():
    rows = [write(1, "manual", at=ago(10)), write(2, "manual", at=ago(30))]
    kept, more = svc.entries_of(svc.Found(writes=rows, espn=[espn("t-1", ADD_DROP, at=ago(20))]), now=NOW, limit=2)
    assert (ids(kept), more) == (["w:1", "x:t-1"], True)


# ------------------------------- ESPN's side, read ------------------------------- #

TEAM = SimpleNamespace(team_id=7, user_id=42)
# 2026-27: opening night is ESPN's day 1, so NOW (10 PM ET on Nov 19) is in day 31


class Espn:
    """A team whose league ESPN answers for: what the service asked, and what it gets back."""

    def __init__(self, monkeypatch, *, league=None, listed=(), read=True, rows=None, raises=None):
        from services.leagues import owned_teams
        from schemas.common import LeagueInfo
        from cv_core import season
        from services.leagues import espn_transactions, league_reader

        self.asked, self.named, self.hydrated, self.marks = [], [], 0, []
        league = {"league_id": 99, "team_name": "A team", "year": 2027, "espn_s2": "s2", "swid": "{me}",
                  "espn_team_id": 4, **(league or {})}

        async def load(team):
            self.hydrated += 1
            return LeagueInfo(**league)

        async def mark(team_id):
            return "version 12"

        async def read_days(league_info, periods, *, today, mark):
            self.asked.append((list(periods), today))
            self.marks.append(mark)
            if raises:
                raise raises
            return list(listed), read

        async def run_db(name, fn, *args, **kwargs):
            return fn(*args, **kwargs)

        def names(self_, espn_ids):
            self.named.append(list(espn_ids))
            return {i: (1000 + i, f"Player {i}") for i in espn_ids}

        monkeypatch.setattr(season, "_season_source", lambda: "2026-27")
        monkeypatch.setattr(owned_teams, "load_owned_league_info", load)
        monkeypatch.setattr(espn_transactions, "read_days", read_days)
        monkeypatch.setattr(league_reader, "mark", mark)
        monkeypatch.setattr(svc, "run_db", run_db)
        monkeypatch.setattr(svc, "_read", lambda team_id, since, facts: svc.Found(sport=facts.sport, **(rows or {})))
        monkeypatch.setattr(Basketball, "named", names)
        monkeypatch.setattr(Football, "named", names)

    def log(self, *, now=NOW, team=TEAM, **kwargs):
        return asyncio.run(svc.TeamActivityService.for_team(team, espn=True, now=now, **kwargs)).data


def test_espn_s_days_are_read_from_the_window_s_first_through_the_days_ahead(monkeypatch):
    theirs = espn("t-1", ADD_DROP, at=ago(20))
    side = Espn(monkeypatch, listed=[theirs])

    data = side.log()

    assert side.asked == [(list(range(24, 31 + svc.AHEAD_DAYS + 1)), 31)] and side.marks == ["version 12"]
    assert (ids(data.entries), data.espn_read) == (["x:t-1"], True)
    assert data.entries[0].nba_date == DAY
    assert [m.name for m in data.entries[0].espn.moves] == ["Player 501", "Player 502"]


def test_a_longer_window_reads_more_of_espn_s_days_and_never_one_before_the_season(monkeypatch):
    side = Espn(monkeypatch)
    side.log(days=14)
    side.log(now=datetime(2026, 10, 22, 3, 0, tzinfo=timezone.utc))
    assert [asked[0][0] for asked in side.asked] == [17, 1]


def test_no_day_past_the_season_s_last_is_asked_for(monkeypatch):
    side = Espn(monkeypatch)
    side.log(now=datetime(2027, 4, 10, 3, 0, tzinfo=timezone.utc))            # 10 PM ET on Apr 9: day 172 of 174
    assert side.asked == [(list(range(165, 175)), 172)]


def test_only_the_team_s_own_moves_inside_the_window_are_taken(monkeypatch):
    other = Transaction(id="t-2", team_id=5, at=ago(20), scoring_period_id=PERIOD, type="FREEAGENT",
                        status="EXECUTED", items=tuple(ADD_DROP))
    side = Espn(monkeypatch, listed=[
        espn("t-1", ADD_DROP, at=ago(20)), other,
        # set a fortnight ago for today: filed under a day in the window, made before it
        espn("t-3", [item("lineup", 501, BE, UT)], type="FUTURE_ROSTER", at=ago(14 * 24 * 60)),
        # made in the window's first minutes: a write of ours just before it isn't among the rows read
        espn("t-4", ADD_DROP, at=NOW - timedelta(days=7) + timedelta(seconds=30)),
    ])
    assert ids(side.log().entries) == ["x:t-1"]


def test_a_move_of_ours_on_espn_s_list_is_not_listed_twice(monkeypatch):
    ours = write(1, "manual", kind="transaction", moves=OUR_ADD_DROP, at=ago(20))
    side = Espn(monkeypatch, rows={"writes": [ours], "names": {501: (1501, "Ayo Dosunmu")}},
                listed=[espn("t-1", ADD_DROP, at=ago(20) + timedelta(seconds=3)),
                        espn("t-2", [item("drop", 503, BE, None)], type="ROSTER", at=ago(5))])

    data = side.log()

    assert ids(data.entries) == ["x:t-2", "w:1"]
    assert side.named == [[502, 503]]              # only the players the team's own rows hadn't named


def test_espn_s_side_is_read_only_when_asked_for(monkeypatch):
    side = Espn(monkeypatch, listed=[espn("t-1", ADD_DROP)])
    data = asyncio.run(svc.TeamActivityService.for_team(TEAM, now=NOW)).data
    assert (data.entries, data.espn_read, side.hydrated, side.asked) == ([], None, 0, [])


@pytest.mark.parametrize("league", [{"provider": "yahoo"}, {"year": 2026}])
def test_a_team_with_no_espn_side_this_season_has_none_to_read(monkeypatch, league):
    side = Espn(monkeypatch, league=league, listed=[espn("t-1", ADD_DROP)])
    data = side.log()
    assert (data.entries, data.espn_read, side.asked) == ([], None, [])


def test_a_football_teams_moves_are_filed_by_week_and_named_by_its_slots(monkeypatch):
    # Thursday of week 11, which opened on Tuesday the 17th; ESPN's year for football is the one it starts in
    bench, flex, quarterback = 20, 23, 0
    team = SimpleNamespace(team_id=7, user_id=42, league=SimpleNamespace(sport="nfl"))
    ours = write(1, "manual", moves=[{"player_id": 502, "from_slot_id": quarterback, "to_slot_id": bench, "role": "bench"}])
    theirs = espn("t-1", [item("lineup", 501, bench, flex)], type="ROSTER", at=ago(20))
    side = Espn(monkeypatch, league={"year": 2026, "sport": "nfl"}, rows={"writes": [ours]},
                listed=[replace(theirs, scoring_period_id=11)])

    data = side.log(team=team)

    assert (side.asked, data.espn_read) == ([([10, 11, 12], 11)], True)        # last week, this one and the next
    made, sat = data.entries[0].espn.moves[0], data.entries[1].write.moves[0]
    assert (data.entries[0].nba_date, made.action, made.from_slot, made.to_slot) == (date(2026, 11, 17), "start", "BE", "FLEX")
    assert (sat.from_slot, sat.to_slot) == ("QB", "BE")


def test_a_team_espn_s_id_is_not_known_for_yet_says_its_side_was_not_read(monkeypatch):
    side = Espn(monkeypatch, league={"espn_team_id": None}, listed=[espn("t-1", ADD_DROP)])
    data = side.log()
    assert (data.entries, data.espn_read, side.asked) == ([], False, [])


def test_a_failed_espn_read_costs_only_espn_s_side(monkeypatch):
    ours = write(1, "manual", at=ago(20))
    down = Espn(monkeypatch, rows={"writes": [ours]}, raises=RuntimeError("espn is down"))
    data = down.log()
    assert (ids(data.entries), data.espn_read) == (["w:1"], False)

    partly = Espn(monkeypatch, rows={"writes": [ours]}, listed=[espn("t-1", ADD_DROP, at=ago(5))], read=False)
    data = partly.log()
    assert (ids(data.entries), data.espn_read) == (["x:t-1", "w:1"], False)


# ------------------------------- order and cap ------------------------------- #


def test_everything_is_merged_newest_first():
    made = log(writes=[write(1, "manual", at=ago(10))], pickups=[pickup(4, at=ago(30))],
               lane_events=[lane_event(3, "keep", at=ago(20))], checkins=[checkin(31, started=ago(5))],
               emails=[email("b", "lineup_alert", at=ago(40))])
    assert ids(made) == ["c:31", "w:1", "l:3", "p:4", "e:b"]
    assert [e.at for e in made] == sorted((e.at for e in made), reverse=True)


def test_the_cap_keeps_the_newest_and_says_there_was_more():
    rows = [write(i, "manual", at=ago(i)) for i in range(1, 6)]
    kept, more = svc.entries_of(svc.Found(writes=rows), now=NOW, limit=3)
    assert (ids(kept), more) == (["w:1", "w:2", "w:3"], True)
    kept, more = svc.entries_of(svc.Found(writes=rows), now=NOW, limit=5)
    assert (len(kept), more) == (5, False)


def test_the_changes_alone_are_what_the_cap_counts():
    found = svc.Found(writes=[write(1, "manual", at=ago(50)), write(2, "auto", status="noop", at=ago(4)),
                              write(3, "manual", at=ago(60))],
                      pickups=[pickup(4, at=ago(30))], lane_events=[lane_event(3, "keep", at=ago(20))],
                      checkins=[checkin(31, started=ago(5))], emails=[email("b", "lineup_alert", at=ago(6))],
                      espn=[espn("t-1", ADD_DROP, at=ago(40))])
    kept, more = svc.entries_of(found, now=NOW, limit=3, changes=True)
    assert (ids(kept), more) == (["p:4", "x:t-1", "w:1"], True)
    kept, more = svc.entries_of(found, now=NOW, limit=4, changes=True)
    assert (ids(kept), more) == (["p:4", "x:t-1", "w:1", "w:3"], False)
