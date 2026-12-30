"""Each visitor has a quota of their own, only an authenticated identity can replace it, and it holds without Redis."""

import pytest
from starlette.requests import Request

from core import rate_limit
from core.rate_limit import get_rate_limit_key
from cv_core.errors import AppError

pytestmark = pytest.mark.unit

SOCKET = "203.0.113.42"


PRIVATE_SOCKET = "fd12:a5c:3b7e::1f"


def request(key=None, *, socket=SOCKET, **headers):
    """A header given a list is sent once for each value."""
    sent = {"x-api-key": key, **{name.replace("_", "-"): value for name, value in headers.items()}}
    return Request({
        "type": "http", "client": (socket, 1234),
        "headers": [
            (name.encode(), value.encode())
            for name, values in sent.items()
            for value in (values if isinstance(values, list) else [values]) if value
        ],
    })


@pytest.fixture(autouse=True)
def off_railway(monkeypatch):
    monkeypatch.setattr(rate_limit.settings, "railway_environment_name", None)


@pytest.fixture
def on_railway(off_railway, monkeypatch):
    monkeypatch.setattr(rate_limit.settings, "railway_environment_name", "production")


@pytest.mark.parametrize("key", [None, "cv_fake", "arbitrary-other-key"])
def test_unverified_headers_cannot_change_the_ip_bucket(key):
    assert get_rate_limit_key(request(key)) == SOCKET


def test_authenticated_key_has_an_independent_bucket(on_railway):
    req = request("cv_secret", x_real_ip="198.51.100.7")
    req.state.api_key_identity = "verified-digest"
    assert get_rate_limit_key(req) == "api_key:verified-digest"


def test_visitors_behind_railways_proxy_are_counted_apart(on_railway):
    first = get_rate_limit_key(request(x_real_ip="198.51.100.7"))
    second = get_rate_limit_key(request(x_real_ip="198.51.100.8"))
    assert (first, second) == ("198.51.100.7", "198.51.100.8")


def test_the_forwarded_list_a_caller_can_write_is_not_read(on_railway):
    assert get_rate_limit_key(request(x_forwarded_for="198.51.100.7")) == SOCKET


@pytest.mark.parametrize("sent", [None, "not an address", "198.51.100.7, 10.0.0.1"])
def test_without_a_visitor_address_the_socket_counts(on_railway, sent):
    assert get_rate_limit_key(request(x_real_ip=sent)) == SOCKET


def test_an_address_named_twice_is_not_believed(on_railway):
    assert get_rate_limit_key(request(x_real_ip=["198.51.100.7", "198.51.100.8"])) == SOCKET


def test_a_caller_on_the_private_network_cannot_name_another_visitor(on_railway):
    assert get_rate_limit_key(request(socket=PRIVATE_SOCKET, x_real_ip="198.51.100.7")) == PRIVATE_SOCKET


def test_off_railway_the_header_is_only_what_the_caller_says():
    assert get_rate_limit_key(request(x_real_ip="198.51.100.7")) == SOCKET


def test_one_ipv6_network_is_one_visitor(on_railway):
    keys = {get_rate_limit_key(request(x_real_ip=ip)) for ip in ("2001:db8:1:2::1", "2001:db8:1:2:ffff::9")}
    assert keys == {"2001:db8:1:2::/64"}
    assert get_rate_limit_key(request(x_real_ip="2001:db8:1:3::1")) not in keys


def test_an_ipv4_address_written_as_ipv6_is_the_same_visitor(on_railway):
    assert get_rate_limit_key(request(x_real_ip="::ffff:198.51.100.7")) == "198.51.100.7"


# ------------------------------- while Redis can't be reached ------------------------------- #

NO_REDIS = "redis://127.0.0.1:1/0"


def test_a_public_route_answers_and_still_counts():
    from fastapi import FastAPI, Request as Asked
    from fastapi.testclient import TestClient
    from slowapi.errors import RateLimitExceeded

    app = FastAPI()
    app.state.limiter = limiter = rate_limit.make_limiter(NO_REDIS)
    app.add_exception_handler(RateLimitExceeded, rate_limit.rate_limit_exceeded_handler)

    @app.get("/players")
    @limiter.limit("3/minute")
    def players(request: Asked):
        return {}

    client = TestClient(app, raise_server_exceptions=False)
    assert [client.get("/players").status_code for _ in range(4)] == [200, 200, 200, 429]


def test_a_guest_is_served_and_still_counted(monkeypatch):
    from limits import parse

    monkeypatch.setattr(rate_limit, "guest_counts", rate_limit.GuestCounts(NO_REDIS))
    monkeypatch.setattr(rate_limit, "_GUEST", parse("2/minute"))
    asked = request(socket="203.0.113.77")
    rate_limit.count_guest_call(asked, lane_plan=False)
    rate_limit.count_guest_call(asked, lane_plan=True)
    with pytest.raises(AppError) as refused:
        rate_limit.count_guest_call(asked, lane_plan=False)
    assert refused.value.status_code == 429
    rate_limit.count_guest_call(request(socket="203.0.113.78"), lane_plan=False)    # somebody else's quota is their own


def test_redis_is_asked_again_by_a_guests_own_call_and_not_by_every_one(monkeypatch):
    """Each ask of a silent Redis is a second's wait. No other route has to notice that it is back."""
    from types import SimpleNamespace

    from limits import parse

    clock, asked = [100.0], []
    monkeypatch.setattr(rate_limit, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    counts = rate_limit.GuestCounts("memory://")
    redis_is = {"back": False}

    def redis_hit(*_):
        asked.append(clock[0])
        if not redis_is["back"]:
            raise ConnectionError
        return True

    monkeypatch.setattr(counts, "_redis", SimpleNamespace(hit=redis_hit))
    one = (parse("2/minute"), "guest", "203.0.113.77")
    assert [counts.hit(*one) for _ in range(3)] == [True, True, False]      # one count all through the outage
    assert asked == [100.0]
    redis_is["back"] = True
    clock[0] += counts.REST_S
    assert counts.hit(*one) is True and asked == [100.0, 110.0]
