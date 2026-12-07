"""
Moves tested against the league (the Analysis desk plan, step 5): a trade, an add or a
drop re-projected for both teams it touches, and a finder of the trades both teams gain
from. Nothing here sends a move; trades still go through ESPN.

**A move.** Your players out (`give` to a trade partner, `drop` to waivers) and others in
(`get` from the partner, `add` from the free agents). It counts from `from_day`, tomorrow
by default (a trade waits on ESPN's review, a claim on the waiver clock), so the days
before it are played by the rosters as they are. The players received sit on the bench,
where ESPN puts them, until a lineup is set: the projection seats every roster each day
anyway. Each roster must fit the league's spots (every lineup slot and the bench; IR
holds its own). A move that leaves you over is refused, so you pick the drop. A partner
left over drops the player worth least to them over the rest of the season (a trade that
leaves them nobody to drop is refused), and a partner left with a spot the trade opened
picks up the best free agent left (`worth`: points per game times expected games). That
is a guess at what they'd do, and it is said so.

**Testing one.** The league is projected twice with the same runs
(`league_projection.project` with the same seed, so the change is the move's and not the
dice's): as it is, and with the moved rosters from the day the move counts. Both teams'
numbers before and after (the regular season week and rank, the playoff week and rank,
projected wins, playoff and title odds), and your matchups to come.

**Finding trades.** Every 1-for-1, 2-for-1 and 1-for-2 trade with every other roster,
each side valued as what its lineup gains over the window's days from the day the move
counts. A day's lineup is seated as the projection seats it (`draft_congestion.lineup`'s
greedy, optimal on the lineup matroid), recomputed only on the days a traded player plays
and remembered by the set of players playing that day. A side that gives two fills its
open spot with the best free agent neither side took on its own (below), and a side that
gets two drops the player worth least to it over the rest of the season, never one of your
protected players. Two for one only to consolidate: the one is
worth more over the rest of the season than each of the two. Your protected players
aren't offered.

**Free agents first.** Before any trade, each side makes the free-agent moves it gains
from on its own (`pickups`: the best add, for its least needed player, while one gains at
least `MIN_GAIN` a week, up to `PICKUPS`), and every trade is valued from there. Otherwise a
trade that opens a spot would get the credit for a free agent that side could add without
it. Your moves are returned for you to make; a partner's are only how its side is counted,
so they hold to the price, not the window: a partner drops only a player the free agent
beats over the rest of the season (never a star the lineup can spare for a while, like one
out for weeks or deep on its bench, whose return the season still counts), and never takes a
free agent your moves take. Players picked up that way aren't traded, dropped or picked up again in a trade.

Kept: the trades where both sides gain at least `MIN_GAIN` a week, ranked by what you
gain capped at twice what they do (a trade they barely gain from is one they'd turn down),
at most `PER_PLAYER` bringing you the same player. Every 1-for-1 is valued exactly (a swap
read off the day's lineup without the player going out: what the one coming in adds is his
value over the least starter he could put out, the lineup matroid's circuit). A lineup's
value is monotone and submodular in its players, so the swaps bound each two-player trade
(neither side gains more than its best swap plus what the extra player could add alone),
which drops the ones that can't gain on both sides. The rest are valued in full, the most
promising first (each side as if its two players went in or out apart), until no bound left
can make the list or `VALUED` have been valued; then the rest are only estimated, and it says
so. No odds here: testing a found trade gives them.

Pure: no database, no ESPN, no clock. `services.league_moves_service` reads the inputs.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, timedelta
from itertools import combinations
from typing import Iterable, Mapping, Optional, Sequence

from services import league_projection as lp
from services import league_values as lv
from services.draft_congestion import CongestionPlayer, active_slots, seat_indices

MIN_GAIN = 1.0              # points a week each side must gain for a found trade to be kept
TRADES_KEPT = 20
PER_PLAYER = 2              # the most kept trades that bring you the same player
VALUED = 400                # the most two-player trades valued in full in one search
PICKUPS = 3                 # the most free-agent moves a side is counted as making alone before a trade
SIDE_FIELDS = ("regular_season_week", "regular_season_rank", "playoff_week", "playoff_rank",
               "projected_wins", "playoff_odds", "title_odds")


class MoveError(ValueError):
    """A move that can't be tested: its code and a sentence the desk can show."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Move:
    """A move named by ESPN ids. `partner` is the league team id on the other side of a trade."""

    give: tuple[int, ...] = ()
    get: tuple[int, ...] = ()
    add: tuple[int, ...] = ()
    drop: tuple[int, ...] = ()
    partner: Optional[int] = None


@dataclass(frozen=True)
class Applied:
    """A move made on the rosters it touches."""

    rosters: dict[int, lp.Roster]           # league team id -> its roster after the move
    give: tuple[lp.ProjPlayer, ...]
    get: tuple[lp.ProjPlayer, ...]
    add: tuple[lp.ProjPlayer, ...]
    drop: tuple[lp.ProjPlayer, ...]
    partner_drops: tuple[lp.ProjPlayer, ...] = ()
    partner_adds: tuple[lp.ProjPlayer, ...] = ()
    open_spots: int = 0                     # your roster spots left open after it


