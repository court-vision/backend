"""The move ledger as the backend reads it (services/moves/move_ledger.py): each move's view, the
per-source summary, and Dime's `get_move_outcomes` tool. The rebuild is the data platform's
(services/ledger_rebuild.py) and its scoring the features service's.
"""

import asyncio
import json
from datetime import date
from types import SimpleNamespace

import pytest

from services.moves import move_ledger as ml
from services.dime import tools

pytestmark = pytest.mark.unit


# ---------------------------- reading the ledger ---------------------------- #


def outcome(**fields) -> SimpleNamespace:
    base = dict(id=1, nba_date=date(2026, 10, 25), team_name="Atlas", team_id_id=21, provider_team_id=1,
                source="you", add_nba_id=112, add_name="Add", drop_nba_id=113, drop_name="Drop", paired=True,
                format="points", forecast=None, reason=None,
                windows={"two_weeks": {"complete": True, "net": 5.0}})
    base.update(fields)
    return SimpleNamespace(**base)


Q = ml.OutcomeQuery(team_id=21, key=ml.LeagueRef("espn", "123", 2027), provider_team_id=1)


def test_a_move_reads_with_nba_ids_and_says_whose_it_was():
    view = ml.outcome_view(outcome(), Q)
    assert view["add"] == {"player_id": 112, "name": "Add"} and view["mine"] is True
    assert "forecast" not in view
    own = ml.outcome_view(outcome(source="dime", forecast={"change": 3}, reason="r"), Q)
    assert own["source"] == "dime" and own["forecast"] == {"change": 3} and own["reason"] == "r"
    assert ml.outcome_view(outcome(drop_nba_id=None, drop_name=None, paired=False), Q)["drop"] is None


def test_a_rival_s_move_never_says_how_court_vision_made_it():
    # A rival on Court Vision too: their lane, their own Dime and its reason are theirs
    rival = ml.outcome_view(outcome(team_id_id=99, provider_team_id=2, source="dime", forecast={"change": 3},
                                    reason="r"), Q)
    assert rival["mine"] is False and rival["source"] == "outside"
    assert "forecast" not in rival and "reason" not in rival
    rows = [outcome(), outcome(team_id_id=99, provider_team_id=2, source="lane")]
    assert [s["source"] for s in ml.summarize(rows, "points", Q)] == ["you", "outside"]


def test_the_summary_totals_each_source_over_its_settled_moves():
    rows = [
        outcome(source="you", windows={"two_weeks": {"complete": True, "net": 5.0}}),
        outcome(source="you", windows={"two_weeks": {"complete": True, "net": -2.5}}),
        outcome(source="you", windows={"two_weeks": {"complete": False, "net": 40.0}}),
        outcome(source="dime", windows={"two_weeks": {"complete": True, "net": 1.0}}),
    ]
    assert ml.summarize(rows, "points") == [
        {"source": "dime", "moves": 1, "settled": 1, "net_points": 1.0, "ahead": 1, "behind": 0},
        {"source": "you", "moves": 3, "settled": 2, "net_points": 2.5, "ahead": 1, "behind": 1},
    ]
    cats = [outcome(windows={"two_weeks": {"complete": True, "edge": {"won": ["pts", "reb"], "lost": ["tov"]}}})]
    assert ml.summarize(cats, "categories") == [
        {"source": "you", "moves": 1, "settled": 1, "categories_won": 2, "categories_lost": 1},
    ]


def test_read_outcomes_limits_the_moves_but_summarizes_them_all(monkeypatch):
    rows = [outcome(id=i) for i in range(5)]
    monkeypatch.setattr(ml, "select_outcomes", lambda q: rows)
    found = ml.read_outcomes(ml.OutcomeQuery(team_id=21, key=Q.key, provider_team_id=1, limit=2))
    assert [m["move_id"] for m in found["moves"]] == [0, 1]
    assert found["total"] == 5 and found["summary"][0]["moves"] == 5 and found["format"] == "points"


# ---------------------------- the tool ---------------------------- #


def _run(name, raw, ctx):
    return asyncio.run(tools.run_tool(name, raw, ctx=ctx, allowed=tools.AGENT_TOOL_NAMES))


def test_get_move_outcomes_reads_an_owned_team_s_ledger(monkeypatch):
    seen = {}

    async def owned(ctx, team_id):
        if team_id != 21:
            from cv_core.errors import AppError
            raise AppError("TEAM_NOT_FOUND", f"Team {team_id} is not one of the user's teams")
        return SimpleNamespace(team_id=21), None

    async def query(team, **kw):
        seen.update(kw)
        return ml.OutcomeQuery(team_id=team.team_id, key=Q.key, provider_team_id=1, **kw)

    async def run_db(name, fn, *args):
        return fn(*args)

    monkeypatch.setattr(tools, "_owned", owned)
    monkeypatch.setattr(tools, "move_ledger_query", query)
    monkeypatch.setattr(tools, "run_db", run_db)
    monkeypatch.setattr(ml, "select_outcomes", lambda q: [outcome()])
    ctx = tools.ToolContext(user_id=42, conversation_id=1, build=None)

    ok = _run("get_move_outcomes", {"team_id": 21, "scope": "league", "source": ["dime"], "since": "2026-10-21"}, ctx)
    assert not ok.is_error
    body = json.loads(ok.content)
    assert body["team_id"] == 21 and body["scope"] == "league" and body["moves"][0]["add"]["player_id"] == 112
    assert seen == {"scope": "league", "sources": ("dime",), "nba_player_id": None, "since": date(2026, 10, 21),
                    "limit": 12}
    assert _run("get_move_outcomes", {"team_id": 99}, ctx).is_error
    assert _run("get_move_outcomes", {"team_id": 21, "source": ["auto"]}, ctx).is_error
    assert _run("get_move_outcomes", {"team_id": 21, "limit": 41}, ctx).is_error
