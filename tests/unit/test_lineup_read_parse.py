"""
services.leagues.lineup_read_service.parse_espn_lineup: the pure half of the lineup read.

Payloads are built to ESPN's mTeam + mRoster + mSettings shape (the same keys the
matchup and settings fixtures carry), so the parser is exercised on: team
resolution by id vs name, owner check via `owners[]`, slot counts from
`rosterSettings.lineupSlotCounts` (and the name-keyed fallback), per-entry
eligibility / lock / injury fields, and the scoring period.
"""

import asyncio
import json
from pathlib import Path

import pytest

from cv_core.errors import BadRequestError
from cv_core import schedule_service
from services.leagues.lineup_read_service import (
    ParsedLineup,
    parse_espn_lineup,
    roster_version,
    slot_counts_from_names,
    slot_rows,
)
from schemas.lineup_editor import LineupPlayer

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
SETTINGS = json.loads((FIXTURES / "espn_settings_h2h_category.json").read_text())
COUNTS = SETTINGS["settings"]["rosterSettings"]["lineupSlotCounts"]
SWID = "{ABCDEF01-2345-6789-ABCD-EF0123456789}"


def entry(pid, slot, eligible, *, locked=False, injured=False, status="ACTIVE", team=7, name=None, pos=1):
    return {
        "playerId": pid, "lineupSlotId": slot, "injuryStatus": status,
        "playerPoolEntry": {
            "id": pid, "lineupLocked": locked, "onTeamId": 4,
            "player": {"id": pid, "fullName": name or f"Player {pid}", "proTeamId": team,
                       "eligibleSlots": list(eligible), "injured": injured, "injuryStatus": status,
                       "defaultPositionId": pos},
        },
    }


def payload(*, team_id=4, team_name="Lvl. 3 Goblins", owners=(SWID,), entries=None, period=12, counts=COUNTS,
            other_team=True):
    teams = [{"id": team_id, "name": team_name, "owners": list(owners) if owners is not None else None,
              "roster": {"entries": entries if entries is not None else [
                  entry(1, 0, [0, 5, 11, 12]), entry(2, 11, [1, 5, 11, 12], locked=True),
                  entry(3, 12, [4, 9, 10, 11, 12], injured=True, status="OUT", team=3),
                  entry(4, 13, [2, 6, 11, 12, 13], injured=True, status="OUT"),
              ]}}]
    if other_team:
        teams.append({"id": 9, "name": "Only Franz", "owners": ["{OTHER}"], "roster": {"entries": []}})
    body = {"teams": teams, "status": {"latestScoringPeriod": period}}
    if period is not None:
        body["scoringPeriodId"] = period
    if counts is not None:
        body["settings"] = {"rosterSettings": {"lineupSlotCounts": counts, "lineupLocktimeType": "INDIVIDUAL_GAME"}}
    return body


@pytest.mark.unit
def test_parses_slots_eligibility_locks_and_injuries():
    parsed = parse_espn_lineup(payload(), team_name="Lvl. 3 Goblins", espn_team_id=None, swid=SWID)
    assert isinstance(parsed, ParsedLineup)
    assert parsed.espn_team_id == 4 and parsed.resolved_by == "name"
    assert parsed.scoring_period_id == 12 and parsed.lock_type == "INDIVIDUAL_GAME"
    assert parsed.slot_counts[11] == 3 and parsed.slot_counts[12] == 3 and parsed.slot_counts[13] == 1
    by_id = {e.player_id: e for e in parsed.entries}
    assert by_id[1].lineup_slot_id == 0 and by_id[1].eligible_slot_ids == (0, 5, 11, 12)
    assert by_id[2].lineup_locked is True
    assert by_id[3].injured and by_id[3].injury_status == "OUT" and by_id[3].pro_team == "NOP"
    assert by_id[4].lineup_slot_id == 13 and 13 in by_id[4].eligible_slot_ids
    assert by_id[1].pro_team == "DEN"


@pytest.mark.unit
def test_resolves_by_espn_team_id_before_name():
    parsed = parse_espn_lineup(payload(team_name="Renamed Team"), team_name="Lvl. 3 Goblins", espn_team_id=4, swid=SWID)
    assert parsed.resolved_by == "id" and parsed.team_name == "Renamed Team"


