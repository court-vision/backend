"""What the document says of a stream: each event by its name, and the messages in them among its others."""

from typing import Optional

import pytest
from pydantic import BaseModel

from core import event_stream
from core.event_stream import App, events_of

pytestmark = pytest.mark.unit


class Line(BaseModel):
    text: str
    note: Optional[str] = None


class Total(BaseModel):
    lines: int


@pytest.fixture(autouse=True)
def _own(monkeypatch):
    monkeypatch.setattr(event_stream, "_messages", {})


def _app(answers=None):
    app = App()

    @app.post("/draft", responses={200: events_of({"line": Line, "done": Total}, "A draft as it is written")})
    async def draft():
        return None

    if answers is not None:
        @app.get("/last", response_model=answers)
        async def last():
            return None
    return app


def test_each_event_is_said_by_its_name():
    document = _app(Line).openapi()

    events = document["paths"]["/draft"]["post"]["responses"]["200"]["content"]["text/event-stream"]["itemSchema"]["oneOf"]
    assert {e["properties"]["event"]["const"]: e["properties"]["data"]["contentSchema"] for e in events} == {
        "line": {"$ref": "#/components/schemas/Line"}, "done": {"$ref": "#/components/schemas/Total"}}
    assert document["components"]["schemas"]["Total"]["properties"]["lines"]["type"] == "integer"


def test_a_message_of_another_shape_under_the_name_is_refused():
    other = type("Line", (BaseModel,), {"__annotations__": {"words": int}})

    with pytest.raises(ValueError, match="Line in a stream"):
        _app(other).openapi()


def test_two_streams_with_messages_of_one_name_and_two_shapes_are_refused():
    events_of({"line": Line}, "A draft")
    events_of({"line": Line}, "Another, of the same lines")

    other = type("Line", (BaseModel,), {"__annotations__": {"words": int}})
    with pytest.raises(ValueError, match="Line in a stream isn't what another stream has"):
        events_of({"line": other}, "One of others")
