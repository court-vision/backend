"""
The features service, stood in for.

No Rust binary runs in the backend's tests, and since Rust plan step 5d no Python works out what the
service works out. A test that needs an answer of the service's sets one of these up in its place
(`serve`): each stand-in answers from nothing but what the request carries, in the service's own
shape, by a rule small enough to work by hand. None of them is the service's arithmetic. That is
checked in the features repo, against fixtures the backend's own Python made before it was deleted
(`fantasy/tests/`). What the backend's tests check is the other half: that the request carries
what the stored rows hold, and that the answer is laid out as the readers show it.
"""

from __future__ import annotations

import json
from collections import deque
from typing import Any, Callable, Mapping

from pydantic import SecretStr

from core.settings import settings
from services import optimizer_client, optimizer_shadows

STATS_CATEGORIES = "/v1/stats/categories"

Answer = Callable[[dict], dict]


def serve(monkeypatch, routes: Mapping[str, Answer]) -> list[tuple[str, dict]]:
    """Set the features service up, with `routes` (path -> stand-in) answering for it. Returns
    what it was asked, in order: (path, payload). A path with no stand-in fails the test, and so
    does a payload the wire couldn't carry."""
    asked: list[tuple[str, dict]] = []

    def post(path: str, payload: dict, timeout: Any) -> dict:
        json.dumps(payload, allow_nan=False)
        asked.append((path, payload))
        if path not in routes:
            raise AssertionError(f"the features service was asked {path}, which this test doesn't stand in for")
        return routes[path](payload)

    monkeypatch.setattr(settings, "features_token", SecretStr("t0ken"))
    monkeypatch.setattr(optimizer_client, "FEATURES_SERVER_ENDPOINT", "http://features.test:8080")
    monkeypatch.setattr(optimizer_shadows, "_rows", deque())
    monkeypatch.setattr(optimizer_client, "post", post)
    return asked


def no_service(monkeypatch) -> None:
    """Nobody answers, whatever this machine's settings say: the features service isn't set up."""
    monkeypatch.setattr(optimizer_client, "FEATURES_SERVER_ENDPOINT", "")


def stats_categories(payload: dict) -> dict:
    """`POST /v1/stats/categories`, by hand. A player's z in a category is his figure there (a
    rate: makes over attempts, 0 with none) less the pool's mean, turned round for a category
    where lower is better; his score is their sum and his value 25 + 5 x score, never below zero;
    best first, equal scores by the tiebreak, then as sent. With a matchup each weight is
    1 / (1 + the margin's size), and the matchup value is the value with each z weighed."""
    rows, categories = payload["rows"], payload["categories"]

    def figure(r: dict, c: dict):
        if c["numerator"] is None:
            return r["line"][c["key"]]
        makes, attempts = r["line"][c["numerator"]], r["line"][c["denominator"]]
        return makes / attempts if attempts > 0 else None

    weights = None
    if "matchup" in payload:
        sides = {c["key"]: c["higher_is_better"] for c in categories}
        weights = [{"key": m["key"], "margin": round((m["you"] - m["opp"]) * (1 if sides[m["key"]] else -1), 2),
                    "weight": round(1.0 / (1.0 + abs(m["you"] - m["opp"])), 3)} for m in payload["matchup"]["margins"]]
    out = []
    for r in rows:
        values, z = {}, {}
        for c in categories:
            mine = figure(r, c)
            everyone = [figure(other, c) or 0.0 for other in rows]
            values[c["key"]] = None if mine is None else round(mine, 4)
            z[c["key"]] = round(((mine or 0.0) - sum(everyone) / len(everyone)) * (1 if c["higher_is_better"] else -1), 3)
        score = round(sum(z.values()), 3)
        weighed = None
        if weights is not None:
            weighed = max(0.0, round(25.0 + 5.0 * sum(w["weight"] * z[w["key"]] for w in weights), 1))
        out.append({"id": r["id"], "values": values, "z": z, "score": score,
                    "value": max(0.0, round(25.0 + 5.0 * score, 1)), "matchup_value": weighed,
                    "tiebreak": r["tiebreak"]})
    out.sort(key=lambda r: (-r["score"], -r["tiebreak"]))
    return {"rows": [{k: v for k, v in r.items() if k != "tiebreak"} for r in out], "weights": weights, "ms": 0.9}