# ------------------------------- rosters ------------------------------- #


def roster_limit(roster_slots: Mapping[str, int]) -> int:
    """The players a roster holds outside IR: every lineup slot and the bench."""
    return sum(max(int(n), 0) for s, n in roster_slots.items() if s != "IR")


def _active(players: Iterable[lp.ProjPlayer]) -> int:
    return sum(1 for p in players if p.slot != "IR")


def _bench(p: lp.ProjPlayer) -> lp.ProjPlayer:
    return replace(p, slot="BE")


def season_days(league: lp.League, weeks: Sequence[lp.DatedWeek], from_day: date) -> list:
    """The fantasy season's days from `from_day` on, with the NBA teams that play each."""
    final = lv.final_matchup(league.regular_season_matchups, league.playoff_teams, len(league.rosters))
    _, days = lv.window_days(league.periods, weeks, league.current_matchup, final, from_day)
    return days


def worth(players: Iterable[lp.ProjPlayer], days: Sequence[tuple[date, frozenset[str]]]) -> dict[int, float]:
    """Each player's points over `days` if every game he plays counts, by ESPN id: what a
    manager drops the least of and picks up the most of."""
    out: dict[int, float] = {}
    for p in players:
        if p.espn_id is None:
            continue
        games = sum(p.chance_on(d) for d, teams in days if p.team is not None and p.team in teams)
        out[p.espn_id] = max(p.value, 0.0) * games
    return out


def _fit(players: list[lp.ProjPlayer], before: int, limit: int, received: frozenset[int],
         keep: frozenset[int], pool: Sequence[lp.ProjPlayer], taken: set[int],
         value: Mapping[int, float]) -> tuple[list[lp.ProjPlayer], list[lp.ProjPlayer], list[lp.ProjPlayer]]:
    """A roster after a trade fitted to its spots: over them (and over what it held before),
    it drops its least worth outside IR, never a player it just received or one in `keep`;
    left with a spot the trade opened, it picks up the best of `pool` not `taken`. Returns
    the roster, its drops and its adds."""
    drops: list[lp.ProjPlayer] = []
    adds: list[lp.ProjPlayer] = []
    room = max(limit, before)
    while _active(players) > room:
        cands = [p for p in players if p.slot != "IR" and p.espn_id not in received and p.espn_id not in keep]
        if not cands:
            break
        low = min(cands, key=lambda p: (value.get(p.espn_id, 0.0), p.name))
        players = [p for p in players if p is not low]
        drops.append(low)
    want = min(limit, before)
    for f in sorted(pool, key=lambda p: (-value.get(p.espn_id, 0.0), p.name)):
        if _active(players) >= want:
            break
        if f.espn_id in taken:
            continue
        taken.add(f.espn_id)
        players = [*players, _bench(f)]
        adds.append(f)
    return players, drops, adds


def _r(x: Optional[float]) -> Optional[float]:
    return round(float(x), lp.DECIMALS) if x is not None else None


def player_row(p: lp.ProjPlayer, value: Mapping[int, float], window: Optional[Mapping[int, float]] = None) -> dict:
    """A player in a move: his points per game, his worth over the rest of the season and,
    in a found trade, over the window (every game he plays counted)."""
    return {
        "name": p.name, "espn_id": p.espn_id, "player_id": p.player_id, "nba_team": p.team,
        "positions": lv.positions(p.slots), "slot": p.slot, "per_game": _r(p.value),
        "season_value": _r(value.get(p.espn_id, 0.0)) if p.espn_id is not None else None,
        "window_value": _r(window.get(_key(p), 0.0)) if window is not None else None,
        "projected": p.projected,
    }


def _roster(league: lp.League, tid: int) -> lp.Roster:
    return next(r for r in league.rosters if r.league_team_id == tid)


