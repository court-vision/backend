"""
POST /v1/pages/seen: what a page of the website may say about a visit, and what is made of it. Anyone can post one, so what
matters is that nothing made up gets a place in the totals that are kept for good, and that nothing says who it was.
"""

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from freezegun import freeze_time
from metrics_client import recording

from api.v1.public import pages
from core import visitors
from core.rate_limit import limiter
from core.settings import settings
from services.measures.page_metrics import source_of

pytestmark = pytest.mark.unit

PHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 19_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/19.1 Mobile/15E148 Safari/604.1"
WEBSITE = "https://www.courtvision.dev"


def _seen(**changes) -> dict:
    return {"who": "visitor", "device": "phone", "country": "US", "came_from": "www.google.com", "opened": "/week?demo",
            "speeds": [], **changes}


@pytest.fixture
def post():
    """Sends a beacon, and gives back the points that came of it."""
    app = FastAPI()
    app.state.limiter = limiter
    app.include_router(pages.router, prefix="/v1")
    client = TestClient(app)
    limiter.reset()

    def sent(body, browser: str = PHONE, origin: str = WEBSITE) -> list[dict]:
        content = body if isinstance(body, bytes) else json.dumps(body).encode()
        with recording() as points:
            answer = client.post("/v1/pages/seen", content=content, headers={
                "Content-Type": "text/plain;charset=UTF-8", "User-Agent": browser, "Origin": origin})
        assert (answer.status_code, answer.content) == (204, b"")
        return points

    yield sent
    limiter.reset()


def test_a_page_that_was_opened_counts_and_so_does_its_visitor(post):
    page, visitor = post(_seen())
    assert (page["metric"], page["subject"]) == ("page.view", "/week?demo")
    assert page["labels"] == {"who": "visitor", "device": "phone", "country": "US"}
    assert (visitor["metric"], visitor["subject"]) == ("visitor.seen", "google phone")
    assert visitor["labels"] == {"who": "visitor", "country": "US"}


def test_a_visitor_is_the_same_all_day_and_nobody_tomorrow(post):
    def visitor(**how) -> str:
        return post(_seen(opened="/"), **how)[1]["id"]

    with freeze_time("2026-12-28 23:59:00"):
        first = visitor()
        assert visitor() == first
        assert visitor(browser=PHONE.replace("19_1", "18_0")) != first
    with freeze_time("2026-12-29 00:01:00"):
        assert visitor() != first


def test_no_point_says_who_it_was(post, monkeypatch):
    codes = []
    code_of = visitors.code_of
    monkeypatch.setattr(visitors, "code_of", lambda request: codes.append(code_of(request)) or codes[-1])
    said = json.dumps(post(_seen(came_from="someblog.com", speeds=[{"page": "/", "vital": "lcp", "value": 1}])))
    assert len(codes) == 1 and codes[0] not in said
    assert "testclient" not in said and "iPhone" not in said


def test_how_fast_it_was_is_kept_apart_by_device_and_how_much_it_moved_by_page(post):
    points = post(_seen(opened=None, speeds=[
        {"page": "/", "vital": "lcp", "value": 1834.5}, {"page": "/week", "vital": "cls", "value": 0.02}]))
    assert [(p["metric"], p["subject"], p["value"]) for p in points] == [
        ("page.speed", "lcp phone", 1834.5), ("page.shift", "/week", 0.02)]
    assert points[0]["labels"] == {"page": "/", "of": "lcp", "who": "visitor", "device": "phone", "country": "US"}


@pytest.mark.parametrize("speed", [
    {"page": "/made-up", "vital": "lcp", "value": 1}, {"page": "/", "vital": "speed", "value": 1},
    {"page": "/", "vital": "lcp", "value": -1}, {"page": "/", "vital": "lcp", "value": "1"},
    {"page": "/", "vital": "lcp", "value": 10 ** 400}, {"page": "/", "vital": "lcp"}, "lcp", None,
])
def test_a_speed_that_is_none_is_dropped_alone(post, speed):
    good = {"page": "/", "vital": "ttfb", "value": 80}
    assert [p["subject"] for p in post(_seen(opened=None, speeds=[speed, good]))] == ["ttfb phone"]


