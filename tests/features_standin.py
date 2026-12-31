"""
The features service, stood in for.

No Rust binary runs in the backend's tests, and since Rust plan step 5d no Python works out what the
service works out. A test that needs an answer of the service's sets one of these up in its place
(`serve`): each stand-in answers from nothing but what the request carries, by a rule small enough to
work by hand. What it is asked and what it answers are both read against the service's contract
(`heard`, `answered`), so a fake can't drift from it. None of them is the service's arithmetic. That is
checked in the features repo, against fixtures the backend's own Python made before it was deleted
(`fantasy/tests/`). What the backend's tests check is the other half: that the request carries
what the stored rows hold, and that the answer is laid out as the readers show it.
"""

from __future__ import annotations

import json
from typing import (
    Any, Callable, Iterable, Literal, Mapping, NotRequired, TypeAliasType, Union, get_args, get_origin, get_type_hints,
    is_typeddict,
)
from types import NoneType, UnionType

import pytest
from pydantic import SecretStr, TypeAdapter
from typestry import Route

from core.settings import settings
from services.numbers import optimizer_client

# What a stand-in answers: from the body it was sent, the same whatever it was sent, or the way the
# call fails
Answer = Callable[[Any], Any] | Mapping[str, Any] | Exception


def heard(route: Route, body: Any) -> Any:
    """A body as the service takes it: fails the test when it isn't one the contract has (a field
    missing, a null or a word it doesn't take), or one JSON can't carry. This is what holds the parts
    of a body a checker can't see (our own models dumped to JSON, `fantasy_client.dumped`)."""
    try:
        TypeAdapter(route.takes).validate_json(json.dumps(body, allow_nan=False), strict=True)
    except ValueError as exc:
        pytest.fail(f"{route.name} was sent what its contract doesn't take: {exc}")
    return body


def answered(route: Route, answer: Any) -> Any:
    """What the backend reads when the service answers `answer`: through the contract, as
    `optimizer_client.post` reads it. A stand-in whose answer isn't the contract's fails here."""
    try:
        return route.read(json.dumps(answer, allow_nan=False))
    except ValueError as exc:
        pytest.fail(f"a stand-in for {route.name} answered what its contract doesn't have: {exc}")


def whole(kind: Any, given: Any = None) -> Any:
    """A message of the contract with every field it must have: what is `given`, and nothing in the
    rest (null where it may be, else no rows, 0, "", False or the first word it can be). For a test
    that reads a few fields of a long answer. Messages inside what is given are made whole too."""
    if isinstance(kind, TypeAliasType):
        return whole(kind.__value__, given)
    origin, args = get_origin(kind), get_args(kind)
    if origin in (Union, UnionType):
        return _one_of(args, given)
    if is_typeddict(kind):
        given = dict(given or {})
        hints = get_type_hints(kind, include_extras=True)
        strange = given.keys() - hints.keys()
        if strange:
            raise AssertionError(f"{kind.__name__} has no {', '.join(sorted(strange))}")
        message = {}
        for key, hint in hints.items():
            optional = get_origin(hint) is NotRequired
            if key in given or not optional:
                message[key] = whole(get_args(hint)[0] if optional else hint, given.get(key))
        return message
    if origin is Literal:
        return args[0] if given is None else given
    if origin is list:
        return [whole(args[0], item) for item in given or ()]
    if origin is dict:
        return {key: whole(args[1], value) for key, value in (given or {}).items()}
    if origin is tuple:
        return [whole(kind, item) for kind, item in zip(args, given or [None] * len(args))]
    return kind() if given is None and kind in (str, int, float, bool) else given


def _one_of(kinds: tuple, given: Any) -> Any:
    """`whole` for a field that is one of several: null when it may be and nothing is given, else
    the message whose words the given ones are."""
    if given is None and NoneType in kinds:
        return None
    others = [kind for kind in kinds if kind is not NoneType]
    if len(others) == 1 or not isinstance(given, Mapping):
        return whole(others[0], given) if len(others) == 1 else given
    for kind in others:
        hints = get_type_hints(kind)
        if given.keys() <= hints.keys() and all(
                given[key] in get_args(hint) for key, hint in hints.items() if key in given and get_origin(hint) is Literal):
            return whole(kind, given)
    raise AssertionError(f"none of {', '.join(kind.__name__ for kind in others)} is {dict(given)}")


