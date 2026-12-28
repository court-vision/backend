"""What a turn's stream sends, held to what the API's document says of it (schemas/ai.AI_TURN_EVENTS)."""

from typing import Any

from pydantic import TypeAdapter

from schemas.ai import AI_TURN_EVENTS


def as_said(event: str, data: Any) -> None:
    """The document says every field is there, a null one too. The website's types are made from it, so one left out
    of a dict would be missing from a value whose type has it."""
    says = TypeAdapter(AI_TURN_EVENTS[event])
    _same_fields(data, says.dump_python(says.validate_python(data), mode="json"), event)


def _same_fields(sent: Any, said: Any, where: str) -> None:
    if isinstance(said, dict):
        assert sent.keys() == said.keys(), where
        for key, value in said.items():
            _same_fields(sent[key], value, f"{where}.{key}")
    elif isinstance(said, list):
        for i, (a, b) in enumerate(zip(sent, said, strict=True)):
            _same_fields(a, b, f"{where}[{i}]")
