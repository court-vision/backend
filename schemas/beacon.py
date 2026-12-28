"""
What the models of beacons share (core/beacon.py has the routes' half).

Anyone can post one, so a beacon's model is also its check. Whatever it is sent, it never raises: an entry that isn't one
is dropped alone (`OnErrorOmit`), an odd word is unknown (`or_unknown`), and a body that can't be read holds nothing.
"""

from __future__ import annotations

from typing import Any, ClassVar, Mapping, Optional, Self

from pydantic import BaseModel, ModelWrapValidatorHandler, ValidationError, ValidatorFunctionWrapHandler, model_validator
from pydantic_core import from_json


def or_unknown(value: Any, read: ValidatorFunctionWrapHandler) -> Optional[str]:
    """For a `WrapValidator`: null in place of what doesn't fit."""
    try:
        return read(value)
    except ValidationError:
        return None


class Beacon(BaseModel):
    NOTHING: ClassVar[Mapping[str, Any]]
    """its fields when there is nothing in it to keep"""

    @model_validator(mode="wrap")
    @classmethod
    def _or_nothing(cls, sent: Any, read: ModelWrapValidatorHandler[Self]) -> Self:
        """The browser labels a beacon text/plain, so its JSON gets here unread."""
        try:
            return read(from_json(sent) if isinstance(sent, bytes) else sent)
        except ValueError:
            return cls.model_construct(**cls.NOTHING)
