"""`first_values` answers what `json_parsing` answers, key by key, in one walk."""

import json
from pathlib import Path

import pytest

from services.leagues.espn_service import _PLAYER_KEYS
from cv_core.espn_vocab import first_values, json_parsing

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


def roster_entries():
    """Every roster entry (a dict with a `playerPoolEntry`) in the recorded matchup reads."""
    entries = []

    def collect(node):
        if isinstance(node, dict):
            if "playerPoolEntry" in node:
                entries.append(node)
            for value in node.values():
                collect(value)
        elif isinstance(node, list):
            for item in node:
                collect(item)

    for name in ("espn_matchup_h2h_category.json", "espn_matchup_h2h_points.json"):
        collect(json.loads((FIXTURES / name).read_text()))
    return entries


def as_json_parsing(found: dict, key):
    return found.get(key, [])   # json_parsing answers [] for a key it never finds


@pytest.mark.unit
def test_every_player_key_matches_on_real_roster_entries():
    entries = roster_entries()
    assert len(entries) > 20
    for entry in entries:
        found = first_values(entry, _PLAYER_KEYS)
        for key in _PLAYER_KEYS:
            assert as_json_parsing(found, key) == json_parsing(entry, key), key


@pytest.mark.unit
@pytest.mark.parametrize("data", [
    {"a": {"x": 1}, "x": 2},                            # depth first: the nested match wins
    {"x": 2, "a": {"x": 1}},                            # unless the shallow one comes first
    {"a": [{"b": 1}, {"x": 3}], "x": 4},                # through a list of dicts
    {"a": [[{"x": 5}]], "x": 6},                        # and a list of lists
    {"x": [1, 2], "a": {"x": 7}},                       # a list of scalars is a value
    {"x": [], "a": {"x": 8}},                           # so is an empty list
    {"a": {"y": None}, "y": 9},                         # None is a value too
    [{"x": 10}, {"x": 11}],                             # a list at the top
    {"a": {"b": {}}},                                   # no match at all
])
def test_first_match_order_is_json_parsings(data):
    found = first_values(data, ("x", "y", "z"))
    for key in ("x", "y", "z"):
        assert as_json_parsing(found, key) == json_parsing(data, key), key