@pytest.mark.unit
def test_unknown_team_raises_the_existing_code():
    with pytest.raises(BadRequestError) as exc:
        parse_espn_lineup(payload(), team_name="Nope", espn_team_id=77)
    assert exc.value.error_code == "TEAM_NAME_NOT_IN_LEAGUE"


@pytest.mark.unit
@pytest.mark.parametrize("swid, owners, expected", [
    (SWID, (SWID,), "ok"),
    (SWID.lower().strip("{}"), (SWID,), "ok"),          # braces and case are normalized
    ("{SOMEONE-ELSE}", (SWID,), "not_owner"),
    (SWID, None, "unknown"),                             # ESPN omitted owners[]
    (None, (SWID,), "not_owner"),                        # no cookie => cannot be the owner
])
def test_owner_check(swid, owners, expected):
    parsed = parse_espn_lineup(payload(owners=owners), team_name="Lvl. 3 Goblins", swid=swid)
    assert parsed.owner_check == expected


@pytest.mark.unit
def test_slot_counts_fall_back_to_the_synced_league_when_settings_are_missing():
    parsed = parse_espn_lineup(payload(counts=None), team_name="Lvl. 3 Goblins",
                               fallback_slot_counts={"PG": 1, "UT": 3, "BE": 3, "IR": 1, "Bogus": 9})
    assert parsed.slot_counts == {0: 1, 11: 3, 12: 3, 13: 1}
    assert slot_counts_from_names(None) == {}


@pytest.mark.unit
def test_scoring_period_falls_back_to_status_then_none():
    body = payload(period=None)
    assert parse_espn_lineup(body, team_name="Lvl. 3 Goblins").scoring_period_id is None
    body["status"] = {"latestScoringPeriod": 3}
    assert parse_espn_lineup(body, team_name="Lvl. 3 Goblins").scoring_period_id == 3


@pytest.mark.unit
def test_a_requested_day_is_the_board_period_while_status_keeps_today():
    body = payload(period=15)                     # ESPN echoes the requested day at the top level
    body["status"] = {"latestScoringPeriod": 12, "finalScoringPeriod": 167}
    parsed = parse_espn_lineup(body, team_name="Lvl. 3 Goblins")
    assert (parsed.scoring_period_id, parsed.current_scoring_period_id, parsed.final_scoring_period_id) == (15, 12, 167)
    body["status"] = {}
    assert parse_espn_lineup(body, team_name="Lvl. 3 Goblins").current_scoring_period_id is None   # never the echo


@pytest.mark.unit
def test_slot_rows_follow_render_order_and_skip_unused_slots():
    rows = slot_rows({int(k): v for k, v in COUNTS.items()})
    assert [(r.slot, r.count) for r in rows] == [("PG", 1), ("SG", 1), ("SF", 1), ("PF", 1), ("C", 1), ("G", 1),
                                                 ("F", 1), ("UT", 3), ("BE", 3), ("IR", 1)]


def _player(pid, slot):
    return LineupPlayer(player_id=pid, name=str(pid), team="DEN", lineup_slot_id=slot, lineup_slot="X",
                        eligible_slot_ids=[slot], eligible_slots=["X"])


@pytest.mark.unit
def test_roster_version_tracks_period_and_assignment_only():
    a = roster_version(12, [_player(1, 0), _player(2, 12)])
    assert a == roster_version(12, [_player(2, 12), _player(1, 0)])     # order-independent
    assert a != roster_version(13, [_player(1, 0), _player(2, 12)])     # new ESPN day
    assert a != roster_version(12, [_player(1, 12), _player(2, 0)])     # a swap
    assert len(a) == 16


@pytest.mark.unit
def test_position_limits_keep_only_the_capped_positions_and_entries_carry_their_default_position():
    body = payload(entries=[entry(1, 0, [0, 5, 11, 12], pos=1), entry(2, 11, [4, 11, 12], pos=5)])
    body["settings"]["rosterSettings"]["positionLimits"] = {"0": 0, "1": -1, "2": -1, "3": -1, "4": -1, "5": 4}
    parsed = parse_espn_lineup(body, team_name="Lvl. 3 Goblins", espn_team_id=4, swid=SWID)
    assert parsed.position_limits == {5: 4}
    assert [e.default_position_id for e in parsed.entries] == [1, 5]
    # No limits block at all (older payloads, the name-keyed fallback): nothing is capped.
    assert parse_espn_lineup(payload(), team_name="Lvl. 3 Goblins", espn_team_id=4).position_limits == {}


