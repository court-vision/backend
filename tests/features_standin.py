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
DRAFT_RECAP = "/v1/draft/recap"
DRAFT_MOCK = "/v1/draft/mock"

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


def _places(figures: Mapping[Any, float], lower_is_better: bool = False) -> dict[Any, float]:
    """Everyone's place by their figure, best first; equal figures share the average place."""
    sign = -1.0 if lower_is_better else 1.0
    return {
        who: sum(1 for other in figures.values() if sign * other > sign * mine)
        + (sum(1 for other in figures.values() if other == mine) + 1) / 2
        for who, mine in figures.items()
    }


def draft_recap(payload: dict) -> dict:
    """`POST /v1/draft/recap`, by hand. A player's value is the points per game the board's pool
    carries for him (`fpts_avg`; anyone without one has no value) and his rank his place by it.
    ESPN's rank, ADP and price are the ones the board's people carry. A pick's surplus is the rank
    less the pick's number; over the slot is his value (or ESPN's price) less that of the player
    ranked at the pick's number. An auction has no slots: it prices a pick against its bid. A seat
    sums its picks, the seats are placed by what the room grades on (best first, equal seats
    sharing the average place) and lettered A to F by place. The standings place the seats by
    total value; in a category league by each category's summed line, a point a place."""
    board, snake = payload["board"], payload["draft_type"] != "auction"
    pool = {p["player_id"]: p for p in board["players"]}
    value = {pid: round(p["fpts_avg"], 1) for pid, p in pool.items() if p["fpts_avg"] is not None}
    ladder = sorted(value, key=lambda pid: (-value[pid], pid))
    cv_rank = {pid: place for place, pid in enumerate(ladder, start=1)}
    people = {p["player_id"]: p for p in board["people"]}
    price = {pid: p["auction"] for pid, p in people.items() if p.get("auction") is not None}
    espn_at = {p["rank"]: pid for pid, p in people.items() if p["rank"] is not None}
    graded_by = {("espn", True): "market_value_over_slot", ("espn", False): "market_value_over_bid",
                 ("cv", True): "value_over_slot", ("cv", False): "value"}[(payload["grade_basis"], snake)]

    picks = []
    for pick in payload["picks"]:
        n, pid = pick["overall_pick"], pick["player_id"]
        person = people.get(pid, {})
        mine, espn = value.get(pid), price.get(pid)
        par = value[ladder[n - 1]] if n <= len(ladder) else 0.0
        espn_par = price.get(espn_at.get(n), 0.0)
        picks.append({
            "overall_pick": n, "player_id": pid, "team": pool[pid]["team"] if pid in pool else None,
            "value": mine, "cv_rank": cv_rank.get(pid), "market_rank": person.get("rank"), "adp": person.get("adp"),
            "surplus_cv": cv_rank[pid] - n if pid in cv_rank else None,
            "surplus_market": round(person["adp"] - n, 1) if person.get("adp") is not None else None,
            "value_over_slot": round(mine - par, 1) if snake and mine is not None else None,
            "market_value": espn,
            "surplus_espn": person["rank"] - n if person.get("rank") is not None else None,
            "market_value_over_slot": round(espn - espn_par, 1) if snake and espn is not None else None,
            "market_value_over_bid": (round(espn - pick["bid"], 1)
                                      if not snake and espn is not None and pick["bid"] is not None else None),
        })

    sent = {pick["overall_pick"]: pick for pick in payload["picks"]}
    slots = sorted({pick["slot"] for pick in payload["picks"] if pick["slot"] is not None})
    of = {slot: [p for p in picks if sent[p["overall_pick"]]["slot"] == slot] for slot in slots}

    def total(slot: int, field: str) -> float:
        return round(sum(p[field] for p in of[slot] if p[field] is not None), 1)

    graded = {slot: total(slot, graded_by) for slot in slots}
    place = _places(graded)
    my_slot = board["room"]["my_slot"]
    seats = []
    for slot in slots:
        counted = sorted((p for p in of[slot] if p[graded_by] is not None), key=lambda p: p[graded_by])
        seats.append({
            "slot": slot,
            "espn_team_id": next((sent[p["overall_pick"]]["espn_team_id"] for p in of[slot]
                                  if sent[p["overall_pick"]]["espn_team_id"] is not None), None),
            "is_me": (slot == my_slot if my_slot is not None
                      else any(sent[p["overall_pick"]]["by_me"] for p in of[slot])),
            "picks": len(of[slot]),
            "unscored": sum(1 for p in of[slot] if p["value"] is None),
            "total_value": total(slot, "value"),
            "value_over_slot": total(slot, "value_over_slot") if snake else None,
            "market_value_over_slot": total(slot, "market_value_over_slot") if snake else None,
            "market_value_over_bid": None if snake else total(slot, "market_value_over_bid"),
            "unpriced": sum(1 for p in of[slot] if p["market_value"] is None),
            "grade": "ABCDF"[min(int(place[slot]), 5) - 1],
            "position": place[slot],
            "best_pick": counted[-1]["overall_pick"] if counted else None,
            "worst_pick": counted[0]["overall_pick"] if counted else None,
        })

    standings = []
    categories = board["league"]["categories"]
    if categories:
        lines = {}
        for c in categories:
            # A category's line summed over the seat's players; a rate is makes over attempts
            def summed(slot: int, key: str) -> float:
                return sum(pool[p["player_id"]]["line"][key] for p in of[slot] if p["player_id"] in pool)

            figures = {slot: round(summed(slot, c["key"]) if c["numerator"] is None else
                                   summed(slot, c["numerator"]) / (summed(slot, c["denominator"]) or 1.0), 3)
                       for slot in slots}
            ranks = _places(figures, lower_is_better=not c["higher_is_better"])
            lines[c["key"]] = {slot: {"key": c["key"], "label": c["label"], "z_sum": figures[slot],
                                      "rank": ranks[slot], "roto_points": len(slots) + 1 - ranks[slot]}
                               for slot in slots}
        points = {slot: sum(lines[c["key"]][slot]["roto_points"] for c in categories) for slot in slots}
        roto_rank = _places(points)
        for slot in slots:
            standings.append({"slot": slot, "categories": [lines[c["key"]][slot] for c in categories],
                              "roto_points": points[slot], "roto_rank": roto_rank[slot], "season_value": None,
                              "value_rank": None, "expected_wins": None, "h2h": []})
    else:
        totals = {slot: total(slot, "value") for slot in slots}
        value_rank = _places(totals)
        for slot in slots:
            standings.append({"slot": slot, "categories": [], "roto_points": None, "roto_rank": None,
                              "season_value": totals[slot], "value_rank": value_rank[slot],
                              "expected_wins": None, "h2h": []})

    return {
        "picks": picks, "seats": seats, "standings": standings, "graded_by": graded_by,
        "unscored": sum(1 for p in picks if p["value"] is None),
        "unattributed": sum(1 for pick in payload["picks"] if pick["slot"] is None),
        "live_as_of": None, "engine": None, "ms": 1.7,
    }


