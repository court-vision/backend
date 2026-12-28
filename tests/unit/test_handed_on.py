"""A message handed on (schemas/handed_on.py): as it came, and in the document as whose it is."""

from typing import Annotated, Optional

import pytest
from pydantic import ValidationError
from typestry import features

from schemas.common import ApiModel
from schemas.handed_on import AsKept, HandedOn, beside
from schemas.lineup_editor import LineupState
from schemas.move_outcomes import MoveWindows

pytestmark = pytest.mark.unit


class Held(ApiModel):
    market: Annotated[features.PoolAnswer, HandedOn("ms", "day")]
    week: Optional[Annotated[features.TeamWeek, HandedOn()]] = None
    boards: AsKept[Optional[list[Optional[LineupState]]]] = None


class Beside(ApiModel):
    """A plan of the service's, and our name for it."""
    model_config = beside(features.WritePlan)

    id: int


def test_the_document_says_whose_message_it_is():
    says = Held.model_json_schema(mode="serialization")["properties"]
    assert says["market"] == {"title": "Market", "type": "object", "x-message": "features/PoolAnswer", "x-without": ["day", "ms"]}
    assert says["week"]["anyOf"] == [{"type": "object", "x-message": "features/TeamWeek"}, {"type": "null"}]
    plan = Beside.model_json_schema()
    assert plan["x-message"] == "features/WritePlan" and list(plan["properties"]) == ["id"] and plan["additionalProperties"] is True


def test_nothing_in_it_is_changed():
    """Not even what our copy of the contract doesn't know: a newer features may have sent it."""
    market = {"rows": [], "room": 2, "new": {"a": [1, None]}}
    assert Held.model_validate({"market": market}).model_dump(mode="json") == {"market": market, "week": None, "boards": None}
    assert Beside.model_validate({"kind": "add", "new": [1], "id": 3}).model_dump(mode="json") == {"id": 3, "kind": "add", "new": [1]}


def test_it_is_an_object():
    with pytest.raises(ValidationError):
        Held.model_validate({"market": ["rows"]})


@pytest.mark.filterwarnings("error")        # pydantic says so when it writes a value as a model that it isn't
def test_a_board_kept_by_an_older_build_is_still_sent():
    board = {"nba_date": "2026-12-25", "players": [{"player_id": 5104157}]}
    held = Held.model_validate({"market": {}, "boards": [None, board]})
    assert held.model_dump(mode="json")["boards"] == [None, board] and '"boards":[null,{"nba_date"' in held.model_dump_json()
    says = Held.model_json_schema(mode="serialization")
    assert says["properties"]["boards"]["anyOf"][0]["items"]["anyOf"][0] == {"$ref": "#/$defs/LineupState"}
    assert "roster_version" in says["$defs"]["LineupState"]["required"]


def test_only_a_type_of_typestrys_is_anothers():
    with pytest.raises(TypeError, match="not a message of another service's"):
        beside(LineupState)


def test_a_date_that_older_moves_were_kept_without_may_be_missing():
    """The rebuild wrote `through` from December 15, 2026 on, and never goes back to a league that went quiet before."""
    assert MoveWindows.model_json_schema(mode="serialization")["required"] == ["held_through"]
