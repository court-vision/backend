"""
Every league route of the Team desk reads the league from our own copy (services/leagues/league_reader.py), for the
team it was asked for, and hands it to what works the answer out.
"""

from types import SimpleNamespace

import pytest

from cv_core.errors import AppError
from schemas.common import LeagueInfo

LEAGUE_INFO = '{"provider": "espn", "league_id": 1, "team_name": "T", "year": 2027}'


@pytest.mark.api
@pytest.mark.parametrize("method, path, work", [
    ("GET", "projections", "league_projection"),
    ("GET", "values", "league_values"),
    ("GET", "streaming-line", "streaming_line"),
    ("POST", "moves/test", "move_test"),
    ("GET", "trades", "find_trades"),
])
def test_the_league_is_read_from_our_copy(authed_client, as_user_42, monkeypatch, method, path, work):
    from api import deps
    from api.v1.internal import teams as teams_routes
    team = SimpleNamespace(team_id=7, user_id_id=42, league_info=LEAGUE_INFO)
    ours, seen = object(), []

    async def hydrate(_team):
        return LeagueInfo.model_validate_json(LEAGUE_INFO)

    async def read(asked):
        assert (asked.team_id, asked.user_id) == (7, 42)
        return ours

    async def stop(*args, league_now, **kwargs):
        seen.append(league_now)
        raise AppError("SEEN", "Far enough")
    monkeypatch.setattr(deps, "ensure_team_owned", lambda team_id, user_id: team)
    monkeypatch.setattr(teams_routes, "load_owned_league_info", hydrate)
    monkeypatch.setattr(teams_routes.league_reader, "read", read)
    monkeypatch.setattr(teams_routes, work, stop)

    body = {"json": {"add": [91]}} if method == "POST" else {}
    res = authed_client.request(method, f"/v1/internal/teams/7/league/{path}", **body)
    assert res.json()["error_code"] == "SEEN" and seen == [ours]