def apply_move(league: lp.League, free_agents: Sequence[lp.ProjPlayer], move: Move,
               value: Mapping[int, float]) -> Applied:
    """The rosters the move touches, after it (see the module docstring). `value` is each
    player's worth over the rest of the season (`worth`), which picks a partner's drop and
    pickup. Raises MoveError for a move that can't be made."""
    mine = league.mine
    if mine is None:
        raise MoveError("LEAGUE_MOVE_NO_TEAM", "Court Vision could not tell which team in this league is yours")
    ids = [*move.give, *move.get, *move.add, *move.drop]
    if not ids:
        raise MoveError("LEAGUE_MOVE_EMPTY", "Pick a player to trade, add or drop")
    if len(set(ids)) != len(ids):
        raise MoveError("LEAGUE_MOVE_BAD_PLAYER", "A player is in the move twice")
    trade = bool(move.give or move.get)
    partner = None
    if trade:
        if move.partner is None:
            raise MoveError("LEAGUE_MOVE_NO_PARTNER", "A trade needs the team on the other side")
        if move.partner == mine:
            raise MoveError("LEAGUE_MOVE_BAD_PARTNER", "A trade is with another team in your league")
        partner = next((r for r in league.rosters if r.league_team_id == move.partner), None)
        if partner is None:
            raise MoveError("LEAGUE_MOVE_BAD_PARTNER", "That team isn't in your league")

    me = _roster(league, mine)
    by_id = {p.espn_id: p for p in me.players if p.espn_id is not None}
    for pid in (*move.give, *move.drop):
        if pid not in by_id:
            raise MoveError("LEAGUE_MOVE_NOT_YOURS", f"Player {pid} isn't on your roster")
    theirs = {p.espn_id: p for p in partner.players if p.espn_id is not None} if partner else {}
    for pid in move.get:
        if pid not in theirs:
            raise MoveError("LEAGUE_MOVE_NOT_THEIRS", f"Player {pid} isn't on {partner.team_name}'s roster")
    free = {p.espn_id: p for p in free_agents if p.espn_id is not None}
    for pid in move.add:
        if pid not in free:
            raise MoveError("LEAGUE_MOVE_NOT_FREE",
                            f"Player {pid} isn't among the free agents Court Vision read (the most owned)")

    give = tuple(by_id[i] for i in move.give)
    drop = tuple(by_id[i] for i in move.drop)
    get = tuple(theirs[i] for i in move.get)
    add = tuple(free[i] for i in move.add)
    out_ids = {*move.give, *move.drop}
    after = [p for p in me.players if p.espn_id not in out_ids] + [_bench(p) for p in (*get, *add)]
    limit = roster_limit(league.roster_slots)
    before = _active(me.players)
    if _active(after) > max(limit, before):
        over = _active(after) - max(limit, before)
        raise MoveError("LEAGUE_MOVE_ROSTER_FULL",
                        f"That leaves you {over} over your {limit} roster spots: add "
                        f"{'a drop' if over == 1 else f'{over} drops'}")
    rosters = {mine: replace(me, players=tuple(after))}

    partner_drops: list[lp.ProjPlayer] = []
    partner_adds: list[lp.ProjPlayer] = []
    if partner is not None:
        kept = [p for p in partner.players if p.espn_id not in set(move.get)] + [_bench(p) for p in give]
        kept, partner_drops, partner_adds = _fit(
            kept, _active(partner.players), limit, frozenset(move.give), frozenset(), free_agents,
            set(move.add), value)
        if _active(kept) > max(limit, _active(partner.players)):
            raise MoveError("LEAGUE_MOVE_PARTNER_ROSTER_FULL",
                            f"{partner.team_name} has no player to drop for that trade")
        rosters[partner.league_team_id] = replace(partner, players=tuple(kept))
    return Applied(rosters=rosters, give=give, get=get, add=add, drop=drop,
                   partner_drops=tuple(partner_drops), partner_adds=tuple(partner_adds),
                   open_spots=max(limit - _active(after), 0))


# ------------------------------- testing a move ------------------------------- #


def _side(before: Mapping, after: Mapping) -> dict:
    b = {k: before.get(k) for k in SIDE_FIELDS}
    a = {k: after.get(k) for k in SIDE_FIELDS}
    change = {}
    for k in SIDE_FIELDS:
        if a[k] is None or b[k] is None:
            change[k] = None
        else:
            places = 3 if k.endswith("odds") else (0 if k.endswith("rank") else 1)
            change[k] = round(a[k] - b[k], places) if places else a[k] - b[k]
    return {"league_team_id": before["league_team_id"], "team_name": before["team_name"],
            "before": b, "after": a, "change": change}


def _matchup_view(row: Mapping) -> dict:
    return {"you": row.get("you"), "rank": row.get("rank"), "opponent_score": row.get("opponent_score"),
            "win_chance": row.get("win_chance")}


def move_test(league: lp.League, weeks: Sequence[lp.DatedWeek], today: date,
              free_agents: Sequence[lp.ProjPlayer], move: Move, *, runs: int = lp.SIMULATIONS,
              seed: int = 0, from_day: Optional[date] = None) -> dict:
    """The league projected with and without the move, for both teams it touches (see the
    module docstring). Raises MoveError for a move that can't be made."""
    from_day = max(from_day or today + timedelta(days=1), today)
    days = season_days(league, weeks, from_day)
    value = worth([*(p for r in league.rosters for p in r.players), *free_agents], days)
    applied = apply_move(league, free_agents, move, value)
    before = lp.project(league, weeks, today, runs=runs, seed=seed)
    after = lp.project(league, weeks, today, runs=runs, seed=seed, moved=applied.rosters, moved_from=from_day)

    rows_b = {t["league_team_id"]: t for t in before["teams"]}
    rows_a = {t["league_team_id"]: t for t in after["teams"]}
    you = _side(rows_b[league.mine], rows_a[league.mine])
    them = _side(rows_b[move.partner], rows_a[move.partner]) if move.give or move.get else None

    after_m = {m["matchup"]: m for m in after["matchups"]}
    matchups = []
    for m in before["matchups"]:
        if m["status"] == "final":
            continue
        a = after_m[m["matchup"]]
        matchups.append({
            "matchup": m["matchup"], "status": m["status"], "playoffs": m["playoffs"], "weeks": m["weeks"],
            "start": m["start"], "end": m["end"], "schedule_incomplete": m["schedule_incomplete"],
            "opponent": m.get("opponent"), "opponent_league_team_id": m.get("opponent_league_team_id"),
            "before": _matchup_view(m), "after": _matchup_view(a),
        })
    return {
        "from_day": from_day.isoformat(),
        "move": {
            "partner_league_team_id": move.partner if them else None,
            "partner_name": them["team_name"] if them else None,
            **{k: [player_row(p, value) for p in getattr(applied, k)]
               for k in ("give", "get", "add", "drop", "partner_drops", "partner_adds")},
            "open_spots": applied.open_spots,
        },
        "you": you,
        "partner": them,
        "matchups": matchups,
        "simulations": after["simulations"],
        "in_playoffs": after["in_playoffs"],
        "incomplete_weeks": after["incomplete_weeks"],
    }


