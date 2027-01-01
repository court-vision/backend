"""
LineupEditorService.apply_manual and send_days over the real ESPN reader (EspnAdapter ->
LineupReadService.read): how many ESPN reads and valuations each write path
costs, and that every board handed back to the client is exactly what a full
read of that board returns, as it was when each read carried values.

ESPN is faked at the league endpoint (EspnService.fetch_league), following the
2026-10-05 probe: `scoringPeriodId=N` comes back as the top-level
`scoringPeriodId`, `status.latestScoringPeriod` stays on today, any N answers
200. On 2026-10-13 the plain read of a public league and its read of today by
number were byte-identical, so the fake answers both from today's roster. The
writer stand-in applies the moves to the day written, so the re-read sees them.

Before this change a later day's write cost 3 ESPN reads and 3 valuations
(today's board, that day's, the re-read), and today's write 2 and 2. The
valuation is the expensive half for a category league: it re-scores the whole
player pool (~250-400 ms per pass).
"""

import asyncio
from datetime import date, time, timedelta
from types import SimpleNamespace

import pytest
from freezegun import freeze_time
from structlog.testing import capture_logs

from cv_core.errors import AppError, BadRequestError, ProviderTimeout
from schemas.common import FantasyProvider, LeagueInfo
from schemas.lineup_editor import ApplyLineupMovesReq, LineupMoveReq, SendLineupsReq
from cv_core import schedule_service
from services.sports import BASKETBALL
from services.clients import fantasy_writer_client
from services.moves import lineup_editor_service as svc, move_door
from services.leagues import lineup_read_service as reader
from services.clients.fantasy_writer_client import FantasyWriterRejected, WriterResult
from services.numbers import stream_rank
from services.numbers.stream_rank import PlayerPrices, RosterPrices
from services.leagues.providers.adapters import EspnAdapter
from cv_core.espn_vocab import PRO_TEAM_MAP, TEAM_ABBREV_CORRECTIONS
from tests.conftest import espn_roster_filter

SWID = "{ABCDEF01-2345-6789-ABCD-EF0123456789}"
LEAGUE = LeagueInfo(provider=FantasyProvider.ESPN, league_id=1, team_name="Lvl. 3 Goblins", year=2027,
                    espn_s2="x", swid=SWID, espn_team_id=4)
TEAM = SimpleNamespace(team_id=21, user_id=11, league_id=None, league=None)
OPENING = date(2026, 10, 20)
TODAY, LATER, FINAL = 12, 15, 167                    # day 12 is 2026-10-31
NOON_ET = "2026-10-31T16:00:00Z"                     # tonight's 7:30 PM games have not tipped
DEN = TEAM_ABBREV_CORRECTIONS.get(PRO_TEAM_MAP[7], PRO_TEAM_MAP[7])

PG, G, UT, BE = 0, 5, 11, 12
ELIGIBLE = {8: [PG, UT, BE], 11: [PG, G, UT, BE], 20: [PG, UT, BE]}
START = {8: UT, 11: BE, 20: BE}                      # player 20 has no stored value
SWAP = [(11, BE, UT), (8, UT, BE)]


def _day(period):
    return OPENING + timedelta(days=period - 1)


def _entry(pid, slot):
    return {"playerId": pid, "lineupSlotId": slot, "injuryStatus": "ACTIVE",
            "playerPoolEntry": {"id": pid, "lineupLocked": False, "onTeamId": 4,
                                "player": {"id": pid, "fullName": f"Player {pid}", "proTeamId": 7,
                                           "eligibleSlots": ELIGIBLE[pid], "injured": False,
                                           "injuryStatus": "ACTIVE", "defaultPositionId": 1}}}


