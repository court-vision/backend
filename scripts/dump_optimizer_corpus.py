"""
Write the Rust optimizers' parity corpora: the inputs the features service must answer exactly as
the backend's Python does (the "Rust stream planner and trade finder" plan, steps 1 to 3).

Three files, each a gzipped JSON-lines file of `{"name", "source", "test", "request", "expected", "error"}`:

- `stream_plan.jsonl.gz`: every call to `services.multi_stream_planner.plan_streams`, its `request` as
  the service takes it (`services.optimizer_client.plan_request`), `expected` the plan the planner
  returned (`plan_to_json`) and `error` the message of the ValueError it raised instead.
- `stream_line.jsonl.gz`: every call to `services.streaming_line.matchup_line`, as a window of one
  matchup (`line_request`), `expected` the matchup's line (`line_to_json`).
- `trade_find.jsonl.gz`: every call to `services.league_moves.find_trades` (`trades_request`),
  `expected` its search before it is put in rows (`search_to_json`: every float as Python added it
  up), `error` the MoveError's message, and `python_ms` how long Python took.

Sources:

- `tests`: the backend's own tests of the planner and its callers, recorded as they run;
- `line`: seeded synthetic leagues run through `streaming_line.matchup_line`, the biggest inputs,
  with protected and injured players and waiver claims;
- `lanes`: seeded direct calls with what the Week desk's lanes add (position limits, Dime's keeps
  and blocks, waivers, per-day add limits, slots out of id order);
- `window`: lines with protected and injured players, waiver claims and players with no team;
- `trades`: seeded synthetic leagues of 4 to 12 teams through `find_trades`, with IR, protected
  players, players without an ESPN id, tied values and names, free agents still listed though
  rostered, one-partner searches, and windows from a day to the rest of the season.

    python scripts/dump_optimizer_corpus.py ../features/optimizer/tests/corpus/

The features repo replays the files in `optimizer/tests/corpus.rs`, `optimizer/tests/line_corpus.rs` and
`optimizer/tests/trade_corpus.rs`.
Re-run this when the planner or the line changes, and commit the new files with the Rust change that
matches it.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import random
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# the tests' own placeholders (tests/conftest.py): settings load on import, and nothing here touches
# a database or a service
for _k, _v in (("DATABASE_URL", "postgresql://cv:cv@localhost:5432/cv_test"),
               ("CLERK_JWKS_URL", "https://fake.clerk.dev/.well-known/jwks.json"),
               ("CLERK_SECRET_KEY", "sk_test_fake"), ("PIPELINE_API_TOKEN", "test-token")):
    os.environ.setdefault(_k, _v)

# The recorder goes in before anything imports the planner, so every `from ... import plan_streams`
# binds to it.
import services.multi_stream_planner as msp  # noqa: E402

_original = msp.plan_streams
_cases: list[dict[str, Any]] = []
_lines: list[dict[str, Any]] = []
_seen: set[str] = set()
_source = ["tests"]


def _recording(holders, candidates, rest_by_day, slot_counts, *, adds, day_limits=None, rehold_after=2,
               position_room=None, time_limit=msp.TIME_LIMIT_S):
    from services.optimizer_client import plan_request, plan_to_json

    try:
        request = plan_request(holders, candidates, rest_by_day, slot_counts, adds=adds, day_limits=day_limits,
                               rehold_after=rehold_after, position_room=position_room, time_limit=time_limit)
    except Exception:          # a test's stand-in the wire format can't carry: not a case
        request = None
    try:
        plan = _original(holders, candidates, rest_by_day, slot_counts, adds=adds, day_limits=day_limits,
                         rehold_after=rehold_after, position_room=position_room, time_limit=time_limit)
    except ValueError as exc:
        _record(request, None, str(exc))
        raise
    _record(request, plan_to_json(plan), None)
    return plan


def _record(request: dict[str, Any] | None, expected: dict[str, Any] | None, error: str | None,
            into: list[dict[str, Any]] | None = None) -> None:
    if request is None:
        return
    key = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
    if key in _seen:
        return
    _seen.add(key)
    test = os.environ.get("PYTEST_CURRENT_TEST", "").split(" ")[0]
    (_cases if into is None else into).append({"source": _source[0], "test": test or None, "request": request,
                                               "expected": expected, "error": error})


msp.plan_streams = _recording

# Every caller reaches `matchup_line` as `sl.matchup_line`, so the module attribute is enough.
import services.streaming_line as sl  # noqa: E402

_original_line = sl.matchup_line


def _recording_line(players, free_agents, days, slots, adds, *, rehold_after=2, max_lanes=sl.MAX_LANES,
                    time_limit=None):
    from services.optimizer_client import line_request, line_to_json

    try:
        request = line_request(players, free_agents, [(days, adds)], slots, rehold_after=rehold_after,
                               max_lanes=max_lanes, time_limit=time_limit)
    except Exception:          # a test's stand-in the wire format can't carry: not a case
        request = None
    try:
        line = _original_line(players, free_agents, days, slots, adds, rehold_after=rehold_after,
                              max_lanes=max_lanes, time_limit=time_limit)
    except ValueError as exc:
        _record(request, None, str(exc), _lines)
        raise
    _record(request, line_to_json(line), None, _lines)
    return line


sl.matchup_line = _recording_line

# Callers reach the finder as `lm.find_trades`; its rows are built by `lm.trades_response`, which the
# recorder catches for the search's raw floats.
import services.league_moves as lm  # noqa: E402

_original_trades = lm.find_trades
_trades: list[dict[str, Any]] = []


def _recording_trades(league, weeks, today, free_agents, first, last, *, protected=frozenset(), partner=None,
                      from_day=None, kept=lm.TRADES_KEPT, valued=lm.VALUED):
    from services.optimizer_client import search_to_json, trades_request

    kw = dict(protected=protected, partner=partner, from_day=from_day, kept=kept, valued=valued)
    try:
        call = trades_request(league, weeks, today, free_agents, first, last, **kw)
    except Exception:          # a test's stand-in the wire format can't carry: not a case
        call = None
    seen: list[Any] = []
    rows = lm.trades_response

    def capture(league_, inputs, raw, search):
        seen.append(search)
        return rows(league_, inputs, raw, search)

    lm.trades_response = capture
    started = time.perf_counter()
    try:
        out = _original_trades(league, weeks, today, free_agents, first, last, **kw)
    except lm.MoveError as exc:
        _record(call and call.payload, None, exc.message, _trades)
        raise
    finally:
        lm.trades_response = rows
    ms = (time.perf_counter() - started) * 1000
    if call is not None:
        before = len(_trades)
        _record(call.payload, search_to_json(seen[0], call), None, _trades)
        if len(_trades) > before:
            _trades[-1]["python_ms"] = round(ms, 2)
    return out


lm.find_trades = _recording_trades


# ------------------------------- the backend's tests ------------------------------- #

TESTS = [
    "tests/unit/test_multi_stream_planner.py",
    "tests/unit/test_stream_lane_service.py",
    "tests/unit/test_streaming_line.py",
    "tests/unit/test_league_moves.py",
]


def record_tests() -> None:
    import pytest

    code = pytest.main(["-q", "-p", "no:cacheprovider", *TESTS])
    if code != 0:
        raise SystemExit(f"the planner's tests failed (pytest exit {code}): fix them before recording")


# ------------------------------- synthetic leagues ------------------------------- #

PG, SG, SF, PF, C, G, F, UT = 0, 1, 2, 3, 4, 5, 6, 11
ELIGIBLE = [(PG, G, UT), (SG, G, UT), (PG, SG, G, UT), (SF, F, UT), (PF, F, UT), (C, UT), (PF, C, F, UT),
            (SG, SF, G, F, UT)]
POSITION = {PG: 1, SG: 2, SF: 3, PF: 4, C: 5}           # ESPN default positions by first slot
STANDARD = {PG: 1, SG: 1, SF: 1, PF: 1, C: 1, G: 1, F: 1, UT: 3}
NBA = [f"T{i:02d}" for i in range(30)]


def record_lines(seeds: range) -> None:
    from services import league_projection as lp
    from services import streaming_line as sl

    for seed in seeds:
        rng = random.Random(seed)
        horizon = rng.choice([2, 4, 7, 7, 10, 14])
        pool = rng.choice([30, 80, 150, 150, 220, 300])
        adds = rng.choice([None, 1, 3, 7, 7, 14])
        first = date(2026, 12, 14) + timedelta(days=rng.randrange(60))
        days = [(first + timedelta(days=d), frozenset(rng.sample(NBA, rng.choice([2, 8, 14, 20, 24]))))
                for d in range(horizon)]
        slots = dict(STANDARD)
        if rng.random() < 0.3:
            slots = {UT: 3, C: 1, PG: 1, SG: 1, SF: 1, PF: 1, G: 1, F: 1}    # out of id order on purpose

        def player(i: int, value: float):
            proj = lp.ProjPlayer(name=f"P{i}", team=rng.choice(NBA), value=value, slots=frozenset({"UT"}),
                                 timeline=(), slot=None)
            return proj, frozenset(rng.choice(ELIGIBLE))

        roster = [sl.LinePlayer(i, *player(i, rng.uniform(18, 45))) for i in range(1, 14)]
        fas = [sl.LineFreeAgent(i, *player(i, max(2.0, rng.gauss(16, 6)))) for i in range(1000, 1000 + pool)]
        sl.matchup_line(roster, fas, days, slots, adds, rehold_after=rng.choice([2, 2, 3]))


def record_windows(seeds: range) -> None:
    """Lines with what the synthetic leagues above leave out: protected players, injured ones on IR,
    chances to play under 1, waiver claims, players with no team, and free agents still listed though
    rostered."""
    from services import league_projection as lp
    from services import streaming_line as sl

    for seed in seeds:
        rng = random.Random(20_000 + seed)
        horizon = rng.choice([1, 3, 5, 7, 7, 14])
        adds = rng.choice([None, 0, 1, 2, 4, 7])
        first = date(2026, 12, 14) + timedelta(days=rng.randrange(60))
        days = [(first + timedelta(days=d), frozenset(rng.sample(NBA, rng.choice([0, 4, 10, 16, 22]))))
                for d in range(horizon)]
        slots = dict(STANDARD) if rng.random() < 0.7 else {UT: 3, G: 1, F: 1, C: 1, PF: 1, SF: 1, SG: 1, PG: 1}

        def proj(i: int, value: float) -> lp.ProjPlayer:
            team = None if rng.random() < 0.05 else rng.choice(NBA)
            chance = 1.0 if rng.random() < 0.6 else rng.choice([0.0, 0.25, 0.5, 0.85])
            return lp.ProjPlayer(name=f"P{i}", team=team, value=value, slots=frozenset({"UT"}), chance=chance)

        roster = [sl.LinePlayer(i, proj(i, rng.uniform(10, 45)), frozenset(rng.choice(ELIGIBLE)),
                                protected=rng.random() < 0.15, on_ir=rng.random() < 0.1) for i in range(1, 14)]
        fas = [sl.LineFreeAgent(i, proj(i, max(0.0, rng.gauss(16, 7))), frozenset(rng.choice(ELIGIBLE)),
                                available_on=first + timedelta(days=rng.choice([0, 1, 2, 5]))
                                if rng.random() < 0.2 else None)
               for i in range(1000, 1000 + rng.choice([0, 5, 40, 120]))]
        if fas and rng.random() < 0.3:
            fas.append(sl.LineFreeAgent(1, roster[0].proj, roster[0].slots))     # listed, though rostered
        sl.matchup_line(roster, fas, days, slots, adds, rehold_after=rng.choice([1, 2, 2, 3]))


def _streamer(rng: random.Random, pid: int, value: float, horizon: int, schedule: list[set[int]], *,
              holder: bool) -> msp.Streamer:
    eligible = rng.choice(ELIGIBLE)
    team = rng.randrange(len(schedule))
    values = tuple(value * rng.uniform(0.7, 1.3) if d in schedule[team] else 0.0 for d in range(horizon))
    if rng.random() < 0.5:
        values = tuple(round(v, 1) for v in values)
    kept: frozenset[int] = frozenset()
    no_add: frozenset[int] = frozenset()
    available_from = 0
    if holder and rng.random() < 0.3:
        kept = frozenset(range(rng.randrange(1, horizon + 1)))
    if not holder:
        if rng.random() < 0.15:
            available_from = rng.choice([1, 2, 3])
        if rng.random() < 0.05:
            no_add = frozenset(d for d in range(horizon) if rng.random() < 0.5)
    return msp.Streamer(pid, values, frozenset(eligible), available_from, POSITION[eligible[0]], no_add, kept)


def record_lanes(seeds: range) -> None:
    from services.stream_planner import DayPlayer

    for seed in seeds:
        rng = random.Random(10_000 + seed)
        horizon = rng.choice([1, 3, 5, 7, 7, 14])
        spots = rng.choice([1, 1, 2, 2, 3, 4])
        schedule = [{d for d in range(horizon) if rng.random() < 0.5} for _ in range(30)]
        keep = [_streamer(rng, 100 + i, rng.uniform(22, 45), horizon, schedule, holder=True) for i in range(13 - spots)]
        rest = [[DayPlayer(p.player_id, p.values[d], p.eligible) for p in keep] for d in range(horizon)]
        holders = [_streamer(rng, 1 + k, rng.uniform(8, 24), horizon, schedule, holder=True) for k in range(spots)]
        candidates = [_streamer(rng, 1000 + k, max(3.0, rng.gauss(17, 5)), horizon, schedule, holder=False)
                      for k in range(rng.choice([0, 10, 60, 150]))]
        slots = dict(STANDARD) if rng.random() < 0.7 else {UT: 3, G: 1, F: 1, C: 1, PF: 1, SF: 1, SG: 1, PG: 1}
        adds = rng.choice([None, 0, 1, 2, 4, horizon])
        day_limits = rng.choice([None, [1] * horizon, [rng.choice([None, 0, 1, 2]) for _ in range(horizon)]])
        room = None
        if rng.random() < 0.4:
            room = {pos: [rng.choice([0, 1, 1, 2, 4]) for _ in range(horizon)]
                    for pos in rng.sample([1, 2, 3, 4, 5], rng.choice([1, 2]))}
        try:
            msp.plan_streams(holders, candidates, rest, slots, adds=adds, day_limits=day_limits,
                             rehold_after=rng.choice([2, 2, 3, 1]), position_room=room)
        except ValueError:
            pass


POSITIONS = [("PG", "G", "UT"), ("SG", "G", "UT"), ("PG", "SG", "G", "UT"), ("SF", "F", "UT"), ("PF", "F", "UT"),
             ("C", "UT"), ("PF", "C", "F", "UT"), ("SG", "SF", "G", "F", "UT")]
ESPN_SLOTS = {"PG": 1, "SG": 1, "SF": 1, "PF": 1, "C": 1, "G": 1, "F": 1, "UT": 3, "BE": 3, "IR": 1}


def record_trades(seeds: range) -> None:
    """Seeded leagues through `find_trades`, small to a full 12-team league with 150 free agents."""
    from services import league_projection as lp

    for seed in seeds:
        rng = random.Random(30_000 + seed)
        teams = rng.choice([4, 6, 8, 10, 12, 12])
        slots = dict(ESPN_SLOTS) if rng.random() < 0.75 else {"UT": rng.choice([2, 4, 6]), "C": 1, "BE": 2, "IR": 2}
        limit = sum(n for s, n in slots.items() if s != "IR")
        regular = rng.choice([8, 10])
        playoff_teams = min(rng.choice([2, 4]), teams)
        final = regular + lp.playoff_rounds(playoff_teams)
        start = date(2026, 10, 19)                       # a Monday
        weeks = [lp.DatedWeek(n, start + timedelta(7 * (n - 1)),
                              tuple(frozenset(rng.sample(NBA, rng.choice([0, 6, 12, 18, 24]))) for _ in range(7)))
                 for n in range(1, final + 3)]
        # some leagues play a two-week matchup, so a window's days run past 8
        periods = {}
        if rng.random() < 0.3:
            m = rng.randrange(1, regular)
            periods = {k: (k,) for k in range(1, final + 1)}
            periods.update({k: (k + 1,) for k in range(m + 1, final + 1)})
            periods[m] = (m, m + 1)
        current = rng.randrange(1, regular + 1)
        today = weeks[lp.matchup_weeks(periods, current)[0] - 1].start + timedelta(days=rng.randrange(7))
        first, last = rng.choice([(current, current), (current, min(current + 1, final)), (current, final),
                                  (min(current + 1, final), min(current + 2, final))])
        names: list[str] = []
        next_id = [1000]

        def proj(value: float, *, slot: str = "BE") -> lp.ProjPlayer:
            next_id[0] += 1
            espn = None if rng.random() < 0.02 else next_id[0]
            name = rng.choice(names) if names and rng.random() < 0.04 else f"P{next_id[0]}"
            names.append(name)
            value = round(value, 1) if rng.random() < 0.4 else value
            team = None if rng.random() < 0.03 else rng.choice(NBA)
            chance = 1.0 if rng.random() < 0.75 else rng.choice([0.0, 0.3, 0.6, 0.9])
            return lp.ProjPlayer(name=name, team=team, value=value, slots=frozenset(rng.choice(POSITIONS)),
                                 chance=chance, espn_id=espn, slot=slot, player_id=espn)

        rosters = []
        for t in range(1, teams + 1):
            held = limit - (1 if rng.random() < 0.2 else 0)
            players = [proj(rng.uniform(8, 50)) for _ in range(held)]
            players += [proj(rng.uniform(10, 45), slot="IR") for _ in range(rng.choice([0, 0, 1, 2]))]
            rosters.append(lp.Roster(t, f"Team {t}", tuple(players)))
        fas = [proj(max(0.5, rng.gauss(15, 6)), slot=None) for _ in range(rng.choice([0, 10, 40, 100, 150]))]
        if fas and rng.random() < 0.15:          # listed, though rostered
            p = rng.choice(rosters[rng.randrange(teams)].players)
            fas.append(lp.ProjPlayer(name=p.name, team=p.team, value=p.value, slots=p.slots, espn_id=p.espn_id))
        standings = tuple(lp.Standing(r.league_team_id, r.team_name, i + 1, 1, 0, 0, 100.0, 90.0)
                          for i, r in enumerate(rosters))
        mine = rng.randrange(1, teams + 1)
        league = lp.League(rosters=tuple(rosters), standings=standings, schedule=(), periods=periods,
                           current_matchup=current, regular_season_matchups=regular, playoff_teams=playoff_teams,
                           roster_slots=slots, mine=mine)
        mine_ids = [p.espn_id for p in rosters[mine - 1].players if p.espn_id is not None]
        protected = frozenset(rng.sample(mine_ids, rng.choice([0, 0, 1, 3])))
        partner = rng.choice([t for t in range(1, teams + 1) if t != mine]) if rng.random() < 0.2 else None
        lm.find_trades(league, weeks, today, fas, first, last, protected=protected, partner=partner)


# ------------------------------- writing ------------------------------- #


def write(out: Path, cases: list[dict[str, Any]]) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    counts: dict[str, int] = {}
    # no name or time in the gzip header: the same cases give the same bytes, so a re-run with no
    # planner change leaves no diff
    with open(out, "wb") as raw, gzip.GzipFile(filename="", fileobj=raw, mode="wb", compresslevel=9, mtime=0) as f:
        for case in cases:
            n = counts[case["source"]] = counts.get(case["source"], 0) + 1
            body = {"name": f"{case['source']}-{n:03d}", **case}
            f.write((json.dumps(body, separators=(",", ":")) + "\n").encode())
    print(f"wrote {len(cases)} cases ({counts}) to {out}, {out.stat().st_size / 1e3:.0f} kB")


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    out = Path(sys.argv[1])
    record_tests()
    _source[0] = "line"
    record_lines(range(24))
    _source[0] = "lanes"
    record_lanes(range(60))
    _source[0] = "window"
    record_windows(range(40))
    _source[0] = "trades"
    record_trades(range(48))
    write(out / "stream_plan.jsonl.gz", _cases)
    write(out / "stream_line.jsonl.gz", _lines)
    write(out / "trade_find.jsonl.gz", _trades)


if __name__ == "__main__":
    main()