# ------------------------------- the trade finder ------------------------------- #


def _key(p: lp.ProjPlayer) -> int:
    return p.espn_id if p.espn_id is not None else -id(p)


class Lineups:
    """Lineups over a run of days, remembered by the set of players playing each day. A
    day's value is `league_projection.day_value`'s for a day read whole: the same matroid
    greedy (ties aside, which don't move the total)."""

    def __init__(self, days: Sequence[tuple[date, frozenset[str]]], slots: Sequence[str]):
        self.days = [(d, t) for d, t in days if t]
        self.slots = tuple(slots)
        self.ev: dict[int, dict[int, float]] = {}       # player -> day index -> expected points
        self._seats: dict[int, tuple[int, ...]] = {}
        self._memo: dict[tuple[int, frozenset[int]], tuple[float, tuple[Optional[int], ...]]] = {}
        self.evaluated = 0

    def register(self, p: lp.ProjPlayer) -> int:
        k = _key(p)
        if k in self.ev:
            return k
        seats = seat_indices(CongestionPlayer(id=0, value=0.0, team=p.team, slots=p.slots), self.slots)
        ev: dict[int, float] = {}
        if p.team is not None and p.value > 0 and (seats or not self.slots):
            for i, (d, teams) in enumerate(self.days):
                if p.team in teams:
                    x = p.value * p.chance_on(d)
                    if x > 0:
                        ev[i] = x
        self.ev[k], self._seats[k] = ev, seats
        return k

    def seats_of(self, k: int) -> tuple[int, ...]:
        """The seats (indices into `slots`) he can fill."""
        return self._seats[k]

    def raw(self, k: int) -> float:
        """His points over the days if every game counts: the most he can add to a lineup."""
        return sum(self.ev[k].values())

    def seat(self, i: int, keys: frozenset[int]) -> tuple[float, tuple[Optional[int], ...]]:
        """Day `i`'s lineup of `keys` (the players playing it): its value and who holds each seat."""
        hit = self._memo.get((i, keys))
        if hit is not None:
            return hit
        self.evaluated += 1
        ev, seats = self.ev, self._seats
        owner: list[Optional[int]] = [None] * len(self.slots)
        total = 0.0
        if not self.slots:
            total = sum(ev[k][i] for k in keys)
        else:
            def place(k: int, seen: set[int]) -> bool:
                for j in seats[k]:
                    if j not in seen:
                        seen.add(j)
                        h = owner[j]
                        if h is None or place(h, seen):
                            owner[j] = k
                            return True
                return False

            filled = 0
            for k in sorted(keys, key=lambda k: (-ev[k][i], k)):
                if place(k, set()):
                    total += ev[k][i]
                    filled += 1
                    if filled == len(owner):
                        break
        out = (total, tuple(owner))
        self._memo[(i, keys)] = out
        return out

    def day(self, i: int, keys: frozenset[int]) -> float:
        return self.seat(i, keys)[0]

    def gain(self, i: int, keys: frozenset[int], k: int) -> float:
        """What `k` adds to day `i`'s lineup of `keys`, read off that lineup: all of his value
        when a chain of re-seatings frees a seat for him, else his value over the least of the
        starters he could put out (the matroid's circuit), when more."""
        x = self.ev[k][i]
        if not self.slots:
            return x
        _total, owner = self.seat(i, keys)
        ev, seats = self.ev, self._seats
        seen: set[int] = set()
        stack = list(seats[k])
        low = x
        while stack:
            j = stack.pop()
            if j in seen:
                continue
            seen.add(j)
            h = owner[j]
            if h is None:
                return x
            low = min(low, ev[h][i])
            stack.extend(seats[h])
        return x - low

    def by_day(self, keys: Iterable[int]) -> dict[int, frozenset[int]]:
        out: dict[int, set[int]] = {}
        for k in keys:
            for i in self.ev[k]:
                out.setdefault(i, set()).add(k)
        return {i: frozenset(s) for i, s in out.items()}

    def total(self, keys: Iterable[int]) -> float:
        return sum(self.day(i, s) for i, s in self.by_day(keys).items())

    def change(self, base: Mapping[int, frozenset[int]], out: Sequence[int], into: Sequence[int]) -> float:
        """What swapping `out` for `into` changes a roster's lineups by, from its `by_day`."""
        touched: set[int] = set()
        for k in (*out, *into):
            touched.update(self.ev[k])
        gone = frozenset(out)
        delta = 0.0
        for i in touched:
            was = base.get(i, frozenset())
            now = (was - gone) | frozenset(k for k in into if i in self.ev[k])
            if now != was:
                delta += self.day(i, now) - self.day(i, was)
        return delta

    def swap(self, base: Mapping[int, frozenset[int]], loss: float, out: int, into: int) -> float:
        """`change(base, [out], [into])` for one player each way, faster: without `out`
        (`loss` is what that costs) and `into` added on his days, one day's lineup at a time."""
        delta = -loss
        empty: frozenset[int] = frozenset()
        for i in self.ev[into]:
            was = base.get(i, empty)
            delta += self.gain(i, was - {out} if out in was else was, into)
        return delta


