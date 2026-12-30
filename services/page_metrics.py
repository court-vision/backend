"""
What we measure about the website's visits: the pages that were opened, by how many people a day and where they came from,
and how fast the pages were for them (Backboard row `website-analytics`).

Each page says so itself, in a beacon (schemas/pages.py, the frontend's src/lib/page-visits.ts). Anyone can post one, so
nothing trusts it: the pages, the sites and the devices are closed lists, because what a point is about (its subject) is kept for
good in the daily totals. Its labels go with the point after 30 days. One of them is somebody else's word, the name of a site
that we have no word of our own for (James, 2026-12-30): it says which site, never who came from it, and the privacy page says so.

A person who is signed in is counted here like any other visitor. Which account used which desk is the business of
services/request_metrics.py.
"""

from __future__ import annotations

import re
from typing import Optional

from metrics_client import metric

from schemas.pages import PagesSeen

OPENED = metric("page.view", "Somebody opened a page of the website", subject="page")
VISITORS = metric("visitor.seen", "Somebody who opened the website that day, signed in or not, counted once",
                  subject="source")      # and the device: "google phone"
SPEED = metric("page.speed", "How long a page took for somebody, one of the web vitals", subject="vital",
               unit="ms")                # and the device: "lcp phone"
SHIFT = metric("page.shift", "How much a page jumped around while somebody had it open (CLS, a web vital)", subject="page")

DIRECT = "direct"           # typed in, a bookmark, an app that doesn't say, or a page of our own
ANOTHER = "another site"
ANOTHER_SEARCH = "another search"
# Read from the top: an address of Google's may be its mail, its AI or its store
_SITES = {site: re.compile(rf"(?:.+\.)?(?:{hosts})") for site, hosts in {
    DIRECT: r"courtvision\.dev|courtvisionaries\.live|accounts\.google\.com|localhost",      # signing in goes by Google and back
    "email": r"mail\.google\.com|com\.google\.android\.gm|outlook\.(?:com|live\.com|office\.com|office365\.com)|mail\.yahoo\.com|mail\.proton\.me",
    "ai chat": r"chatgpt\.com|openai\.com|claude\.ai|perplexity\.ai|gemini\.google\.com|copilot\.microsoft\.com|grok\.com",
    "chrome web store": r"chromewebstore\.google\.com|chrome\.google\.com",
    "google": r"google\.[a-z]{2,3}(?:\.[a-z]{2})?|com\.google\.android\.googlequicksearchbox",
    "bing": r"bing\.com",
    "duckduckgo": r"duckduckgo\.com",
    ANOTHER_SEARCH: r"search\.brave\.com|search\.yahoo\.com|ecosia\.org|startpage\.com|kagi\.com|baidu\.com|so\.com|yandex\.[a-z]{2,3}|qwant\.com",
    "reddit": r"reddit\.com|redd\.it|com\.reddit\.frontpage",
    "x": r"x\.com|twitter\.com|t\.co",
    "bluesky": r"bsky\.app",
    "facebook": r"facebook\.com|fb\.com|messenger\.com",
    "instagram": r"instagram\.com",
    "threads": r"threads\.(?:net|com)",
    "tiktok": r"tiktok\.com",
    "youtube": r"youtube\.com|youtu\.be",
    "discord": r"discord\.com|discordapp\.com",
    "linkedin": r"linkedin\.com|lnkd\.in",
    "hacker news": r"news\.ycombinator\.com",
    "github": r"github\.com|github\.io",
    "espn": r"espn\.com",
    "yahoo": r"yahoo\.com",
}.items()}


# A name that a site on the internet can have. Anything else that a program claims has none, and neither has a machine
# in somebody's home or office.
_NAME = re.compile(r"(?=.{4,100}$)(?!.*\.(?:local|localhost|lan|home|corp|internal|arpa)$)"
                   r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+(?:[a-z]{2,}|xn--[a-z0-9-]*[a-z0-9])")


def source_of(host: Optional[str]) -> tuple[str, Optional[str]]:
    """The word for the site that led somebody here, and the site's own name where that word stands for many."""
    if not host:
        return DIRECT, None
    host = re.sub(r":\d+$", "", host.lower()).removeprefix("www.")
    source = next((site for site, hosts in _SITES.items() if hosts.fullmatch(host)), ANOTHER)
    return source, host if source in (ANOTHER, ANOTHER_SEARCH) and _NAME.fullmatch(host) else None


def measure(seen: PagesSeen, visitor: str) -> None:
    """`visitor` tells them apart today and no longer (core/visitors.py)."""
    labels = {"who": seen.who, "device": seen.device, "country": seen.country}
    if seen.opened:
        OPENED.ok(page=seen.opened, **labels)
        # With every page they open: the first one of the day is kept
        source, site = source_of(seen.came_from)
        VISITORS.ok(source=f"{source} {seen.device}", once=visitor, who=seen.who, country=seen.country, site=site)
    for speed in seen.speeds:
        if speed.vital == "cls":
            SHIFT.ok(value=speed.value, page=speed.page, **labels)
        else:
            SPEED.ok(value=speed.value, vital=f"{speed.vital} {seen.device}", page=speed.page, who=seen.who,
                     country=seen.country)
