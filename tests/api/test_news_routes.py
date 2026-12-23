"""
HTTP contract for step 6 of the Dime autopilot plan: the public news read,
GET /v1/players/{id}/news.
"""

from datetime import datetime, timezone

import pytest

from cv_core import pipeline_auth
from services import news_service

pytestmark = pytest.mark.api

AT = datetime(2026, 11, 5, 3, 12, tzinfo=timezone.utc)


@pytest.fixture
def token(monkeypatch):
    monkeypatch.setattr(pipeline_auth, "PIPELINE_API_TOKEN", "pipe-token")


def item(news_id=1):
    return news_service.Item(id=news_id, source="rotowire_rss", kind="injury", headline="Vit Krejci: Suffers leg fracture",
                             body="Krejci suffered a left leg fracture.", url="https://www.rotowire.com/x",
                             attribution="Rotowire", published_at=AT, players=((1630249, "Vit Krejci"),), teams=("ATL",))


def test_a_player_s_news_carries_the_blurb(client, monkeypatch):
    calls = []

    async def player_news(player_id, *, days=7, limit=20, now=None):
        calls.append((player_id, days, limit))
        return [item()]

    monkeypatch.setattr(news_service, "player_news", player_news)
    r = client.get("/v1/players/1630249/news?days=3")
    assert r.status_code == 200, r.text
    assert calls == [(1630249, 3, 20)]
    assert r.json()["data"]["items"][0]["body"] == "Krejci suffered a left leg fracture."