@dataclass
class _Side:
    """One roster in the search: its players, their lineups by day and each one's loss."""

    roster: lp.Roster
    base: dict[int, frozenset[int]]
    loss: dict[int, float]                  # what its lineups lose without him, alone
    before: int                             # players held outside IR


@dataclass
class Trade:
    partner: int
    give: tuple[lp.ProjPlayer, ...]
    get: tuple[lp.ProjPlayer, ...]
    bound: float = float("inf")
    estimate: float = float("inf")          # what valuing it in full is expected to give: the order
    add: tuple[lp.ProjPlayer, ...] = ()
    drop: tuple[lp.ProjPlayer, ...] = ()
    partner_adds: tuple[lp.ProjPlayer, ...] = ()
    partner_drops: tuple[lp.ProjPlayer, ...] = ()
    you: float = float("-inf")
    them: float = float("-inf")

    @property
    def score(self) -> float:
        return min(self.you, 2 * self.them)


def _chosen(found: Iterable[Trade], kept: int) -> list[Trade]:
    """The trades kept: best score first, at most `PER_PLAYER` bringing you the same player."""
    out: list[Trade] = []
    per: dict[int, int] = {}
    for c in sorted(found, key=lambda c: (-c.score, -c.you, c.partner,
                                          [p.espn_id for p in c.give], [p.espn_id for p in c.get])):
        got = [p.espn_id for p in c.get]
        if any(per.get(g, 0) >= PER_PLAYER for g in got):
            continue
        out.append(c)
        for g in got:
            per[g] = per.get(g, 0) + 1
        if len(out) == kept:
            break
    return out


@dataclass(frozen=True)
class TradeInputs:
    """What the trade finder searches from: the window's days from the day the move counts,
    every player's worth over the rest of the season (`worth`), the least a side must gain over
    the window, the roster spots and the lineup's seats."""

    from_day: date
    window: list[tuple[date, frozenset[str]]]
    value: dict[int, float]
    span: int                               # days from the window's first to its last
    per_week: float
    min_total: float                        # MIN_GAIN a week over the window; inf without days
    limit: int
    slots: tuple[str, ...]


def trade_inputs(league: lp.League, weeks: Sequence[lp.DatedWeek], today: date,
                 free_agents: Sequence[lp.ProjPlayer], first: int, last: int,
                 from_day: Optional[date] = None) -> TradeInputs:
    """`TradeInputs` for matchups `first` to `last`, the move counting from `from_day`
    (tomorrow by default)."""
    from_day = max(from_day or today + timedelta(days=1), today)
    _, window = lv.window_days(league.periods, weeks, first, last, from_day)
    value = worth([*(p for r in league.rosters for p in r.players), *free_agents],
                  season_days(league, weeks, from_day))
    span = (window[-1][0] - window[0][0]).days + 1 if window else 0
    per_week = 7.0 / span if span else 0.0
    min_total = MIN_GAIN / per_week if per_week else float("inf")
    return TradeInputs(from_day, window, value, span, per_week, min_total, roster_limit(league.roster_slots),
                       active_slots(league.roster_slots))


def trade_pool(free_agents: Sequence[lp.ProjPlayer], value: Mapping[int, float]) -> list[lp.ProjPlayer]:
    """The free agents a side can pick up, the most worth first."""
    return sorted((p for p in free_agents if p.espn_id is not None),
                  key=lambda p: (-value.get(p.espn_id, 0.0), p.name))


@dataclass
class TradeSearch:
    """The trade finder's search, before it is put in rows (`trades_response`)."""

    trades: list[Trade]                     # the ones kept, best for you first
    my_moves: list[tuple[lp.ProjPlayer, Optional[lp.ProjPlayer], float]]
    their_moves: dict[int, list[tuple[lp.ProjPlayer, Optional[lp.ProjPlayer], float]]]
    tried: int
    valued: int
    both_gain: int
    complete: bool
    lineups_valued: int


def check_search(league: lp.League, partner: Optional[int] = None) -> None:
    """Raise the `MoveError` a trade search of `league` (one team's only, with `partner`) can't
    start for, whichever finder answers it."""
    if league.mine is None:
        raise MoveError("LEAGUE_MOVE_NO_TEAM", "Court Vision could not tell which team in this league is yours")
    if partner is not None and (partner == league.mine or all(r.league_team_id != partner for r in league.rosters)):
        raise MoveError("LEAGUE_MOVE_BAD_PARTNER", "That team isn't another team in your league")


