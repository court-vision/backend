"""
What a stream of server-sent events holds, said in the app's OpenAPI document.

FastAPI says it only of a route that yields its events, and leaves out what each is called. A route that answers with
a stream of its own says it with `events_of`, in the words of OpenAPI 3.2 (`itemSchema`), which typestry reads: so the
website has the type of each event from here.
"""

from typing import Any

from fastapi import FastAPI
from fastapi.encoders import jsonable_encoder
from fastapi.openapi.models import Schema
from pydantic import TypeAdapter

_messages: dict[str, Any] = {}     # what the events of every stream hold, by name


def events_of(events: dict[str, Any], description: str) -> dict[str, Any]:
    """A route's 200 that is a stream of `events`: the type of each one's data, by what the event is called."""
    shapes, shared = TypeAdapter.json_schemas(
        [(name, "serialization", TypeAdapter(data)) for name, data in events.items()],
        ref_template="#/components/schemas/{model}")
    for name, schema in shared.get("$defs", {}).items():
        # As FastAPI writes the document's own: without what is null
        said = jsonable_encoder(Schema(**schema), by_alias=True, exclude_none=True)
        if _messages.setdefault(name, said) != said:
            raise ValueError(f"{name} in a stream isn't what another stream has under that name")
    return {"description": description, "content": {"text/event-stream": {"itemSchema": {"oneOf": [
        {"type": "object", "required": ["event", "data"], "properties": {
            "event": {"const": name},
            "data": {"type": "string", "contentMediaType": "application/json",
                     "contentSchema": shapes[(name, "serialization")]}}}
        for name in events]}}}}


class App(FastAPI):
    """FastAPI, with the messages that its streams hold among the document's others."""

    def openapi(self) -> dict[str, Any]:
        document = super().openapi()
        schemas = document["components"]["schemas"]
        for name, schema in _messages.items():
            if schemas.setdefault(name, schema) != schema:
                raise ValueError(f"{name} in a stream isn't what the app's other answers have under that name")
        return document
