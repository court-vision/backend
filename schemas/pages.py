"""
What a page of the website says when somebody opens it, and how fast it was for them (POST /v1/pages/seen).

A page types its beacon by these models (`bun run generate:api`), and they are also the check (schemas/beacon.py).
"""

from __future__ import annotations

from typing import Annotated, Literal, Optional

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, OnErrorOmit, WrapValidator

from schemas.beacon import Beacon, or_unknown

# Every page there is, so that nobody can make one up: how often each was opened is kept for good. A new page of the
# website goes in here first; the frontend's test of its pages (src/lib/__tests__/page-visits.test.ts) says when one is missing.
Page = Literal[
    "/", "/home", "/week", "/draft", "/draft/room", "/draft/recap", "/scout", "/team", "/ai", "/developer", "/account",
    "/sign-in", "/sign-up", "/cv", "/app/sign-in", "/app/signed-in", "/privacy", "not found",
    # On sample data, which opens signed out
    "/home?demo", "/week?demo", "/draft?demo", "/draft/room?demo", "/draft/recap?demo", "/scout?demo", "/team?demo",
    "/ai?demo", "/developer?demo", "/account?demo",
]
Vital = Literal["ttfb", "fcp", "lcp", "inp", "cls"]

# One of each, and a few again: a page that comes back from the browser's cache is measured anew.
MAX_SPEEDS = 10
# A page that took longer was asleep in a tab.
MAX_VALUE = 120_000


class PageSpeed(BaseModel):
    """One of the web vitals (https://web.dev/articles/vitals) of one page."""

    model_config = ConfigDict(strict=True, use_attribute_docstrings=True)

    page: Page
    vital: Vital
    value: Annotated[float, Field(ge=0, le=MAX_VALUE, allow_inf_nan=False)]
    """in milliseconds; for `cls`, the share of the screen that moved times how far it did"""


class PagesSeen(Beacon):
    """One beacon: a page that was just opened, or how fast the pages before it were."""

    model_config = ConfigDict(use_attribute_docstrings=True)
    NOTHING = {"who": "visitor", "device": "computer", "country": None, "came_from": None, "opened": None, "speeds": []}

    who: Literal["visitor", "guest", "user"]
    """signed out, looking at a league without an account, or signed in"""
    device: Literal["phone", "tablet", "computer"]
    country: Annotated[Optional[str], Field(pattern=r"^[A-Z]{2}$"), WrapValidator(or_unknown)]
    """two letters, as Vercel's edge says; null when it didn't"""
    came_from: Annotated[Optional[str], Field(max_length=253), WrapValidator(or_unknown)]
    """the host of the page with the link that led here; null when there was none, or it was ours"""
    opened: Annotated[Optional[Page], WrapValidator(or_unknown)]
    """null in a beacon that only has speeds"""
    speeds: Annotated[list[OnErrorOmit[PageSpeed]], AfterValidator(lambda sent: sent[:MAX_SPEEDS])]
    """at most 10: any more are dropped"""