def stand_in(monkeypatch, routes: Mapping[Route, Answer]) -> list[tuple[Route, Any]]:
    """`optimizer_client.post` answered by `routes`' stand-ins. Returns what was asked, in order:
    (route, body). A route with no stand-in fails the test, and so does a body or an answer that
    isn't the contract's (`pytest.fail`, which the client doesn't take for a service that is down)."""
    asked: list[tuple[Route, Any]] = []

    def post(route: Route, body: Any, timeout: Any) -> Any:
        asked.append((route, heard(route, body)))
        if route not in routes:
            pytest.fail(f"the features service was asked {route.name}, which this test doesn't stand in for")
        return answered(route, _said(routes[route], body))

    monkeypatch.setattr(optimizer_client, "post", post)
    return asked


def says(monkeypatch, answer: Answer) -> list[tuple[Route, Any]]:
    """The service answering exactly `answer`, the contract's or not, to whatever it is asked: read
    as `optimizer_client.post` reads it, so one that isn't the contract's is the failed call it would
    be. For what the backend does with an answer it can't use; anything else is `stand_in`'s.
    Returns what was asked, as `stand_in` does."""
    asked: list[tuple[Route, Any]] = []

    def post(route: Route, body: Any, timeout: Any) -> Any:
        asked.append((route, heard(route, body)))
        return route.read(json.dumps(_said(answer, body)))

    monkeypatch.setattr(optimizer_client, "post", post)
    return asked


def _said(answer: Answer, body: Any) -> Any:
    if isinstance(answer, Exception):
        raise answer
    return answer(body) if callable(answer) else answer


def serve(monkeypatch, routes: Mapping[Route, Answer]) -> list[tuple[Route, Any]]:
    """Set the features service up, with `routes` answering for it (`stand_in`)."""
    monkeypatch.setattr(settings, "features_token", SecretStr("t0ken"))
    monkeypatch.setattr(optimizer_client, "FEATURES_SERVER_ENDPOINT", "http://features.test:8080")
    return stand_in(monkeypatch, routes)


def unanswered(points: Iterable[Mapping[str, Any]]) -> list[tuple[str, str]]:
    """The questions that got no answer we could use, among what a test measured: each question with what came of it."""
    return [(p["subject"], p["outcome"]) for p in points if p["metric"] == "features.answer" and p["outcome"] != "ok"]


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


# What a season counts in the board stand-in for a player nothing projects games for
BOARD_SEASON_GAMES = 70.0
BOARD_CARDS = 5