class FakeEspn:
    def __init__(self):
        self.calls = []               # the scoringPeriodId of each league read; None = the plain read
        self.days = {}                # day -> {player_id: slot} for days written in the test, each carried into later ones
        self.latest = TODAY           # status.latestScoringPeriod; None = ESPN left it out
        self.fail_on_call = None      # the n-th read (1-based) times out

    def roster(self, day):
        edited = [d for d in self.days if d <= day]
        return self.days[max(edited)] if edited else START

    async def fetch(self, league_info, views, *, expect_key="teams", scoring_period_id=None, roster_for=None):
        self.calls.append(scoring_period_id)
        return espn_roster_filter(self._payload(scoring_period_id), roster_for)

    def _payload(self, scoring_period_id):
        if self.fail_on_call == len(self.calls):
            raise ProviderTimeout("espn")
        day = scoring_period_id or TODAY
        status = {"firstScoringPeriod": 1, "finalScoringPeriod": FINAL}
        if self.latest is not None:
            status["latestScoringPeriod"] = self.latest
        return {
            "scoringPeriodId": day,
            "status": status,
            "teams": [{"id": 4, "name": "Lvl. 3 Goblins", "owners": [SWID],
                       "roster": {"entries": [_entry(pid, slot) for pid, slot in self.roster(day).items()]}}],
            "settings": {"rosterSettings": {"lineupSlotCounts": {"0": 1, "11": 1, "12": 2},
                                            "lineupLocktimeType": "INDIVIDUAL_GAME"}},
        }


