"""A field that holds a message somebody has checked already, handed on as it came.

**Another service's.** Our contract says whose message it is (`x-message`, typestry's mark) and the
website's types take it from that service's own contract, so its fields are written down nowhere
here. Nothing checks them again on the way out: the client that read the answer has held it to that
contract already (services/numbers/fantasy_client.py).

    market: Annotated[features.PoolAnswer, HandedOn("ms")]      # all of it but how long it took

    class KeptWritePlan(ApiModel):                              # the message, and a field of ours beside its own
        model_config = beside(features.WritePlan)
        id: int

**Ours, kept since.** Models that were dumped and kept (services/desks/week_hold.py). The document has them
as the models, and the dumps go out as they are: to read them again would refuse one that the build
before this one kept.

    boards: AsKept[list[LineupState]]
"""
from __future__ import annotations

from typing import Annotated, Any, TypeVar

from pydantic import ConfigDict, GetCoreSchemaHandler, WithJsonSchema, WrapSerializer, WrapValidator
from pydantic_core import CoreSchema


def _mark(message: Any, without: tuple[str, ...]) -> dict[str, Any]:
    """Which contract a type of typestry's is from and its name there, and the fields that are taken out of it first."""
    package, _, document = message.__module__.partition(".")
    if package != "typestry" or not document:
        raise TypeError(f"{message!r} is not a message of another service's (typestry)")
    mark = {"x-message": f"{document.replace('_', '-')}/{message.__name__}"}
    return {**mark, "x-without": sorted(without)} if without else mark


class HandedOn:
    """On a field of a typestry message: hand it on. `without`: the fields the service takes out first."""

    def __init__(self, *without: str) -> None:
        self.without = without

    def __get_pydantic_core_schema__(self, message: Any, handler: GetCoreSchemaHandler) -> CoreSchema:
        said = {"type": "object", **_mark(message, self.without)}
        return handler.generate_schema(Annotated[dict[str, Any], WithJsonSchema(said)])


def beside(message: Any, *without: str) -> ConfigDict:
    """The `model_config` of a model whose own fields go beside a typestry message's, which it keeps as given.
    `without` as for `HandedOn`. One of its own that has a default may be missing from what is sent."""
    return ConfigDict(extra="allow", json_schema_extra=_mark(message, without),
                      json_schema_serialization_defaults_required=False)


def _as_it_is(kept: Any, _: Any):       # with a return type, the document would have that instead of the model
    return kept


Kept = TypeVar("Kept")
AsKept = Annotated[Kept, WrapValidator(_as_it_is), WrapSerializer(_as_it_is)]
