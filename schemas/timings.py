"""
What the browser sends back about its own calls to this api (POST /v1/timings/browser).

A page types its beacon by these models (`bun run generate:api`). Anyone can post one, so they are also the
check: an entry that isn't a timing is dropped alone, and a body that can't be read holds none.
"""

from __future__ import annotations

from typing import Annotated, Any, Optional

from pydantic import (AfterValidator, BaseModel, ConfigDict, Field, ModelWrapValidatorHandler, OnErrorOmit, ValidationError,
                      ValidatorFunctionWrapHandler, WrapValidator, model_validator)
from pydantic_core import from_json

# Entries per beacon; the frontend sends at most this many at once.
MAX_ENTRIES = 100
# A timing longer than this is a tab put to sleep, not a trip.
MAX_MS = 120_000


def _or_unknown(value: Any, read: ValidatorFunctionWrapHandler) -> Optional[str]:
    try:
        return read(value)
    except ValidationError:
        return None


Milliseconds = Annotated[float, Field(ge=0, le=MAX_MS, allow_inf_nan=False), AfterValidator(lambda ms: round(ms, 1))]


class BrowserTiming(BaseModel):
    """What only the browser saw of one call. The page rounds each time to a tenth of a millisecond."""

    model_config = ConfigDict(strict=True, use_attribute_docstrings=True)

    key: str = Field(pattern=r"^[0-9a-f]{16}$")
    """the call's own, from the `cv` entry of its Server-Timing header"""
    setup_ms: Milliseconds
    """DNS, TCP and TLS for a new connection; 0 on a reused one"""
    transit_ms: Milliseconds
    """the request leaving to the reply's last byte, less the api's own time: the trip both ways"""
    queued_ms: Milliseconds
    """the fetch starting to the request leaving, less setup: the browser's queue and any CORS preflight"""
    protocol: Annotated[Optional[str], Field(pattern=r"^[a-z0-9./-]{1,16}$"), WrapValidator(_or_unknown)]
    """as the browser names it (h2, h3); null when it doesn't say"""


class BrowserTimings(BaseModel):
    """One beacon: the calls that finished since the last."""

    model_config = ConfigDict(use_attribute_docstrings=True)

    timings: Annotated[list[OnErrorOmit[BrowserTiming]], AfterValidator(lambda sent: sent[:MAX_ENTRIES])]
    """at most 100: any more are dropped"""

    @model_validator(mode="wrap")
    @classmethod
    def _or_nothing(cls, sent: Any, read: ModelWrapValidatorHandler[BrowserTimings]) -> BrowserTimings:
        """The browser labels a beacon text/plain (api/v1/public/timings.py), so its JSON gets here unread."""
        try:
            return read(from_json(sent) if isinstance(sent, bytes) else sent)
        except ValueError:
            return cls.model_construct(timings=[])