@pytest.fixture
def world(monkeypatch):
    espn = FakeEspn()
    w = SimpleNamespace(espn=espn, valuations=[], writes=[], writer=[], audits=[], updates=[], taken=[])

    async def values_for(league_info, espn_ids, **kwargs):
        w.valuations.append(list(espn_ids))
        return RosterPrices("cat_value", {8: 203999, 11: 1629029},
                            {8: PlayerPrices(1.75, (1.5,)), 11: PlayerPrices(0.5, (None,))})

    async def write(payload):
        w.writes.append(payload)
        if w.writer and (error := w.writer.pop(0)) is not None:
            raise error
        day = payload["scoring_period_id"]
        roster = dict(espn.roster(day))
        for m in payload["moves"]:
            roster[m["player_id"]] = m["to_slot_id"]
        espn.days[day] = roster
        return WriterResult(True, 200, 200, "{}")

    async def direct_run_db(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def audit_insert(user_id, team_id, nba_date, period, source, moves, key, **kw):
        w.audits.append((nba_date, period, key))
        return len(w.audits)

    game = SimpleNamespace(home_team_id=DEN, away_team_id="LAL", start_time_et=time(19, 30))
    monkeypatch.setattr(reader.EspnService, "fetch_league", staticmethod(espn.fetch))
    monkeypatch.setattr(stream_rank, "roster_prices", values_for)
    monkeypatch.setattr(BASKETBALL, "games_on", lambda nba_date: [game])
    monkeypatch.setattr(reader, "run_db", direct_run_db)
    monkeypatch.setattr(schedule_service, "get_nba_today", lambda: _day(TODAY))
    monkeypatch.setattr(schedule_service, "season_day", lambda d=None, season=None: (d - OPENING).days + 1)
    monkeypatch.setattr(schedule_service, "date_for_espn_scoring_period", lambda p, season=None: _day(p))
    monkeypatch.setattr(fantasy_writer_client, "apply_lineup", write)
    for module in (svc, move_door):
        monkeypatch.setattr(module, "run_db", direct_run_db)
    monkeypatch.setattr(move_door, "_note", audit_insert)
    monkeypatch.setattr(move_door, "_took", lambda audit_id, status: w.taken.append((audit_id, status, len(espn.calls))))
    monkeypatch.setattr(move_door, "_settle", lambda audit_id, status, **kw: w.updates.append((audit_id, status)))
    monkeypatch.setattr(svc.settings, "roster_writes_enabled", True)
    with freeze_time(NOON_ET):
        yield w


def reference(w, period=None):
    """What a full read of that board returns (each read used to carry values), read off the books."""
    calls, valuations = list(w.espn.calls), list(w.valuations)
    board = asyncio.run(EspnAdapter().read_lineup(TEAM.team_id, LEAGUE, fallback_slot_counts={},
                                                  scoring_period_id=period))
    w.espn.calls[:], w.valuations[:] = calls, valuations
    return board.model_dump(mode="json")


def apply(period, version, moves=SWAP):
    req = ApplyLineupMovesReq(moves=[LineupMoveReq(player_id=p, from_slot_id=a, to_slot_id=b) for p, a, b in moves],
                              expected_scoring_period_id=period, roster_version=version)
    return asyncio.run(svc.LineupEditorService.apply_manual(TEAM, LEAGUE, req))


def written_days(logs, event="move_made"):
    """(scoring_period_id, current_scoring_period_id) on each write's log line."""
    return [(e["scoring_period_id"], e["current_scoring_period_id"]) for e in logs if e["event"] == event]


# ---- writes that go through ------------------------------------------------------------


@pytest.mark.unit
def test_todays_write_reads_espn_twice_and_values_only_the_board_it_returns(world):
    with capture_logs() as logs:
        resp = apply(TODAY, reference(world)["roster_version"])

    assert world.espn.calls == [TODAY, None]          # today by number, then the plain re-read
    assert len(world.valuations) == 1                 # the re-read's: it is the board handed back
    assert "current_scoring_period_id" not in world.writes[0]          # ROSTER, as before
    assert world.audits[0][:2] == (date(2026, 10, 31), TODAY)
    assert resp.data.verified is True and world.updates == [(1, "applied")]
    assert world.taken == [(1, 200, 1)]               # noted as taken before the re-read, which can take seconds
    assert resp.data.lineup.model_dump(mode="json") == reference(world)
    assert resp.data.lineup.players[0].value_kind == "cat_value"
    assert written_days(logs) == [(TODAY, TODAY)]     # the log line shows it went out as today's


@pytest.mark.unit
def test_a_later_days_write_never_reads_today(world):
    with capture_logs() as logs:
        resp = apply(LATER, reference(world, LATER)["roster_version"])

    assert world.espn.calls == [LATER, LATER]         # that day, then its re-read
    assert len(world.valuations) == 1
    payload = world.writes[0]
    assert (payload["scoring_period_id"], payload["current_scoring_period_id"]) == (LATER, TODAY)   # FUTURE_ROSTER
    assert payload["idempotency_key"].startswith(f"21:{LATER}:")
    assert world.audits[0][:2] == (date(2026, 11, 3), LATER)
    assert resp.data.verified is True
    assert resp.data.lineup.model_dump(mode="json") == reference(world, LATER)
    assert world.espn.roster(TODAY) == START          # today's board was never written
    assert written_days(logs) == [(LATER, TODAY)]


# ---- several days in one send --------------------------------------------------------------

SWAPPED = {8: BE, 11: UT}
FULL = {11: UT}                                      # his place is taken: 8 is in it


def day(period, slots, **more):
    return {"scoring_period_id": period, "slots": [{"player_id": p, "to_slot_id": to} for p, to in slots.items()], **more}


def send(*days, **more):
    req = SendLineupsReq.model_validate({"days": list(days), **more})
    return asyncio.run(svc.LineupEditorService.send_days(TEAM, LEAGUE, req)).data.days


def moved(payload):
    return payload["scoring_period_id"], [(m["player_id"], m["from_slot_id"], m["to_slot_id"]) for m in payload["moves"]]


@pytest.mark.unit
def test_each_day_is_sent_as_the_moves_from_the_board_espn_has_by_then(world):
    # Today's swap is carried into the later days: the first of them has it, the other wants it undone.
    sent = send(day(TODAY, SWAPPED), day(LATER, SWAPPED), day(LATER + 1, {8: UT, 11: BE, 20: BE}))
    assert [d.outcome for d in sent] == ["sent", "had_it", "sent"]
    assert [moved(w) for w in world.writes] == [
        (TODAY, [(8, UT, BE), (11, BE, UT)]), (LATER + 1, [(8, BE, UT), (11, UT, BE)])]
    # A read before each day and one after each write; only the boards handed back are priced.
    assert world.espn.calls == [TODAY, None, LATER, LATER + 1, LATER + 1]
    assert len(world.valuations) == 2
    assert sent[0].lineup.model_dump(mode="json") == reference(world) and sent[0].verified
    assert sent[1].lineup is None
    assert sent[2].lineup.model_dump(mode="json") == reference(world, LATER + 1) and sent[2].verified


@pytest.mark.unit
def test_the_board_on_screen_is_checked_until_something_is_made(world):
    version = reference(world)["roster_version"]
    with pytest.raises(svc.RosterStale) as exc:
        send(day(TODAY, SWAPPED, roster_version="an-old-version"), day(LATER, SWAPPED))
    assert exc.value.data["lineup"] == reference(world) and world.writes == []

    # A day ESPN has so already makes nothing, so the next one's board is still looked at.
    first, second = send(day(TODAY, START, roster_version="an-old-version"),
                         day(LATER, SWAPPED, roster_version="an-old-version"))
    assert (first.outcome, second.outcome, second.refusal.code) == ("had_it", "refused", "ROSTER_STALE")
    assert second.refusal.data["lineup"]["scoring_period_id"] == LATER and world.writes == []

    # Once a day is made, the boards after it have changed because of it.
    assert [d.outcome for d in send(day(TODAY, SWAPPED, roster_version=version),
                                    day(LATER, START, roster_version="an-old-version"))] == ["sent", "sent"]


@pytest.mark.unit
def test_no_day_begins_once_a_send_has_taken_too_long(world, monkeypatch):
    clock = iter([0.0, 1.0, svc.BEGIN_WITHIN_S + 1])            # the start, and before each day
    monkeypatch.setattr(svc, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    sent = send(day(TODAY, SWAPPED), day(LATER, START), day(LATER + 1, SWAPPED))
    assert [d.outcome for d in sent] == ["sent", "refused", "not_sent"]
    assert (sent[1].refusal.status_code, sent[1].refusal.code) == (503, "ROSTER_WRITE_UNAVAILABLE")
    assert [w["scoring_period_id"] for w in world.writes] == [TODAY]


@pytest.mark.unit
def test_no_day_begins_after_one_that_espn_hasnt_shown(world):
    """The next day's board may be the one from before it, and its moves would be worked out wrong."""
    world.espn.fail_on_call = 2                       # the read after today's write
    sent = send(day(TODAY, SWAPPED), day(LATER, START), day(LATER + 1, SWAPPED))
    assert [(d.outcome, d.verified) for d in sent] == [("sent", False), ("refused", False), ("not_sent", False)]
    assert sent[1].refusal.status_code == 503 and "Send this again" in sent[1].refusal.message
    assert [w["scoring_period_id"] for w in world.writes] == [TODAY]


@pytest.mark.unit
def test_a_refused_day_ends_the_send_and_the_days_before_it_stay_made(world):
    sent = send(day(TODAY, SWAPPED), day(LATER, {8: G}), day(LATER + 1, START))
    assert [d.outcome for d in sent] == ["sent", "refused", "not_sent"]
    why = sent[1].refusal
    assert (why.status_code, why.code) == (422, "ROSTER_MOVE_INVALID") and why.data["errors"][0]["player_id"] == 8
    assert [w["scoring_period_id"] for w in world.writes] == [TODAY]

    # The first day's refusal is the request's own.
    with pytest.raises(svc.RosterMoveInvalid):
        send(day(LATER, {8: G}), day(LATER + 1, START))


@pytest.mark.unit
def test_a_day_that_waits_for_a_place_is_left_when_asked(world):
    sent = send(day(TODAY, FULL), day(LATER, SWAPPED), leave_full_days=True)
    assert [d.outcome for d in sent] == ["waits", "sent"] and sent[0].refusal.data["errors"][0]["code"] == "CAPACITY"
    assert [w["scoring_period_id"] for w in world.writes] == [LATER]
    with pytest.raises(svc.RosterMoveInvalid):
        send(day(TODAY, FULL), day(LATER, SWAPPED))
    with pytest.raises(svc.RosterMoveInvalid):        # refused for more than the place
        send(day(TODAY, {8: G}), leave_full_days=True)


@pytest.mark.unit
def test_an_error_nobody_foresaw_leaves_what_was_made_in_the_answer(world):
    world.espn.fail_on_call = 3                       # ESPN stops answering at the second day
    sent = send(day(TODAY, SWAPPED), day(LATER, START))
    assert [d.outcome for d in sent] == ["sent", "refused"] and sent[1].refusal.code == "PROVIDER_TIMEOUT"

    world.espn.fail_on_call = None
    world.writer = [None, RuntimeError("a slip of ours")]
    sent = send(day(TODAY, START), day(LATER, SWAPPED))
    assert [d.outcome for d in sent] == ["sent", "refused"]
    assert (sent[1].refusal.code, sent[1].refusal.message) == ("INTERNAL_ERROR", "Something went wrong")


@pytest.mark.unit
def test_a_player_who_has_left_the_roster_is_left_out_except_of_a_chip(world):
    assert send(day(TODAY, {**SWAPPED, 30: BE}))[0].outcome == "sent"
    assert moved(world.writes[0]) == (TODAY, [(8, UT, BE), (11, BE, UT)])
    with pytest.raises(svc.RosterMoveInvalid) as exc:
        send(day(LATER, {**START, 30: UT}, proposal_id=5))
    assert [(e["player_id"], e["code"]) for e in exc.value.data["errors"]] == [(30, "UNKNOWN_PLAYER")]


@pytest.mark.unit
def test_a_chip_is_looked_at_also_when_there_is_nothing_to_send(world, monkeypatch):
    """Slots that leave out what the chip still needs aren't "ESPN has it"."""
    from services.dime import proposals
    asked = []

    async def for_send(proposal_id, user_id, team_id, **kw):
        asked.append((proposal_id, kw["scoring_period_id"], kw["moves"]))
        if proposal_id == 6:
            raise AppError("AI_PROPOSAL_MISMATCH", "not this chip", status_code=422)

    monkeypatch.setattr(proposals, "for_send", for_send)
    assert send(day(LATER, START, proposal_id=5))[0].outcome == "had_it"
    with pytest.raises(AppError, match="not this chip"):
        send(day(LATER, {}, proposal_id=6))
    assert asked == [(5, LATER, []), (6, LATER, [])] and world.writes == []


@pytest.mark.unit
def test_a_day_that_has_passed_is_409_with_todays_board(world):
    with pytest.raises(svc.RosterStale) as exc:
        send(day(TODAY - 1, START))
    assert exc.value.data["lineup"]["scoring_period_id"] == TODAY and world.writes == []


# ---- a read that fails after the write ------------------------------------------------------


@pytest.mark.unit
def test_a_failed_reread_hands_back_the_pre_write_board_with_its_values(world):
    before = reference(world)
    world.espn.fail_on_call = 2
    with capture_logs() as logs:
        resp = apply(TODAY, before["roster_version"])

    assert world.espn.calls == [TODAY, None] and len(world.valuations) == 1
    assert resp.data.verified is False and world.updates == [(1, "applied_unverified")]
    assert resp.data.lineup.model_dump(mode="json") == before
    assert written_days(logs, "move_not_read_back") == [(TODAY, TODAY)]


# ---- writes that stop before ESPN ------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("period, board_day", [(TODAY, None), (LATER, LATER)], ids=["today", "later-day"])
def test_a_stale_version_is_409_with_the_same_board_as_before(world, period, board_day):
    fresh = reference(world, board_day)
    with pytest.raises(svc.RosterStale) as exc:
        apply(period, "an-old-version")

    assert exc.value.status_code == 409 and exc.value.data["lineup"] == fresh
    assert world.espn.calls == [period] and len(world.valuations) == 1
    assert world.writes == [] and world.audits == []


@pytest.mark.unit
def test_a_day_that_rolled_over_is_409_with_todays_board(world):
    fresh = reference(world)
    with pytest.raises(svc.RosterStale) as exc:
        apply(TODAY - 1, reference(world)["roster_version"])

    assert exc.value.data["lineup"] == fresh and exc.value.data["lineup"]["scoring_period_id"] == TODAY
    assert world.espn.calls == [TODAY - 1, None]      # refused, then today's board
    assert len(world.valuations) == 1 and world.writes == []


@pytest.mark.unit
def test_a_day_past_the_season_keeps_its_400(world):
    with pytest.raises(BadRequestError) as exc:
        apply(FINAL + 1, "v")

    assert exc.value.error_code == "SCORING_PERIOD_OUT_OF_RANGE" and "last day" in exc.value.message
    assert world.espn.calls == [FINAL + 1, None] and world.valuations == []
    assert world.writes == [] and world.audits == []


@pytest.mark.unit
def test_refused_moves_and_rejected_writes_value_nothing(world):
    version = reference(world)["roster_version"]
    with pytest.raises(svc.RosterMoveInvalid):
        apply(TODAY, version, moves=[(8, UT, G)])     # not eligible at G
    assert world.espn.calls == [TODAY] and world.valuations == [] and world.writes == []

    world.espn.calls.clear()
    world.writer = [FantasyWriterRejected("Invalid Selection.", espn_status=400)]
    with pytest.raises(move_door.RosterWriteRejected):
        apply(TODAY, version)
    assert world.espn.calls == [TODAY] and world.valuations == []
    assert world.updates == [(1, "rejected")]


# ---- when ESPN leaves out its today ------------------------------------------------------


@pytest.mark.unit
def test_without_espns_today_a_lagging_calendar_cannot_make_today_a_future_write(world, monkeypatch):
    # The read of day 12 alone would place it against our calendar's day 11 and call it a
    # later day (FUTURE_ROSTER). ESPN's plain read says 12 is today, so today's board is written.
    world.espn.latest = None
    monkeypatch.setattr(schedule_service, "get_nba_today", lambda: _day(TODAY - 1))
    resp = apply(TODAY, reference(world)["roster_version"])

    assert world.espn.calls == [TODAY, None, None]    # the day, today's plain board, the re-read
    assert "current_scoring_period_id" not in world.writes[0]
    assert resp.data.verified is True and len(world.valuations) == 1


@pytest.mark.unit
def test_without_espns_today_a_later_day_is_read_once(world):
    world.espn.latest = None
    apply(LATER, reference(world, LATER)["roster_version"])

    assert world.espn.calls == [LATER, None, LATER]   # the day, today's plain board, the re-read
    assert (world.writes[0]["scoring_period_id"], world.writes[0]["current_scoring_period_id"]) == (LATER, TODAY)


# ---- when ESPN's two todays disagree ------------------------------------------------------
# The client's today board comes from the plain read, so its day is the plain read's top-level
# scoringPeriodId; the write now places that day against status.latestScoringPeriod instead.
# The two have only been seen equal (preseason, 2026-10-13); docs PENDING_PROD_CHECKS.md item 6
# compares them on opening night and across the 2 AM ET rollover.


@pytest.mark.unit
def test_a_plain_day_behind_espns_today_writes_todays_plain_board_as_before(world):
    world.espn.latest = TODAY + 1
    loaded = reference(world)                         # the board the client loaded as today
    assert (loaded["scoring_period_id"], loaded["current_scoring_period_id"]) == (TODAY, TODAY)
    with capture_logs() as logs:
        resp = apply(TODAY, loaded["roster_version"])

    assert world.espn.calls == [TODAY, None, None]    # refused as passed, today's plain board, the re-read
    assert "current_scoring_period_id" not in world.writes[0]          # ROSTER, as the old path sent it
    assert world.audits[0][:2] == (date(2026, 10, 31), TODAY)
    assert resp.data.verified is True and len(world.valuations) == 1
    assert resp.data.lineup.model_dump(mode="json") == reference(world)
    assert written_days(logs) == [(TODAY, TODAY)]


@pytest.mark.unit
def test_a_plain_day_ahead_of_espns_today_would_send_todays_edit_as_a_later_day(world):
    # The one case where this write differs from the old path, which read the plain board and
    # sent ROSTER for its day. Pinned so the difference is a decision: if opening night ever
    # shows the plain day ahead of latestScoringPeriod, this is the test that changes.
    world.espn.latest = TODAY - 1
    loaded = reference(world)
    assert (loaded["scoring_period_id"], loaded["current_scoring_period_id"]) == (TODAY, TODAY)
    with capture_logs() as logs:
        resp = apply(TODAY, loaded["roster_version"])

    assert world.espn.calls == [TODAY, TODAY]         # the day by number is ESPN's tomorrow, re-read the same way
    payload = world.writes[0]
    assert (payload["scoring_period_id"], payload["current_scoring_period_id"]) == (TODAY, TODAY - 1)
    assert resp.data.verified is True
    assert written_days(logs) == [(TODAY, TODAY - 1)]  # and the log line says so