def find_trades(league: lp.League, weeks: Sequence[lp.DatedWeek], today: date,
                free_agents: Sequence[lp.ProjPlayer], first: int, last: int, *,
                protected: frozenset[int] = frozenset(), partner: Optional[int] = None,
                from_day: Optional[date] = None, kept: int = TRADES_KEPT, valued: int = VALUED) -> dict:
    """The trades both sides gain from over matchups `first` to `last` (see the module
    docstring), best for you first. `protected`: your players by ESPN id, never offered or
    dropped. `partner`: search one team only."""
    check_search(league, partner)
    mine = league.mine
    inputs = trade_inputs(league, weeks, today, free_agents, first, last, from_day)
    value, min_total, limit = inputs.value, inputs.min_total, inputs.limit

    lu = Lineups(inputs.window, inputs.slots)
    pool = trade_pool(free_agents, value)
    for p in pool:
        lu.register(p)

    by_raw = sorted(pool, key=lambda p: (-lu.raw(_key(p)), p.name))
    empty: frozenset[int] = frozenset()

    def pickups(r: lp.Roster, keep: frozenset[int], skip: frozenset[int] = frozenset(),
                plain: bool = False) -> tuple[lp.Roster, list[tuple]]:
        """The roster after the free-agent moves it gains from alone: the best add (for the
        drop that costs least, none when it has an open spot), again while one gains at least
        `min_total`, up to `PICKUPS`. Never drops a player in `keep`, on IR or picked up by an
        earlier move, nor adds one in `skip`. `plain`: a drop only for a free agent worth more
        over the rest of the season. Exact: a free agent adds no more than all his
        games (`raw`) nor, with a drop, more than added alone."""
        players: list[lp.ProjPlayer] = list(r.players)
        moves: list[tuple[lp.ProjPlayer, Optional[lp.ProjPlayer], float]] = []
        used: set[int] = set()

        def beats(gain: float) -> bool:
            # at least min_total to be taken at all, then strictly more than the best so far
            return gain > best if pick is not None else gain >= min_total

        for _ in range(PICKUPS):
            base = lu.by_day([lu.register(p) for p in players])
            drops = [p for p in players
                     if p.slot != "IR" and p.espn_id is not None and p.espn_id not in keep and p.espn_id not in used]
            loss = {_key(p): -lu.change(base, [_key(p)], []) for p in drops}
            drops.sort(key=lambda p: (loss[_key(p)], p.name))
            room = _active(players) < limit
            best, pick = min_total, None
            for f in by_raw:
                kf = _key(f)
                if not beats(lu.raw(kf)):
                    break
                if f.espn_id in used or f.espn_id in skip:
                    continue
                alone = sum(lu.gain(i, base.get(i, empty), kf) for i in lu.ev[kf])
                if not beats(alone):
                    continue
                if room:
                    best, pick = alone, (f, None)
                    continue
                evf = lu.ev[kf]
                for d in drops:
                    kd = _key(d)
                    if plain and value.get(d.espn_id, 0.0) >= value.get(f.espn_id, 0.0):
                        continue
                    # dropping d frees f no more than d's own points on f's days, so the swap
                    # gains at most that over what d's loss costs
                    if not beats(alone - loss[kd] + sum(lu.ev[kd].get(i, 0.0) for i in evf)):
                        continue
                    gained = lu.swap(base, loss[kd], kd, kf)
                    if beats(gained):
                        best, pick = gained, (f, d)
                        if gained >= alone:         # no drop does better than none
                            break
            if pick is None:
                break
            f, d = pick
            players = [p for p in players if p is not d] + [_bench(f)]
            used.add(f.espn_id)
            moves.append((f, d, best))
        return replace(r, players=tuple(players)), moves

    def side(r: lp.Roster) -> _Side:
        keys = [lu.register(p) for p in r.players]
        base = lu.by_day(keys)
        return _Side(r, base, {k: -lu.change(base, [k], []) for k in keys}, _active(r.players))

    # every side as it stands after its own free-agent moves (see the module docstring)
    mine_after, my_moves = pickups(_roster(league, mine), protected)
    me = side(mine_after)
    my_adds = frozenset(f.espn_id for f, _, _ in my_moves)
    keep_mine = protected | my_adds
    others: dict[int, _Side] = {}
    their_moves: dict[int, list[tuple]] = {}
    for r in league.rosters:
        if r.league_team_id != mine and (partner is None or r.league_team_id == partner):
            after, their_moves[r.league_team_id] = pickups(r, frozenset(), my_adds, plain=True)
            others[r.league_team_id] = side(after)
    picked = {tid: frozenset(f.espn_id for f, _, _ in mv) for tid, mv in their_moves.items()}
    offered = [p for p in me.roster.players if p.espn_id is not None and p.espn_id not in keep_mine]
    w = lambda p: value.get(p.espn_id, 0.0)             # noqa: E731

    def theirs_of(tid: int) -> list[lp.ProjPlayer]:
        return [p for p in others[tid].roster.players if p.espn_id is not None and p.espn_id not in picked[tid]]

    def fit(c: Trade) -> bool:
        """The trade's drops and pickups on both sides; False when you'd have to drop a
        protected player, or either side has nobody left to drop."""
        t = others[c.partner]
        give_ids = frozenset(p.espn_id for p in c.give)
        get_ids = frozenset(p.espn_id for p in c.get)
        taken = set(my_adds | picked[c.partner])
        ours = [p for p in me.roster.players if p.espn_id not in give_ids] + [_bench(p) for p in c.get]
        ours, drop, add = _fit(ours, me.before, limit, get_ids, keep_mine, pool, taken, value)
        if _active(ours) > max(limit, me.before):
            return False
        theirs_after = [p for p in t.roster.players if p.espn_id not in get_ids] + [_bench(p) for p in c.give]
        theirs_after, p_drops, p_adds = _fit(theirs_after, t.before, limit, give_ids, picked[c.partner], pool,
                                             taken, value)
        if _active(theirs_after) > max(limit, t.before):
            return False
        c.add, c.drop, c.partner_adds, c.partner_drops = tuple(add), tuple(drop), tuple(p_adds), tuple(p_drops)
        return True

    def value_trade(c: Trade) -> None:
        if not fit(c):
            return
        t = others[c.partner]
        c.you = lu.change(me.base, [_key(p) for p in (*c.give, *c.drop)], [_key(p) for p in (*c.get, *c.add)])
        c.them = lu.change(t.base, [_key(p) for p in (*c.get, *c.partner_drops)],
                           [_key(p) for p in (*c.give, *c.partner_adds)])

    found: list[Trade] = []
    cands: list[Trade] = []
    tried = 0
    # one for one, every pair valued: a swap each way, read off the day's lineup without the
    # player going out. A swap that moves someone to or from IR changes how many a roster holds,
    # so it is valued in full with the rest, the swap its bound (a forced drop only costs)
    swap_you: dict[tuple[int, int], float] = {}
    swap_them: dict[tuple[int, int], float] = {}
    for tid, t in others.items():
        theirs = theirs_of(tid)
        for g in offered:
            for q in theirs:
                tried += 1
                you = lu.swap(me.base, me.loss[_key(g)], _key(g), _key(q))
                them = lu.swap(t.base, t.loss[_key(q)], _key(q), _key(g))
                swap_you[(g.espn_id, q.espn_id)], swap_them[(q.espn_id, g.espn_id)] = you, them
                c = Trade(tid, (g,), (q,))
                if g.slot == "IR" or q.slot == "IR":
                    c.bound = c.estimate = min(you, 2 * them)
                    if you >= min_total and them >= min_total:
                        cands.append(c)
                    continue
                c.you, c.them = you, them
                if you >= min_total and them >= min_total:
                    found.append(c)

    # two for one only to consolidate (the one is worth more than each of the two), bounded by
    # the swaps (submodularity): giving g1 and g2 for q gains no more than swapping either for
    # q, plus what the free agent filling the spot adds without both; receiving g1 and g2 for
    # q gains no more than both swaps and what q's loss cost once
    # the free agent a side that gives two picks up first in a trade with each partner: the best
    # one neither side took on its own
    fill_by = {tid: next((p for p in pool if p.espn_id not in my_adds | picked[tid]), None) for tid in others}
    fills: dict[tuple[int, int, frozenset[int]], float] = {}

    def fill_gain(s: _Side, who: int, fill: Optional[lp.ProjPlayer], out: frozenset[int]) -> float:
        if fill is None:
            return 0.0
        fk = _key(fill)
        key = (who, fk, out)
        if key not in fills:
            fills[key] = sum(lu.gain(i, s.base.get(i, empty) - out, fk) for i in lu.ev[fk])
        return fills[key]

    def fill_most(fill: Optional[lp.ProjPlayer]) -> float:
        return fill.value * len(lu.ev[_key(fill)]) if fill else 0.0

    def low_after(s: _Side, out: lp.ProjPlayer, keep: frozenset[int] = frozenset()) -> Optional[lp.ProjPlayer]:
        """The player a side drops when one more comes in for `out` than leaves."""
        left = [p for p in s.roster.players if p is not out and p.slot != "IR" and p.espn_id not in keep]
        return min(left, key=lambda p: (w(p), p.name)) if left else None

    def drop_loss(s: _Side, p: Optional[lp.ProjPlayer]) -> float:
        # nobody left to drop (all protected or on IR): the estimate leaves it out, and the
        # full valuation finds whether the trade fits at all
        return s.loss.get(_key(p), 0.0) if p is not None else 0.0

    for tid, t in others.items():
        theirs, fill = theirs_of(tid), fill_by[tid]
        for q in theirs:
            kq = q.espn_id
            for g1, g2 in combinations(offered, 2):
                if not (w(g1) < w(q) and w(g2) < w(q)):
                    continue
                tried += 1
                k1, k2 = g1.espn_id, g2.espn_id
                ub_them = swap_them[(kq, k1)] + swap_them[(kq, k2)] + t.loss[_key(q)]
                if ub_them < min_total:
                    continue
                ub_you = min(swap_you[(k1, kq)], swap_you[(k2, kq)])
                if ub_you + fill_most(fill) < min_total:
                    continue
                gained = fill_gain(me, mine, fill, frozenset((_key(g1), _key(g2))))
                ub_you += gained
                if ub_you >= min_total:
                    # as if the two went out apart, and the partner's drop cost him alone
                    est_you = gained + (swap_you[(k1, kq)] - me.loss[_key(g2)]
                                        + swap_you[(k2, kq)] - me.loss[_key(g1)]) / 2
                    est_them = ub_them - drop_loss(t, low_after(t, q, picked[tid]))
                    cands.append(Trade(tid, (g1, g2), (q,), bound=min(ub_you, 2 * ub_them),
                                        estimate=min(est_you, 2 * est_them)))
        for g in offered:
            kg = g.espn_id
            for q1, q2 in combinations(theirs, 2):
                if not (w(q1) < w(g) and w(q2) < w(g)):
                    continue
                tried += 1
                k1, k2 = q1.espn_id, q2.espn_id
                ub_you = swap_you[(kg, k1)] + swap_you[(kg, k2)] + me.loss[_key(g)]
                if ub_you < min_total:
                    continue
                ub_them = min(swap_them[(k1, kg)], swap_them[(k2, kg)])
                if ub_them + fill_most(fill) < min_total:
                    continue
                gained = fill_gain(t, tid, fill, frozenset((_key(q1), _key(q2))))
                ub_them += gained
                if ub_them >= min_total:
                    est_you = ub_you - drop_loss(me, low_after(me, g, keep_mine))
                    est_them = gained + (swap_them[(k1, kg)] - t.loss[_key(q2)]
                                         + swap_them[(k2, kg)] - t.loss[_key(q1)]) / 2
                    cands.append(Trade(tid, (g,), (q1, q2), bound=min(ub_you, 2 * ub_them),
                                        estimate=min(est_you, 2 * est_them)))

    # the rest valued in full, the most promising first, until no bound left can make the list
    for c in found:
        fit(c)
    cands.sort(key=lambda c: (-c.estimate, -c.bound))
    ceiling = [float("-inf")] * (len(cands) + 1)       # the best bound from each candidate on
    for n in range(len(cands) - 1, -1, -1):
        ceiling[n] = max(cands[n].bound, ceiling[n + 1])
    done, complete = 0, True
    top = _chosen(found, kept)
    for n, c in enumerate(cands):
        if len(top) == kept and ceiling[n] < top[-1].score:
            break
        if done >= valued:
            complete = False
            break
        value_trade(c)
        done += 1
        if c.you >= min_total and c.them >= min_total:
            found.append(c)
            # chosen again at once: a trade bringing two players can push out two kept ones
            # (`PER_PLAYER`) and lower the cut, so a stale list could stop the search early
            top = _chosen(found, kept)

    search = TradeSearch(top, my_moves, their_moves, tried, len(swap_you) + done, len(found), complete,
                         lu.evaluated)
    return trades_response(league, inputs, {k: lu.raw(k) for k in lu.ev}, search)