def test_what_somebody_makes_up_gets_no_place_of_its_own(post):
    assert post(_seen(opened="/made-up")) == []
    odd = post(_seen(country="United States", came_from="<script>"))
    assert odd[0]["labels"] == {"who": "visitor", "device": "phone"}
    assert (odd[1]["subject"], odd[1]["labels"]) == ("another site phone", {"who": "visitor"})
    assert post(_seen(came_from="x" * 300))[1]["subject"] == "direct phone"
    assert len(post(_seen(opened=None, speeds=[{"page": "/", "vital": "lcp", "value": 1}] * 50))) == 10


@pytest.mark.parametrize("body", [
    b"", b"not json", b"\xff\xfe", b"[]", b"{}", json.dumps(_seen(who="admin")).encode(),
    json.dumps(_seen(device="fridge")).encode(), json.dumps(_seen(speeds={})).encode(), b"[" * 15_000 + b"]" * 15_000,
])
def test_a_body_that_is_no_beacon_keeps_nothing(post, body):
    assert post(body) == []


@pytest.mark.parametrize("browser", [
    "", "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)", "python-requests/2.32",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) HeadlessChrome/140.0.0.0 Safari/537.36",
])
def test_a_program_is_no_visitor(post, browser):
    assert post(_seen(), browser=browser) == []


def test_in_production_only_the_website_itself_counts(post, monkeypatch):
    monkeypatch.setattr(settings, "railway_environment_name", "production")
    assert len(post(_seen())) == 2
    for origin in ("https://courtvision-git-a-change-jameslk3s-projects.vercel.app", "http://localhost:3000", ""):
        assert post(_seen(), origin=origin) == []


@pytest.mark.parametrize("host,site", [
    (None, "direct"), ("", "direct"), ("www.courtvision.dev", "direct"), ("accounts.google.com", "direct"),
    ("google.com", "google"), ("www.google.co.uk", "google"), ("WWW.GOOGLE.DE", "google"), ("mail.google.com", "email"),
    ("gemini.google.com", "ai chat"), ("chatgpt.com", "ai chat"), ("chromewebstore.google.com", "chrome web store"),
    ("old.reddit.com", "reddit"), ("t.co", "x"), ("x.com", "x"), ("fedex.com", "another site"),
    ("notreddit.com", "another site"), ("google.com.evil.example", "another site"), ("m.baidu.com", "another search"),
    ("localhost:3000", "direct"),
])
def test_where_somebody_came_from_is_one_of_a_few_words(host, site):
    assert source_of(host)[0] == site


@pytest.mark.parametrize("host,name", [
    ("someblog.com", "someblog.com"), ("WWW.Someblog.com:8443", "someblog.com"), ("someone.substack.com", "someone.substack.com"),
    ("xn--bcher-kva.example", "xn--bcher-kva.example"), ("shop.xn--p1ai", "shop.xn--p1ai"), ("www.so.com", "so.com"),
    ("www.google.com", None), ("old.reddit.com", None), ("chatgpt.com", None),      # their word says it
    ("192.168.1.7:8080", None), ("[::1]", None), ("nas.local", None), ("wiki.corp", None), ("intranet", None),
    ("some blog.com", None), ("<b>.com", None), ("-a.com", None), ("a..com", None), ("a" * 97 + ".com", None),
])
def test_a_site_without_a_word_of_its_own_keeps_its_name(post, host, name):
    page, visitor = post(_seen(came_from=host))
    assert visitor["labels"].get("site") == name
    # Only the visitor's labels, which go after 30 days: what the totals are kept by is still one of a few words
    assert "site" not in page["labels"] and (name is None or name not in visitor["subject"])