def draft_mock(payload: dict) -> dict:
    """`POST /v1/draft/mock`, by hand. Each seat on the clock takes the first player left in the
    queue that its caps allow. No seat reaches, so nothing is drawn: the real seats do reach,
    which is why a draft in queue order can only be this stand-in's. The queue is the candidates
    by their order key (equal keys by id); with none sent, the board's pool by stored points per
    game, best first. A seat holds as many players of a capped position (a player's primary one,
    else his coarse one) as the cap says. The run stops at the first turn whose seat can take
    nobody: for its caps while players are left, else because the pool is out."""
    position = {p["player_id"]: p["primary"] or p["coarse"] for p in payload["people"]}
    if payload["candidates"] is not None:
        queue = [c["player_id"] for c in sorted(payload["candidates"], key=lambda c: (c["order_key"], c["player_id"]))]
    else:
        drafted = set(payload["drafted"])
        pool = [p for p in payload["board"]["players"] if p["player_id"] not in drafted]
        queue = [p["player_id"] for p in sorted(pool, key=lambda p: (-(p["fpts_avg"] or 0.0), p["player_id"]))]
    held = {int(seat): list(ids) for seat, ids in payload["seats"].items()}
    limits = payload["position_limits"]

    def allowed(seat: int, pid: int) -> bool:
        cap = limits.get(position.get(pid))
        return cap is None or sum(1 for other in held.get(seat, []) if position.get(other) == position[pid]) < cap

    picks, stopped = [], None
    for turn in payload["turns"]:
        seat = turn["seat"]
        pid = next((pid for pid in queue if allowed(seat, pid)), None)
        if pid is None:
            stopped = {"at": turn["overall_pick"], "reason": "cap_blocked" if queue else "pool_exhausted",
                       "seat": seat if queue else None}
            break
        queue.remove(pid)
        held.setdefault(seat, []).append(pid)
        picks.append({"overall_pick": turn["overall_pick"], "player_id": pid})
    return {"picks": picks, "stopped": stopped, "by_value": payload["candidates"] is None,
            "live_as_of": None, "engine": None, "ms": 0.4}
