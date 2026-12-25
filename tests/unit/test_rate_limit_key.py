"""Each visitor has a quota of their own, and only an authenticated identity can replace it."""

import pytest
from starlette.requests import Request

from core import rate_limit
from core.rate_limit import get_rate_limit_key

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