# ---- acquisition limits ---------------------------------------------------------------


@pytest.mark.unit
def test_the_leagues_add_limits_and_the_teams_counts_come_with_the_board():
    body = payload()
    body["settings"]["acquisitionSettings"] = SETTINGS["settings"]["acquisitionSettings"]   # 1 a game day, no cap
    body["status"]["currentMatchupPeriod"] = 3
    body["teams"][0]["transactionCounter"] = {"acquisitions": 9, "matchupAcquisitionTotals": {"2": 5, "3": 2}}
    acq = parse_espn_lineup(body, team_name="Lvl. 3 Goblins", espn_team_id=4, swid=SWID).acquisitions
    assert (acq.per, acq.per_game_day, acq.limit, acq.season_limit) == ("game_day", 1, None, None)
    assert (acq.matchup_period_id, acq.matchup_used, acq.season_used) == (3, 2, 9)
    # A league that sends no acquisition settings: no limits on the board.
    assert parse_espn_lineup(payload(), team_name="Lvl. 3 Goblins", espn_team_id=4, swid=SWID).acquisitions is None


@pytest.mark.unit
def test_the_current_matchups_days_are_attached_when_the_calendar_knows_them(monkeypatch):
    from datetime import date
    from services.leagues import lineup_read_service as lrs

    body = payload()
    body["settings"]["acquisitionSettings"] = {"matchupAcquisitionLimit": 4, "matchupLimitPerScoringPeriod": False}
    body["settings"]["scheduleSettings"] = {"matchupPeriods": {"1": [1]}}
    body["status"]["currentMatchupPeriod"] = 1
    acq = parse_espn_lineup(body, team_name="Lvl. 3 Goblins", espn_team_id=4, swid=SWID).acquisitions
    seen = []

    def dates(periods, matchup, latest):
        seen.append((periods, matchup, latest))
        return date(2026, 10, 20), date(2026, 10, 26)

    monkeypatch.setattr(schedule_service, "get_espn_matchup_dates", dates)
    out = asyncio.run(lrs._with_matchup_dates(acq, body, 2027))
    assert (out.matchup_start, out.matchup_end) == (date(2026, 10, 20), date(2026, 10, 26))
    assert seen == [({"1": [1]}, 1, 12)]

    def broken(periods, matchup, latest):
        raise FileNotFoundError("no calendar")

    monkeypatch.setattr(schedule_service, "get_espn_matchup_dates", broken)
    assert asyncio.run(lrs._with_matchup_dates(acq, body, 2027)) == acq     # the counts stand without the days


@pytest.mark.unit
def test_a_per_game_day_limit_gets_its_matchup_total_from_the_matchup_s_game_days(monkeypatch):
    from datetime import date
    from services.leagues import lineup_read_service as lrs

    body = payload()
    body["settings"]["acquisitionSettings"] = {"matchupAcquisitionLimit": 1, "matchupLimitPerScoringPeriod": True}
    body["settings"]["scheduleSettings"] = {"matchupPeriods": {"3": [3]}}
    body["status"]["currentMatchupPeriod"] = 3
    body["teams"][0]["transactionCounter"] = {"matchupAcquisitionTotals": {"3": 4}}
    acq = parse_espn_lineup(body, team_name="Lvl. 3 Goblins", espn_team_id=4, swid=SWID).acquisitions
    counted = []

    async def game_days(year, start, end, sport):
        counted.append((year, start, end))
        return 6                                       # Nov 2-8: no games on Election Day

    monkeypatch.setattr(schedule_service, "get_espn_matchup_dates",
                        lambda periods, matchup, latest: (date(2026, 11, 2), date(2026, 11, 8)))
    monkeypatch.setattr(lrs, "matchup_game_days", game_days)
    out = asyncio.run(lrs._with_matchup_dates(acq, body, 2027))
    assert (out.per_game_day, out.game_days, out.limit, out.matchup_used) == (1, 6, 6, 4)
    assert counted == [(2027, date(2026, 11, 2), date(2026, 11, 8))]

    async def broken(year, start, end, sport):
        raise RuntimeError("no schedule")

    monkeypatch.setattr(lrs, "matchup_game_days", broken)
    out = asyncio.run(lrs._with_matchup_dates(acq, body, 2027))
    assert (out.matchup_start, out.limit) == (date(2026, 11, 2), None)    # dated, no total: ESPN decides
