"""
GET /v1/internal/teams/{id}/player-lines and the demo's GET /v1/week/sample/player-lines over the test
app, the table read stood in for (tests/integration/test_player_lines_integration.py reads a real one).
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from schemas.player_lines import PlayerLine, PlayerLinesData
from services import player_lines_service as svc
from services.sample_week import week as sample

pytestmark = pytest.mark.api

WEMBY = 1641705
PATH = "/v1/internal/teams/7/player-lines"


@pytest.fixture
def owned(monkeypatch):
    from api import deps
    from services import user_sync_service
    user = MagicMock(); user.user_id = 42
    monkeypatch.setattr(user_sync_service.UserSyncService, "get_or_create_user", staticmethod(lambda c, e: user))
    monkeypatch.setattr(deps, "ensure_team_owned", lambda team_id, user_id: SimpleNamespace(team_id=7, user_id_id=42))


@pytest.fixture
def reads(monkeypatch):
    calls = []

    async def direct(name, fn, *args):
        calls.append(args)
        window = next(a for a in args if isinstance(a, str))
        return PlayerLinesData(window=window, season="2026-27", lines=[PlayerLine(
            nba_player_id=WEMBY, gp=7, fpts=52.1, min=33.4, pts=26.0, reb=11.3, ast=3.9, stl=1.1, blk=3.7, tov=3.0,
            fg3m=2.4, fg_pct=49.1, ft_pct=None)])

    monkeypatch.setattr(svc, "run_db", direct)
    return calls


def test_a_window_of_any_number_of_games(authed_client, owned, reads):
    r = authed_client.get(PATH, params={"window": "l7", "nba_ids": [WEMBY, 1642843]})
    assert r.status_code == 200, r.text
    assert reads == [(7, [WEMBY, 1642843], "l7")]
    data = r.json()["data"]
    assert (data["window"], data["season"]) == ("l7", "2026-27")
    assert data["lines"][0]["gp"] == 7 and data["lines"][0]["fpts"] == 52.1 and data["lines"][0]["ft_pct"] is None


@pytest.mark.parametrize("window", ["l0", "l100", "7", "last_7", "l-3", "L7", ""])
def test_a_window_that_isn_t_one_is_refused(authed_client, owned, reads, window):
    assert authed_client.get(PATH, params={"window": window, "nba_ids": [WEMBY]}).status_code == 422
    assert reads == []


def test_more_players_than_a_market_lists_are_refused(authed_client, owned, reads):
    r = authed_client.get(PATH, params={"nba_ids": list(range(1, svc.MAX_PLAYERS + 2))})
    assert r.status_code == 422 and r.json()["error_code"] == "PLAYER_LINES_TOO_MANY_PLAYERS"
    assert reads == []


def test_the_demo_reads_its_own_players_for_anyone(client, reads):
    r = client.get("/v1/week/sample/player-lines", params={"window": "l12"})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["window"] == "l12"
    [(ids, window, scoring)] = reads
    assert window == "l12" and scoring.is_default
    assert set(ids) >= {f.nba_player_id for f in sample.free_agents()} and len(ids) <= svc.MAX_PLAYERS
    assert client.get("/v1/week/sample/player-lines", params={"window": "l0"}).status_code == 422
