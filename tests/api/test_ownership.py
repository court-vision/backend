"""
Ownership enforcement for team-scoped internal routes.

A caller-supplied team_id is only honored when the team belongs to the
authenticated user; otherwise the route returns 404 before any service is
invoked.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from schemas.common import ApiStatus
from schemas.matchup import SeasonSummaryResp


def _fake_user(user_id: int = 42) -> MagicMock:
    user = MagicMock()
    user.user_id = user_id
    return user


OWNED_TEAM = SimpleNamespace(team_id=7, user_id_id=42, league_info="{}")

TEAM_SCOPED_PATHS = [
    "/v1/internal/matchups/current/999",
    "/v1/internal/matchups/live/999",
    "/v1/internal/matchups/history/999",
    "/v1/internal/matchups/week/999",
    "/v1/internal/matchups/week/999?matchup_period=3",
    "/v1/internal/matchups/past-weeks/999",
    "/v1/internal/matchups/upcoming-weeks/999",
    "/v1/internal/matchups/season-summary/999",
    "/v1/internal/teams/999/league",
    "/v1/internal/teams/999/activity",
]

@pytest.fixture
def as_user_42(monkeypatch):
    from services.accounts import user_sync_service

    monkeypatch.setattr(
        user_sync_service.UserSyncService,
        "get_or_create_user",
        staticmethod(lambda clerk_id, email: _fake_user(42)),
    )


def _patch_team_lookup(monkeypatch, result):
    """Stub the owned-team query where it is bound."""
    from api import deps

    calls = []

    def fake_lookup(team_id, user_id):
        calls.append((team_id, user_id))
        return result

    monkeypatch.setattr(deps, "ensure_team_owned", fake_lookup)
    return calls


# ---- Team-scoped routes ----

@pytest.mark.api
@pytest.mark.parametrize("path", TEAM_SCOPED_PATHS)
def test_team_routes_404_when_team_not_owned(authed_client, as_user_42, monkeypatch, path):
    calls = _patch_team_lookup(monkeypatch, None)

    res = authed_client.get(path)

    assert res.status_code == 404
    assert calls == [(999, 42)]


@pytest.mark.api
def test_season_summary_route_uses_owned_team(authed_client, as_user_42, monkeypatch):
    from services.desks import matchup_service

    _patch_team_lookup(monkeypatch, OWNED_TEAM)
    captured = {}

    async def fake_summary(team_id):
        captured["team_id"] = team_id
        return SeasonSummaryResp(status=ApiStatus.SUCCESS, message="ok", data=None)

    monkeypatch.setattr(matchup_service.MatchupService, "get_season_summary", staticmethod(fake_summary))

    res = authed_client.get("/v1/internal/matchups/season-summary/7")

    assert res.status_code == 200
    assert captured["team_id"] == 7

