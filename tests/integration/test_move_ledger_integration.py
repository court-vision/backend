"""The move ledger as the backend reads it, over a real database (services/moves/move_ledger.py and
services/moves/move_ledger_service.py): a team's moves and its league's, who made each as the asking
team may see it, and Dime's league activity regrouped by team. The rows are the ones the data
platform's rebuild writes (services/ledger_rebuild.py there) for the league below.
"""

import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from cv_core.db.models.lineup_snapshots import LineupSnapshot, LineupSnapshotPlayer
from cv_core.db.models.move_outcomes import MoveOutcome
from cv_core.db.models.nba.players import Player
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from services.moves import move_ledger as ml
from services.moves.move_ledger_service import MoveLedgerService

pytestmark = pytest.mark.integration

OPENING = date(2026, 10, 20)
KEY = ml.LeagueRef("espn", "1001", 2027)


def run(coro):
    return asyncio.run(coro)


def _day(period: int) -> date:
    return OPENING + timedelta(days=period - 1)


def _stored(team: int, name: str, period: int, players: dict[int, int]) -> None:
    header = LineupSnapshot.create(
        provider="espn", provider_league_id=KEY.provider_league_id, season=KEY.season, provider_team_id=team,
        team_name=name, scoring_period_id=period, nba_date=_day(period), matchup_period_id=1,
        player_count=len(players),
    )
    for pid, slot in players.items():
        LineupSnapshotPlayer.create(snapshot=header, player_id=pid, player_name=f"P{pid}", lineup_slot_id=slot)


def _windows(period: int, held_through: int, net: float = 0.0) -> dict:
    start = _day(period)
    side = {"add": {"games": 0, "points": 0, "counted_games": 0, "counted_points": 0},
            "drop": {"games": 0, "points": 0}}
    return {
        "day": {**side, "start": start.isoformat(), "end": start.isoformat(), "net": net, "complete": True},
        "matchup": {**side, "start": start.isoformat(), "end": start.isoformat(), "net": net, "complete": True},
        "two_weeks": {**side, "start": start.isoformat(), "end": (start + timedelta(days=13)).isoformat(),
                      "net": net, "complete": False},
        "held_through": _day(held_through).isoformat(),
    }


def _outcome(team_id, provider_team: int, name: str, period: int, add: int, drop: int, source: str,
             held_through: int, net: float = 0.0, **extra) -> MoveOutcome:
    return MoveOutcome.create(
        provider=KEY.provider, provider_league_id=KEY.provider_league_id, season=KEY.season,
        provider_team_id=provider_team, team_name=name, scoring_period_id=period, nba_date=_day(period),
        add_player_id=add, add_nba_id=9000 + add, add_name=f"P{add}",
        drop_player_id=drop, drop_nba_id=9000 + drop, drop_name=f"P{drop}", paired=True, source=source,
        team_id=team_id, format="points", windows=_windows(period, held_through, net), net_points=net, **extra,
    )


@pytest.fixture
def league(integration_db):
    user = User.create(email="atlas@courtvision.dev", clerk_user_id="user_atlas",
                       created_at=datetime.now(timezone.utc))
    info = {"provider": "espn", "league_id": 1001, "team_name": "Atlas", "year": 2027, "espn_team_id": 1}
    team = Team.create(user_id=user.user_id, team_identifier="1001Atlas", league_info=json.dumps(info))
    for espn_id in (101, 102, 103, 104, 105, 106, 201, 202, 203):
        Player.create(id=9000 + espn_id, espn_id=espn_id, name=f"P{espn_id}", name_normalized=f"p{espn_id}")

    # Atlas: day 2 the desk swaps 103 for 104; day 3 a scheduled pickup swaps 102 for 105;
    # day 4 Dime's proposal, sent, swaps 104 for 106.
    _stored(1, "Atlas", 1, {101: 0, 102: 1, 103: 12})
    _stored(1, "Atlas", 2, {101: 0, 102: 1, 104: 12})
    _stored(1, "Atlas", 3, {101: 0, 105: 1, 104: 2})
    _stored(1, "Atlas", 4, {101: 0, 105: 1, 106: 2})
    # The rival swaps 202 for 203 in ESPN on day 2.
    _stored(2, "Rival", 1, {201: 0, 202: 0})
    _stored(2, "Rival", 2, {201: 0, 203: 0})
    _stored(2, "Rival", 3, {201: 0, 203: 0})

    # The rows the rebuild writes for those days
    _outcome(team.team_id, 1, "Atlas", 2, 104, 103, "you", held_through=3, net=29.0)
    _outcome(team.team_id, 1, "Atlas", 3, 105, 102, "scheduled", held_through=4)
    _outcome(team.team_id, 1, "Atlas", 4, 106, 104, "dime", held_through=4,
             forecast={"scoring": "points", "change": 7.5}, reason="more games this week")
    rival = _outcome(None, 2, "Rival", 2, 203, 202, "outside", held_through=3)
    return SimpleNamespace(user=user, team=team, rival=rival)