def trades_response(league: lp.League, inputs: TradeInputs, raw: Mapping[int, float], search: TradeSearch) -> dict:
    """The trade finder's answer: its search in rows. `raw` is each player's points over the
    window if every game counts (`Lineups.raw`, by `_key`)."""
    names = {r.league_team_id: r.team_name for r in league.rosters}
    value, per_week, window = inputs.value, inputs.per_week, inputs.window

    def rows(ps: Iterable[lp.ProjPlayer]) -> list[dict]:
        return [player_row(p, value, raw) for p in ps]

    def pickup_row(f: lp.ProjPlayer, d: Optional[lp.ProjPlayer], gained: float) -> dict:
        return {"add": player_row(f, value, raw), "drop": player_row(d, value, raw) if d is not None else None,
                "gain": _r(gained), "gain_week": _r(gained * per_week)}

    return {
        "from_day": inputs.from_day.isoformat(),
        "start": window[0][0].isoformat() if window else None,
        "end": window[-1][0].isoformat() if window else None,
        "days": inputs.span,
        "trades": [{
            "kind": f"{len(c.give)}-for-{len(c.get)}",
            "partner_league_team_id": c.partner, "partner_name": names[c.partner],
            "give": rows(c.give), "get": rows(c.get), "add": rows(c.add), "drop": rows(c.drop),
            "partner_adds": rows(c.partner_adds), "partner_drops": rows(c.partner_drops),
            "you_gain": _r(c.you), "them_gain": _r(c.them),
            "you_gain_week": _r(c.you * per_week), "them_gain_week": _r(c.them * per_week),
        } for c in search.trades],
        "free_agent_moves": [pickup_row(*m) for m in search.my_moves],
        "partner_free_agent_moves": [{"partner_league_team_id": tid, "partner_name": names[tid], **pickup_row(*m)}
                                     for tid, mv in search.their_moves.items() for m in mv],
        "tried": search.tried,
        "valued": search.valued,
        "both_gain": search.both_gain,
        "complete": search.complete,
        "lineups_valued": search.lineups_valued,
    }
