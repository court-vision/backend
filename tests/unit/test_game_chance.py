"""The home side's chance at each score snapshot (`services/nba/game_chance`): what goes to the
features service, and what a sheet gets when it answers or can't. The model is the service's
(features `engine::game_chance`); the records query is tests/integration/test_game_chance_records.py.
"""

from __future__ import annotations

import asyncio
from datetime import date

import httpx
import pytest
from metrics_client import recording
from typestry import features

from schemas.teams import GameScoreSnapshot
from services.nba import game_chance
from tests import features_standin

pytestmark = pytest.mark.unit

GAME = "0022600357"
NIGHT = date(2026, 12, 14)
SIDES = {
    "SAS": {"season": {"games": 24, "margin": 120.0}, "last_season": {"games": 82, "margin": -164.0}},
    "LAC": {"season": {"games": 25, "margin": -40.0}, "last_season": None},
}


def snap(period, clock, home, away, status=2):
    return GameScoreSnapshot(captured_at="2026-12-15T01:15:50.696467", period=period, game_clock=clock,
                             home_score=home, away_score=away, game_status=status)


HISTORY = [snap(1, "PT12M00.00S", 0, 0), snap(2, "PT00M00.00S", 68, 52), snap(4, "PT00M00.00S", 120, 110, status=3)]


def said(*chances):
    return {"expected_margin": 4.2, "pregame": 0.62, "chances": list(chances), "ms": 0.1}


@pytest.fixture
def service(monkeypatch):
    """The features service as a list of what it was asked; `answer` is what it says back."""
    state = {"answer": said(0.62, 0.9, 1.0)}

    async def run_db(name, fn, *args):
        assert name == "games.chance_records"
        assert args == ("2026-27", NIGHT, "SAS", "LAC")
        return SIDES

    def answer(body):
        if isinstance(state["answer"], Exception):
            raise state["answer"]
        return state["answer"]

    monkeypatch.setattr(game_chance, "run_db", run_db)
    monkeypatch.setattr(game_chance.optimizer_client, "enabled", lambda: True)
    return features_standin.says(monkeypatch, answer), state


def chances(history=HISTORY, game_id=GAME):
    out = asyncio.run(game_chance.with_chances(history, game_id=game_id, game_date=NIGHT, home="SAS", away="LAC"))
    return [s.home_win_chance for s in out], out


def test_every_snapshot_gets_the_service_s_chance(service):
    sent, _ = service
    with recording() as points:
        got, out = chances()
    [point] = points
    assert (point["metric"], point["subject"], point["outcome"]) == ("features.answer", features.GAMES_CHANCE.name, "ok")
    assert got == [0.62, 0.9, 1.0]
    # the snapshots are otherwise as they came
    assert [(s.period, s.game_clock, s.home_score, s.away_score) for s in out] == \
        [(s.period, s.game_clock, s.home_score, s.away_score) for s in HISTORY]
    assert sent == [(features.GAMES_CHANCE, {
        "home": SIDES["SAS"], "away": SIDES["LAC"],
        "moments": [
            {"period": 1, "clock": "PT12M00.00S", "home_score": 0, "away_score": 0, "status": 2},
            {"period": 2, "clock": "PT00M00.00S", "home_score": 68, "away_score": 52, "status": 2},
            {"period": 4, "clock": "PT00M00.00S", "home_score": 120, "away_score": 110, "status": 3},
        ],
    })]


def test_a_snapshot_the_service_could_not_read_has_none(service):
    _, state = service
    state["answer"] = said(0.62, None, 1.0)
    assert chances()[0] == [0.62, None, 1.0]


@pytest.mark.parametrize("answer", [
    httpx.ConnectError("refused"),
    said(0.62, 0.9),                          # one short
    said(0.62, 1.4, 1.0),                     # not a chance
    said(0.62, True, 1.0),                    # and three that aren't the contract's
    {"error": "nope"},
    ["not", "an", "object"],
])
def test_a_service_that_can_t_answer_leaves_no_chance(service, answer):
    _, state = service
    state["answer"] = answer
    with recording() as points:
        assert chances()[0] == [None, None, None]
    [point] = points
    assert (point["subject"], point["outcome"], point["detail"]) == (features.GAMES_CHANCE.name, "failed", {"game": GAME})


def test_nothing_is_asked_without_snapshots_the_service_or_a_season(service, monkeypatch):
    sent, _ = service
    assert chances(history=[])[0] == []
    assert chances(game_id="not-a-game")[0] == [None, None, None]
    monkeypatch.setattr(game_chance.optimizer_client, "enabled", lambda: False)
    assert chances()[0] == [None, None, None]
    assert sent == []


def test_an_ask_past_the_limit_shows_no_chance_and_frees_nothing(service, monkeypatch):
    sent, state = service
    monkeypatch.setattr(game_chance, "_in_flight", game_chance.AT_ONCE)
    assert chances()[0] == [None, None, None]
    assert sent == [] and game_chance._in_flight == game_chance.AT_ONCE


def test_every_ask_gives_its_slot_back(service):
    _, state = service
    chances()
    state["answer"] = httpx.ConnectError("refused")
    chances()
    assert game_chance._in_flight == 0


def test_a_sheet_misses_its_chance_only_when_the_service_was_asked_and_gave_none(service, monkeypatch):
    _, answered = chances()
    assert not game_chance.missing(answered, GAME)
    assert game_chance.missing(HISTORY, GAME)
    assert not game_chance.missing([], GAME)
    assert not game_chance.missing(HISTORY, "not-a-game")
    monkeypatch.setattr(game_chance.optimizer_client, "enabled", lambda: False)
    assert not game_chance.missing(HISTORY, GAME)