def draft_board(payload: dict) -> dict:
    """`POST /v1/draft/board`, by hand. A player's value is the points per game his pool row
    carries (`fpts_avg`), and for a row that sends none (a projection, whose points the real
    service works out) his line's points; his rank is his place by it over the whole pool, equal
    values by id. This season's rows change no value here: in season the stand-in only says so,
    and shows each player's games and points this season beside his value.

    - He is available until somebody has picked him (the room's `picked`, or `mine`). I am capped
      out of him when my roster holds as many players of his position (his primary one, else his
      coarse one) as the league's cap.
    - The room's rank is his place by value among those I can still draft, and the room score is
      the value. He is likely to be there at my next pick when the market drafts him (ADP, else
      ESPN's snapshot rank) at or after it, gone when before, and nothing when either is unknown.
    - A card is one of the five best I can still draft (in ESPN's order when the room asks for it
      and ESPN ranks anyone): the season value is the value over his projected games (70 with
      none), and with a replacement level of 0 the value over replacement and the score are the
      same number.
    - ESPN's players the pool doesn't carry come back with no value.
    - A category league's fit: each category's line summed over a seat's players (mine are the
      room's `mine`), my place among the seats that have drafted, the pace the other seats' mean.
      The seats pace the room once any other seat has drafted; before that it is "tier".
    - Congestion: the starting seats, the calendar's weeks, my players stacked by team (two or
      more), and nobody benched."""
    league, room = payload["league"], payload["room"]
    in_season = payload["first_day"] is not None
    people = {p["player_id"]: p for p in payload["people"]}
    pool = {p["player_id"]: p for p in payload["players"]}
    this_season = {r["player_id"]: r for r in payload["season_rows"]}
    mine = list(room["mine"])
    picked = set(room["picked"]) | set(mine)        # my own picks needn't be named twice
    limits = league["position_limits"]

    def position(pid: int):
        person = people.get(pid, {})
        return person.get("primary") or person.get("coarse")

    def capped(pid: int) -> bool:
        cap = limits.get(position(pid))
        return cap is not None and sum(1 for other in mine if position(other) == position(pid)) >= cap

    def team(pid: int):
        return people.get(pid, {}).get("current_team") or (pool[pid]["team"] if pid in pool else None)

    def injury(pid: int):
        if in_season:
            return (payload["live_injury"] or {}).get(str(pid))
        return people.get(pid, {}).get("injury")

    def availability(pid: int):
        person, turn = people.get(pid, {}), room["my_next_pick"]
        # The preseason crowd's ADP, and once the season runs ESPN's rank this morning
        drafted_at = person.get("rank") if in_season else (
            person.get("adp") if person.get("adp") is not None else person.get("rank"))
        if turn is None or drafted_at is None:
            return None
        return "likely" if drafted_at >= turn else "gone"

    value = {pid: round(p["fpts_avg"] if p["fpts_avg"] is not None else p["line"]["pts"], 1)
             for pid, p in pool.items()}
    ladder = sorted(value, key=lambda pid: (-value[pid], pid))
    cv_rank = {pid: place for place, pid in enumerate(ladder, start=1)}
    open_to_me = [pid for pid in ladder if pid not in picked and not capped(pid)]
    room_rank = {pid: place for place, pid in enumerate(open_to_me, start=1)}
    categories = league["categories"]

    players = []
    for pid in ladder:
        row, person, season = pool[pid], people.get(pid, {}), this_season.get(pid) if in_season else None
        players.append({
            "player_id": pid, "cv_rank": cv_rank[pid], "available": pid not in picked, "value": value[pid],
            "season_value": round(value[pid] * (row["projected_gp"] or BOARD_SEASON_GAMES), 1),
            "value_source": row["source"], "team": team(pid),
            "season_games": float(row["projected_gp"] or BOARD_SEASON_GAMES), "fpts_avg": value[pid],
            "season_gp": season["gp"] if season else None,
            "season_fpts_avg": season["fpts_avg"] if season else None,
            "playoff": None,
            "market_delta": person["rank"] - cv_rank[pid] if person.get("rank") is not None else None,
            "fit_value": value[pid] if categories else None,
            "fit_rank": room_rank.get(pid) if categories else None,
            "availability": availability(pid) if pid not in picked else None,
            "cap_blocked": pid not in picked and capped(pid),
            "room_rank": room_rank.get(pid), "room_score": value[pid] if pid in room_rank else None,
            "injury_status": injury(pid), "categories": None, "category_z": None, "score": None,
        })
    market_only = [
        {"player_id": pid, "team": team(pid), "playoff": None,
         "availability": availability(pid) if pid not in picked else None,
         "cap_blocked": pid not in picked and capped(pid), "injury_status": injury(pid)}
        for pid, person in people.items() if person["in_market"] and pid not in pool
    ]

    by_espn = room["rank_source"] == "espn" and room["has_market"]
    order = open_to_me
    if by_espn:
        order = sorted(open_to_me, key=lambda pid: (people.get(pid, {}).get("rank") is None,
                                                    people.get(pid, {}).get("rank") or 0, cv_rank[pid]))
    cards = []
    for pid in order[:BOARD_CARDS]:
        season_value = round(value[pid] * (pool[pid]["projected_gp"] or BOARD_SEASON_GAMES), 1)
        cards.append({
            "player_id": pid, "primary_position": people.get(pid, {}).get("primary"), "value": value[pid],
            "season_value": season_value, "vorp": season_value, "score": season_value,
            "source": "espn" if by_espn else "cv", "market_rank": people.get(pid, {}).get("rank"),
            "cv_rank": cv_rank[pid],
            "components": [
                {"key": "season_value", "label": "Season value", "value": season_value, "in_score": False,
                 "detail": f"{value[pid]} per game over a projected season"},
                {"key": "vorp", "label": "Value over replacement", "value": season_value, "in_score": True,
                 "detail": "replacement is 0.0 in the stand-in"},
            ],
            "reason": f"+{season_value} over replacement",
        })

    fit = None
    if categories:
        seats = {int(seat): list(ids) for seat, ids in room["seats"].items()}
        my_slot = room["my_slot"]
        others = {seat: ids for seat, ids in seats.items() if seat != my_slot and ids}
        punts = [c["key"] for c in categories if c["key"] in room["punts"]]

        def summed(ids, c: dict) -> float:
            lines = [pool[pid]["line"] for pid in ids if pid in pool]
            if c["numerator"] is None:
                return round(sum(line[c["key"]] for line in lines), 3)
            return round(sum(line[c["numerator"]] for line in lines)
                         / (sum(line[c["denominator"]] for line in lines) or 1.0), 3)

        needs = []
        for c in categories:
            sign = 1.0 if c["higher_is_better"] else -1.0
            held = summed(mine, c)
            theirs = [summed(ids, c) for ids in others.values()]
            pace = round(sum(theirs) / len(theirs), 3) if theirs else 0.0
            needs.append({
                "key": c["key"], "label": c["label"], "mine": held, "pace": pace,
                "need": round(sign * (pace - held), 3), "weight": 0.0 if c["key"] in punts else 1.0,
                "punted": c["key"] in punts,
                "my_rank": 1 + sum(1 for other in theirs if sign * other > sign * held) if theirs else None,
                "seats": len(theirs) + 1 if theirs else None,
            })
        fit = {"punts": punts, "needs": needs, "pace_source": "seats" if others else "tier",
               "seats_drafted": len(others)}

    by_team: dict = {}
    for pid in sorted(mine, key=lambda pid: (cv_rank.get(pid, len(ladder) + 1), pid)):
        if team(pid) is not None:
            by_team.setdefault(team(pid), []).append(pid)
    stacks = sorted(({"team": name, "count": len(ids), "player_ids": ids} for name, ids in by_team.items()
                     if len(ids) >= 2), key=lambda stack: (-stack["count"], stack["team"]))
    return {
        "players": players, "market_only": market_only, "recommendations": cards,
        "rank_source": "espn" if by_espn else "cv", "fit": fit,
        "lineup": {
            "seats": [], "open": [], "caps": [],
            "overflow": ([{"player_id": pid, "pick": None} for pid in mine]
                         + [{"player_id": None, "pick": n} for n in payload["room"]["unlisted"]]),
        },
        "congestion": {
            "benched_per_week": 0.0, "benched_season": 0.0,
            "sample_weeks": [week["number"] for week in payload["calendar"]],
            "season_weeks": len(payload["calendar"]),
            "slots": sum(count for slot, count in league["roster_slots"] if slot not in ("BE", "IR")),
            "stacks": stacks, "no_team": [pid for pid in mine if team(pid) is None],
            "evaluated": len(open_to_me),
        },
        "playoffs": None, "playoff_weight": league["playoff_weight"],
        "in_season": ({"games_from": payload["first_day"], "model": "stand-in", "live_as_of": None,
                       "live_version": None, "live": 0, "prior_games": 0,
                       "blended": sum(1 for pid in pool if this_season.get(pid, {}).get("gp")),
                       "season_only": 0, "injured_since_projection": 0} if in_season else None),
        "counts": {"pool": len(pool), "projection": sum(1 for p in pool.values() if p["source"] == "projection"),
                   "baseline": sum(1 for p in pool.values() if p["source"] == "baseline")},
        "engine": None, "ms": 3.1,
    }
