"""
services.team_activity_service without Postgres: the rules that turn a team's stored rows
into its log (`entries_of`). What made a write, which rows a pickup stands for, which lane
events are a pickup's echo, when an in-flight write is listed, where an email goes, and the
order and the cap. The read itself is tests/integration/test_team_activity_integration.py.
"""

import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from services import team_activity_service as svc

pytestmark = pytest.mark.unit

DAY = date(2026, 11, 19)
NOW = datetime(2026, 11, 20, 3, 0, tzinfo=timezone.utc)
BE, UT, IR = 12, 11, 13


def ago(minutes):
    return NOW - timedelta(minutes=minutes)


def write(id, source, *, kind="lineup", status="applied", moves=None, at=None, error=None, nba_date=DAY,
          trigger=None):
    return SimpleNamespace(id=id, source=source, kind=kind, status=status, moves=moves or [], error=error,
                           nba_date=nba_date, created_at=at or ago(60), trigger_player_id=trigger)


def start(player_id, note="vs LAL · 7:30 PM"):
    return {"player_id": player_id, "from_slot_id": BE, "to_slot_id": UT, "role": "start", "note": note}


def pickup(id, *, status="executed", lane_id=None, by_dime=False, audit_id=None, lineup_audit_id=None, at=None):
    at = at or ago(30)
    return SimpleNamespace(
        id=id, team_id=7, add_player_id=501, add_name="Ayo Dosunmu", add_team="CHI", drop_player_id=502,
        drop_name="Kyle Anderson", drop_team="MIA", scoring_period_id=31, nba_date=DAY, not_before_at=at,
        deadline_at=None, next_attempt_at=None, attempts=1, status=status,
        reason="add_unavailable" if status == "skipped" else None, detail=None, audit_id=audit_id,
        lineup_audit_id=lineup_audit_id, seated_slot_id=UT if status == "executed" else None, created_at=ago(600),
        updated_at=at, executed_at=at if status == "executed" else None, lane_id=lane_id, made_by_autopilot=by_dime)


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