def _owned(team) -> SimpleNamespace:
    return SimpleNamespace(team_id=team.team_id, user_id=team.user_id_id, league_id=None, league=None,
                           league_info_json=team.league_info)


def test_the_desk_reads_the_team_s_moves_and_its_league_s(league):
    mine = run(MoveLedgerService.for_team(_owned(league.team))).data
    assert (mine.scope, mine.format, mine.total) == ("team", "points", 3)
    assert [m.date for m in mine.moves] == [_day(4).isoformat(), _day(3).isoformat(), _day(2).isoformat()]
    assert {s.source: s.moves for s in mine.summary} == {"dime": 1, "scheduled": 1, "you": 1}

    everyone = run(MoveLedgerService.for_team(_owned(league.team), scope="league")).data
    assert everyone.total == 4
    assert [m.mine for m in everyone.moves if m.team_name == "Rival"] == [False]

    by_player = run(MoveLedgerService.for_team(_owned(league.team), nba_player_id=9104)).data
    assert sorted(m.date for m in by_player.moves) == [_day(2).isoformat(), _day(4).isoformat()]
    only_dime = run(MoveLedgerService.for_team(_owned(league.team), sources=("dime",))).data
    assert [m.source for m in only_dime.moves] == ["dime"]


def _rival_on_court_vision(league) -> None:
    """The rival's day-2 swap was a stream lane's pickup on another Court Vision user's team,
    stored as theirs."""
    other = User.create(email="rival@example.com", clerk_user_id="user_rival", created_at=datetime.now(timezone.utc))
    info = {"provider": "espn", "league_id": 1001, "team_name": "Rival", "year": 2027, "espn_team_id": 2}
    team = Team.create(user_id=other.user_id, team_identifier="1001Rival", league_info=json.dumps(info))
    MoveOutcome.update(source="you", team_id=team.team_id).where(MoveOutcome.id == league.rival.id).execute()


def test_a_rival_s_court_vision_source_stays_theirs(league):
    _rival_on_court_vision(league)
    assert MoveOutcome.get(MoveOutcome.provider_team_id == 2).source == "you"      # stored as theirs

    everyone = run(MoveLedgerService.for_team(_owned(league.team), scope="league")).data
    rival = next(m for m in everyone.moves if m.team_name == "Rival")
    assert rival.mine is False and rival.source == "outside" and rival.reason is None
    assert {s.source: s.moves for s in everyone.summary} == {"dime": 1, "scheduled": 1, "you": 1, "outside": 1}

    # Filtering by source goes by what the asking team sees, too
    outside = run(MoveLedgerService.for_team(_owned(league.team), scope="league", sources=("outside",))).data
    assert [m.team_name for m in outside.moves] == ["Rival"]
    yours = run(MoveLedgerService.for_team(_owned(league.team), scope="league", sources=("you",))).data
    assert [(m.team_name, m.source) for m in yours.moves] == [("Atlas", "you")]


def test_league_activity_regroups_the_ledger_by_team(league):
    from services.dime import league as ai_league

    _rival_on_court_vision(league)
    Player.update(position="G").where(Player.id.in_([9104, 9105])).execute()
    Player.update(position="C").where(Player.id == 9203).execute()

    args = ai_league.LeagueActivityInput(team_id=league.team.team_id, days=7)
    out = run(ai_league.get_league_activity(_owned(league.team), args, today=_day(5)))
    assert out["through"] == _day(4).isoformat() and out["total"] == 4
    assert [(m["date"], m["team_name"], m["mine"]) for m in out["moves"]] == [
        (_day(4).isoformat(), "Atlas", True), (_day(3).isoformat(), "Atlas", True),
        (_day(2).isoformat(), "Rival", False), (_day(2).isoformat(), "Atlas", True),
    ]
    desk = out["moves"][3]
    assert desk["source"] == "you" and desk["add"] == {"player_id": 9104, "name": "P104", "position": "G"}
    assert desk["still_held"] is False and desk["held_through"] == _day(3).isoformat()
    rival = out["moves"][2]
    # The rival's last stored day is day 3, and 203 is still there on it
    assert "source" not in rival and rival["still_held"] is True
    assert {t["team_name"]: (t["adds"], t["drops"], t["positions_added"]) for t in out["by_team"]} == {
        "Atlas": (3, 3, "G 2"), "Rival": (1, 1, "C 1"),
    }

    rival_only = run(ai_league.get_league_activity(
        _owned(league.team), ai_league.LeagueActivityInput(team_id=league.team.team_id, league_team_id=2),
        today=_day(5)))
    assert [m["team_name"] for m in rival_only["moves"]] == ["Rival"]
    recent = run(ai_league.get_league_activity(
        _owned(league.team), ai_league.LeagueActivityInput(team_id=league.team.team_id, days=2), today=_day(5)))
    assert [m["date"] for m in recent["moves"]] == [_day(4).isoformat(), _day(3).isoformat()]
