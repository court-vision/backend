"""A team's waiver claims off ESPN's league read (services/leagues/espn_claims.py), in the shapes seen on 2027-01-02."""

import asyncio
from datetime import datetime, timezone

import pytest

from schemas.common import FantasyProvider, LeagueInfo
from services.leagues import espn_claims
from services.leagues.espn_claims import EndedClaim, PendingClaim

WEMBY, MARTIN, CASTLE = 5104157, 4065670, 4845367
CLAIM, ROW = "11111111-2222-4333-8444-555555555555", "99999999-8888-4777-8666-555555555555"
RUNS_MS = 1798876800000                                          # 2027-01-02 3:00 AM ET
LEAGUE = LeagueInfo(provider=FantasyProvider.ESPN, league_id=552315826, team_name="A team", year=2027, espn_s2="s2", swid="{SWID}")


def item(kind, player_id, team=8):
    added = kind == "ADD"
    return {"type": kind, "playerId": player_id, "fromLineupSlotId": -1 if added else 12, "toLineupSlotId": -1,
            "fromTeamId": 0 if added else team, "toTeamId": team if added else 0}


def waiver(claim=None, *, status="PENDING", how="EXECUTE", add=WEMBY, drop=MARTIN, team=8, row=ROW, **kw):
    """One WAIVER row: the claim's own, or with `claim` one that says what became of it."""
    return {"id": row, "type": "WAIVER", "executionType": how, "status": status, "teamId": team, "scoringPeriodId": 75,
            "items": [item("ADD", add, team), *([item("DROP", drop, team)] if drop else [])],
            **({"relatedTransactionId": claim} if claim else {}), **kw}


@pytest.mark.unit
def test_a_claim_waits_with_its_players_and_the_moment_it_runs():
    got = espn_claims.parse({"pendingTransactions": [waiver(row=CLAIM, processDate=RUNS_MS),
                                                     waiver(row="other", add=CASTLE, drop=None)]}, 8)
    assert got.pending == (PendingClaim(CLAIM, WEMBY, MARTIN, datetime(2027, 1, 2, 8, tzinfo=timezone.utc)),
                           PendingClaim("other", CASTLE, None, None))
    assert got.waiting(CLAIM, 0, None).id == got.waiting(None, WEMBY, MARTIN).id == CLAIM
    # Without the drop it is another claim, and another id is another claim whoever is in it
    assert got.waiting(None, WEMBY, None) is None and got.waiting("gone", WEMBY, MARTIN) is None


@pytest.mark.unit
@pytest.mark.parametrize("payload", [{}, {"pendingTransactions": None}, {"pendingTransactions": [], "transactions": []}])
def test_a_league_that_says_nothing_has_no_claims(payload):
    assert espn_claims.parse(payload, 8) == espn_claims.Claims()


@pytest.mark.unit
def test_how_a_claim_ended_is_a_row_that_names_it():
    got = espn_claims.parse({"transactions": [
        waiver(row=CLAIM),                                                       # its own row goes on saying PENDING
        waiver(CLAIM, how="PROCESS", status="EXECUTED"),
        waiver("lost", how="PROCESS", status="FAILED_INVALIDPLAYERSOURCE", add=CASTLE, drop=None),
        waiver("back", how="CANCEL", status="CANCELED"),
        {**waiver("x", status="EXECUTED"), "type": "FREEAGENT"},
    ]}, 8)
    assert got.ended == (EndedClaim(CLAIM, "EXECUTED", WEMBY, MARTIN), EndedClaim("lost", "FAILED_INVALIDPLAYERSOURCE", CASTLE, None),
                         EndedClaim("back", "CANCELED", WEMBY, MARTIN))
    assert got.end_of(CLAIM).won and not got.end_of("lost").won and got.end_of("lost").why == "INVALIDPLAYERSOURCE"
    assert got.end_of("back").canceled and got.end_of("nobody") is None


@pytest.mark.unit
def test_the_run_of_two_players_is_never_the_claim_that_was_taken_back():
    back, won = waiver("back", how="CANCEL", status="CANCELED"), waiver(CLAIM, how="PROCESS", status="EXECUTED")
    assert espn_claims.parse({"transactions": [back]}, 8).run_of(WEMBY, MARTIN) is None
    assert espn_claims.parse({"transactions": [back, won]}, 8).run_of(WEMBY, MARTIN).id == CLAIM


@pytest.mark.unit
def test_another_team_s_rows_and_broken_ones_are_left_out():
    """ESPN's `rosterForTeamId` narrows neither list."""
    rows = [waiver(CLAIM, status="EXECUTED", team=7), "?", {**waiver(CLAIM, status="EXECUTED"), "items": None},
            {**waiver(status="EXECUTED"), "relatedTransactionId": 4}]
    assert espn_claims.parse({"transactions": rows, "pendingTransactions": rows[:3]}, 8) == espn_claims.Claims()
    odd = waiver(row=CLAIM, processDate="soon")
    assert espn_claims.parse({"pendingTransactions": [odd]}, 8).pending[0].runs_at is None


@pytest.mark.unit
@pytest.mark.parametrize("day", [None, 75])
def test_one_read_has_both_lists(monkeypatch, day):
    asked = []

    async def provider_get(provider, url, *, params, cookies):
        asked.append((provider, url, params, cookies))
        return {"pendingTransactions": [waiver(row=CLAIM)]}

    monkeypatch.setattr("services.leagues.providers.http.provider_get", provider_get)
    got = asyncio.run(espn_claims.read(LEAGUE, 8, scoring_period_id=day))
    assert got.waiting(CLAIM, 0, None) is not None
    (provider, url, params, cookies), = asked
    assert provider == "espn" and "552315826" in url and cookies["SWID"] == "{SWID}"
    assert params == {"view": ["mPendingTransactions", "mTransactions2"], "rosterForTeamId": 8,
                      **({"scoringPeriodId": 75} if day else {})}
