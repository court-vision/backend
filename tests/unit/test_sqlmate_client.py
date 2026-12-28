"""services/sqlmate_client.py: a request that finds sqlmate asleep is sent again until its server listens."""

import httpx
import pytest

from cv_core.errors import ServiceUnavailableError
from services import sqlmate_client

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.fixture
def sqlmate(monkeypatch):
    """Stands in for sqlmate: a call gets the next of `replies`. What was asked, and how long we waited, are kept."""
    replies, asked, waited = [], [], []

    def handle(request: httpx.Request) -> httpx.Response:
        asked.append((request.method, request.url.path))
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def sleep(seconds: float) -> None:
        waited.append(seconds)

    client = httpx.AsyncClient(base_url="http://sqlmate.test", transport=httpx.MockTransport(handle))
    monkeypatch.setattr(sqlmate_client, "_client", None)
    monkeypatch.setattr(sqlmate_client, "make_client", lambda: client)
    monkeypatch.setattr(sqlmate_client.asyncio, "sleep", sleep)
    return replies, asked, waited


def refused() -> httpx.ConnectError:
    return httpx.ConnectError("All connection attempts failed")


async def test_the_request_that_wakes_it_is_sent_again(sqlmate):
    replies, asked, waited = sqlmate
    replies += [refused(), httpx.Response(200, json=[1])]
    answer = await sqlmate_client.proxy_request("POST", "/query", json={})
    assert answer.json() == [1]
    assert asked == [("POST", "/query")] * 2 and waited == [1.0]


async def test_one_that_stays_down_is_unavailable_after_a_few_seconds(sqlmate):
    replies, asked, waited = sqlmate
    replies += [refused(), refused(), refused()]
    with pytest.raises(ServiceUnavailableError):
        await sqlmate_client.proxy_request("GET", "/schema")
    assert len(asked) == 3 and sum(waited) == 3.0


@pytest.mark.parametrize("failure", [httpx.ReadTimeout("slow"), httpx.RemoteProtocolError("closed halfway")])
async def test_what_may_have_reached_it_is_never_sent_twice(sqlmate, failure):
    replies, asked, waited = sqlmate
    replies.append(failure)
    with pytest.raises(ServiceUnavailableError):
        await sqlmate_client.proxy_request("POST", "/query", json={})
    assert len(asked) == 1 and waited == []


async def test_an_error_it_answers_is_passed_on(sqlmate):
    replies, asked, _ = sqlmate
    replies.append(httpx.Response(503, json={"error": "no"}))
    assert (await sqlmate_client.proxy_request("GET", "/schema")).status_code == 503
    assert len(asked) == 1
