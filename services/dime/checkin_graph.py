"""
The decision graph: a check-in's calls worked out without Claude, from the board alone.

A check-in answers the same few questions every time (James, 2026-12-23: "there's a fairly bounded
set of decisions you have to make at each check-in, so maybe we can build up a decision graph, dump a
bunch of context in, and then use a decision model like Jev"). Each is a `Fork` here: one move the
team could make, and who can say whether to make it.

- **Code**, where the numbers settle it: a bench player worth clearly more tonight, a free agent with
  a clearly better season price, a hold on a player who is gone.
- **Jev** (`cv_core.jev`), where it turns on something read rather than counted: two starters priced
  about the same, whose recent games or tight schedule should break the tie; whether news ends the
  reason for a hold. Every such question goes in one request, answered yes or no with a probability.
- **Claude**, where Jev is unsure or the board is missing what the fork needs.

So a pick is `change` (make the fork's move), `hold` (don't) or `claude` (ask). The first two are the
words a check-in logs its own calls in (services/dime/decisions.py), and `compare` holds the picks
against those calls.

What the picks are for is `new_to_decide`: a check-in between Dime's mornings runs only when they hold
something Claude hasn't looked at since (James, 2026-12-31, on a card: "Skip quiet check-ins"). In 55
check-ins the graph's own moves were worse than Dime's, but it was good at telling when there was
nothing to decide, so it never makes a move: it says whether to ask.

Everything here is a pure function of a board as `get_checkin_board` laid it out, so a stored
check-in can be worked out again under later rules: raise `VERSION` when a pick could come out
differently. services/dime/checkin_graph_runs.py runs it, before a check-in to say whether there is one,
and beside Dime after it, and keeps the result.

The thresholds are set from the calls Claude made on both check-in teams from Dec 22 to 24, 2026: it
left every swap worth 6% of the starter's night alone, citing recent games or a back-to-back, and made
those worth 9% and up; it added a free agent priced level with the player dropped only when his last
ten games were far better, and went by season price alone once the matchup was decided.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Collection, Iterable, Mapping, Optional, Sequence

from cv_core.nba_calendar import EASTERN, fantasy_day

VERSION = 2

CHANGE, HOLD, CLAUDE = "change", "hold", "claude"
CODE, JEV = "code", "jev"
SAME, DIFFERS, ASKED = "same", "differs", "asked"

# A swap's gain against what the starter is expected to score: from the first it is made, under the
# second it is noise, and between them Jev looks at more than the two numbers
SWAP_MADE, SWAP_NOISE = 0.10, 0.02
# A free agent's season price against the dropped player's
ADD_MADE, ADD_LEVEL = 0.10, -0.05
# What a level add, and one that gives up the better player, must bring the week to be asked about
# (points; a category value is scaled to them: an average player is about 25 a game in either)
LEVEL_GAIN, RENTAL_GAIN = 1.0, 5.0
# A win chance outside these is a decided matchup: the week's points stop mattering
CONTESTED = (0.05, 0.95)
# Jev's probability of a yes: this much is a yes, this little a no
YES, NO = 0.7, 0.3
FRESH = timedelta(hours=36)

LINES = ("season", "last_10", "last_5")
# What in a fork's `move` is a player; the rest is a pickup, a lane or a hold
MOVED = frozenset({"start", "sit", "ir", "activate", "add", "drop", "gone"})


@dataclass
class Fork:
    """One move the team could make. `move` says it in NBA ids: start / sit, ir, add / drop, gone (a player
    to replace, however that is done), or the cancel, clear or lane it is about. Without a `pick` it waits
    for Jev's answer to `question`, where a yes is `yes` and a no is `no`."""

    key: str
    asks: str
    move: dict[str, Any] = field(default_factory=dict)
    by: str = CODE
    pick: Optional[str] = None
    why: str = ""
    question: Optional[dict[str, Any]] = None
    facts: dict[str, Any] = field(default_factory=dict)      # what the question is about, for Jev
    players: tuple[int, ...] = ()                            # whose cards it needs
    yes: str = CHANGE
    no: str = HOLD
    chance: Optional[float] = None                           # Jev's, of a yes

    @property
    def name(self) -> str:
        return self.key.replace(":", "_")

    @property
    def about(self) -> set[int]:
        """The players the question is about: the ones it moves, and those whose cards it needs."""
        moved = [v for k, v in self.move.items() if k in MOVED]
        return {*self.players, *(pid for v in moved for pid in (v if isinstance(v, list) else [v]))}

    def view(self) -> dict[str, Any]:
        out: dict[str, Any] = {"key": self.key, "asks": self.asks, "move": self.move, "by": self.by, "pick": self.pick,
                               "why": self.why}
        return out if self.chance is None else {**out, "chance": self.chance}


# ------------------------------- the board, looked things up in ------------------------------- #


def _rows(part: Optional[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [dict(zip(part["columns"], row)) for row in part["rows"]] if part else []


def _id(player: Optional[Mapping[str, Any]]) -> Optional[int]:
    return player.get("player_id") if player else None


def _name(player: Optional[Mapping[str, Any]]) -> str:
    return str(player.get("name")) if player else "nobody"


class Board:
    """A stored board, read `at` a time, with the players the check-in's events `named`. Its parts are
    absent when they couldn't be read, so every lookup is soft. Its own `today` wins over `at`, which can
    be the check-in's start: the board is read a little later, on the next day if that crossed the rollover."""

    def __init__(self, data: Mapping[str, Any], at: datetime, named: Sequence[int] = ()):
        self.data = data
        self.at = at
        self.today = date.fromisoformat(data["today"]) if data.get("today") else fantasy_day(at)
        self.named = tuple(named)
        self.roster = {r["player_id"]: r for r in _rows(data.get("roster")) if r["player_id"] is not None}
        self.cards = {p["player_id"]: p for p in (data.get("players") or {}).get("players", ())}
        self.unread = {str(line).split(":")[0] for line in data.get("unread", ())}
        self.tonight: Mapping[str, Any] = data.get("tonight") or {}
        self.automations: Mapping[str, Any] = data.get("automations") or {}
        self.matchup: Mapping[str, Any] = data.get("matchup") or {}

    @property
    def win_chance(self) -> Optional[float]:
        return self.matchup.get("win_chance")

    @property
    def decided(self) -> bool:
        chance = self.win_chance
        return chance is not None and not CONTESTED[0] <= chance <= CONTESTED[1]

    def expected(self, pid: Optional[int]) -> Optional[float]:
        """What a rostered player should score tonight; None when he doesn't play or is out."""
        row = self.roster.get(pid) if pid is not None else None
        first = next(iter(row["expected"] or ()), None) if row else None
        return float(first) if isinstance(first, (int, float)) else None

    def season(self, pid: Optional[int]) -> Optional[float]:
        """A player's rest-of-season price: a free agent's is on his card only."""
        for held in (self.roster.get(pid), self.cards.get(pid)) if pid is not None else ():
            if held is not None and held.get("ros_per_game") is not None:
                return float(held["ros_per_game"])
        return None

    def status(self, pid: Optional[int]) -> Optional[Any]:
        card, row = self.cards.get(pid), self.roster.get(pid)
        return (card or {}).get("status") or (row or {}).get("status")

    def carded(self, players: Iterable[int]) -> bool:
        """Whether the board holds these players' cards, so their recent games."""
        return all(pid in self.cards for pid in players)

    def nameless(self, text: Optional[str]) -> Optional[str]:
        """Dime's own words as they may leave us: without the two teams' names, which it reads on its board."""
        for side, word in (("you", "our team"), ("opponent", "the opponent")):
            name = (self.matchup.get(side) or {}).get("name")
            if text and name:
                text = re.sub(rf"(?<!\w){re.escape(name)}(?!\w)", word, text, flags=re.IGNORECASE)
        return text

    def headlines(self, player: Optional[Mapping[str, Any]]) -> list[str]:
        """The board's news lines about him: a roster player's only."""
        name = (player or {}).get("name")
        return [str(row[3]) for row in self.data.get("news") or () if name and name in str(row[2]).split(", ")]

    def stirred(self, player: Optional[Mapping[str, Any]]) -> bool:
        """Whether anything is said about him that a plan made before could have missed."""
        pid = _id(player)
        news = (self.cards.get(pid) or {}).get("news") or {}
        published = _instant(news.get("published_at"))
        fresh = published is not None and self.at - published <= FRESH
        return fresh or bool(self.headlines(player)) or self.status(pid) is not None


def _instant(value: Any) -> Optional[datetime]:
    """A stored time with its offset, as every tool result writes one; None for anything else."""
    try:
        at = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return at if at.tzinfo is not None else None


# ------------------------------- the forks ------------------------------- #


def _noul(instructions: str, yes: str, no: str) -> dict[str, Any]:
    return {"type": "noul", "instructions": instructions, "criteria": {"true": yes, "false": no}}


def _by_games(b: Board, fork: Fork, players: Iterable[Optional[int]]) -> bool:
    """Put the fork to Jev on these players' recent games; Claude's, and False, where the board has no games."""
    fork.players = tuple(pid for pid in players if pid is not None)
    if b.carded(fork.players):
        fork.by, fork.pick = JEV, None
        return True
    fork.pick, fork.why = CLAUDE, fork.why + ", and their recent games aren't on the board"
    return False


def _swap(b: Board, swap: Mapping[str, Any]) -> Fork:
    """Start a bench player over a starter tonight."""
    start, sit = swap["start"], swap.get("sit")
    gain = float(swap["gain"])
    fork = Fork(f"start:{_id(start)}", f"Start {_name(start)}" + (f" over {_name(sit)}" if sit else " in an open spot"),
                {"start": _id(start), **({"sit": _id(sit)} if sit else {})})
    if sit is None:
        fork.pick, fork.why = CHANGE, f"+{gain} in a spot nobody fills"
        return fork
    if any("pinned" in (b.roster.get(_id(p)) or {}).get("flags", ()) for p in (start, sit)):
        fork.pick, fork.why = HOLD, "one of them is pinned to his slot"
        return fork
    worth = b.expected(_id(sit)) or 0.0
    share = gain / worth if worth > 0 else 1.0
    fork.why = f"+{gain}, " + (f"{share:.0%} of the starter's night" if worth > 0 else "and the starter has nothing coming")
    if share >= SWAP_MADE or share < SWAP_NOISE:
        fork.pick = CHANGE if share >= SWAP_MADE else HOLD
        return fork
    if not _by_games(b, fork, (_id(start), _id(sit))):
        return fork
    call = f"calls.{fork.name}"
    fork.facts = {"bench_player": _name(start), "starter": _name(sit), "bench_player_expected": b.expected(_id(start)),
                  "starter_expected": worth}
    fork.question = _noul(
        f"Tonight's lineup has room for one of `{call}.bench_player` and `{call}.starter`. The expected points are "
        "close. Going by both players' entries in `players`, should the bench player start instead?",
        "The bench player is the better start tonight: his recent games back up his higher number, or the starter "
        "has cooled off, lost minutes, is coming back from an injury or may be rested.",
        "The starter should stay: his recent games are as good or better, or the bench player is the one with "
        "fewer minutes, a health question, or a game on back-to-back nights he may sit out.")
    return fork


def _fill_to_come(b: Board) -> bool:
    """Whether auto-lineup has yet to make today's fill, which is then not a check-in's to make. It does so once, in
    its window: what the fill would still change after that (a late scratch) is nobody else's."""
    auto = b.automations.get("auto_lineup") or {}
    closes = (auto.get("window_et") or {}).get("closes_et")
    if not (auto.get("runs") and auto.get("applies") and closes) or auto.get("wrote_today"):
        return False
    return b.at < EASTERN.localize(datetime.combine(b.today, time.fromisoformat(closes)))


def _reserve(b: Board) -> list[Fork]:
    """IR's seats once they are taken: a player who is out could have one, which somebody has to leave, and
    one who holds one can play again. Either costs a player, so it is Claude's to weigh."""
    seated = {pid for pid, row in b.roster.items() if row["slot"] == "IR"}
    if b.tonight.get("blocked") or not seated:
        return []
    moving = {m.get("player_id") for m in b.tonight.get("to_ir", ())}
    forks = []
    for pid, row in b.roster.items():
        status = str(row["status"] or "").lower()
        if pid in seated and (not status or status.startswith("available")):
            forks.append(Fork(f"back:{pid}", f"Activate {row['name']} from IR", {"activate": pid}, pick=CLAUDE,
                              why="he can play again"))
        elif pid not in seated | moving and status.startswith("out") and "IR" in (row["eligible"] or "").split("/"):
            # Not `ir:`, the move with a seat free: turning down one, which costs a player, says nothing of the other
            forks.append(Fork(f"room:{pid}", f"Make room on IR for {row['name']}", {"ir": pid}, pick=CLAUDE,
                              why="he is out, and IR's seats are taken"))
    return forks


def _lineup(b: Board) -> list[Fork]:
    if b.tonight.get("blocked"):
        return []                      # nobody can change this team's lineup now, so there is nothing to call
    forks = [Fork(f"ir:{m['player_id']}", f"Move {m['name']} to IR", {"ir": m["player_id"]}, pick=CHANGE,
                  why="he is out and IR has a seat") for m in b.tonight.get("to_ir", ()) if m.get("player_id") is not None]
    fill = [m for m in b.tonight.get("fill", ()) if m.get("role") == "start" and m.get("player_id") is not None]
    if fill and not _fill_to_come(b):
        forks.append(Fork("fill", "Start " + ", ".join(m["name"] for m in fill), {"start": [m["player_id"] for m in fill]},
                          pick=CHANGE, why="they play tonight in place of players who don't"))
    return forks + [_swap(b, swap) for swap in b.tonight.get("swaps", ()) if _id(swap["start"]) is not None]


def _absences(b: Board) -> list[Fork]:
    """The players this check-in's events are about: is one of them gone for long?"""
    forks = []
    moving = {m.get("player_id") for m in b.tonight.get("to_ir", ())}
    for pid in b.named:
        row = b.roster.get(pid)
        if row is None or row["slot"] == "IR" or pid in moving or b.status(pid) is None:
            continue
        fork = Fork(f"out:{pid}", f"Replace {row['name']} while he is out", {"gone": pid}, by=JEV, players=(pid,),
                    facts={"player": row["name"], "today": b.today.isoformat()}, yes=CLAUDE)
        fork.question = _noul(
            f"Going by his entry in `players`, will `calls.{fork.name}.player` miss a week or more from `today`?",
            "His status or the news rules him out for a week or longer, out indefinitely, or gives a return date at "
            "least a week away.",
            "He is available, day to day, questionable, resting, or misses only the next game or two; or nothing says "
            "how long he is out.")
        forks.append(fork)
    return forks


def _pickups(b: Board) -> list[Fork]:
    forks = []
    for p in b.automations.get("pickups", ()):
        add, drop = p.get("add"), p.get("drop")
        fork = Fork(f"pickup:{p['pickup_id']}", f"Cancel the pickup of {_name(add)} for {_name(drop)}",
                    {"cancel": p["pickup_id"]}, pick=HOLD, why="no news on either player")
        if b.stirred(add) or b.stirred(drop):
            fork.by, fork.pick, fork.why = JEV, None, "news on one of them"
            fork.players = tuple(i for i in (_id(add), _id(drop)) if i is not None)
            fork.facts = {"add": _name(add), "drop": _name(drop) if drop else None, "on": p.get("date"),
                          "today": b.today.isoformat()}
            fork.question = _noul(
                f"`calls.{fork.name}` is a planned pickup: on that day `add` joins the roster and `drop` leaves it. "
                "Does what `players` says about their health and roles now make it a mistake?",
                "The player being added is out or likely to miss games, or has lost his role; or the player being "
                "dropped is about to be worth clearly more than he was.",
                "Nothing said about either changes who is worth more: a routine status, a recap, a minor note.")
        forks.append(fork)
    return forks


def _lanes(b: Board) -> list[Fork]:
    forks = []
    for lane in b.automations.get("lanes", ()):
        if lane.get("status") != "active":
            continue
        holder = lane.get("spot_holder")
        fork = Fork(f"lane:{lane['lane_id']}", f"Step in on the lane streaming {_name(holder)}'s spot",
                    {"lane": lane["lane_id"]}, pick=HOLD, why="its plan stands and nothing is new on its player")
        if holder is not None and b.stirred(holder):
            fork.by, fork.pick, fork.why = JEV, None, "news on its player"
            fork.players = tuple(i for i in (_id(holder),) if i is not None)
            fork.facts = {"player": _name(holder), "next_decision": lane.get("next_decision_et"), "plan": lane.get("plan")}
            fork.question = _noul(
                f"`calls.{fork.name}.player` holds a roster spot that is streamed by the `plan`, which looks again at "
                "`next_decision`. Going by his entry in `players`, does the plan need changing before then?",
                "He is out for games the plan counts on, or the news makes him clearly too good to stream away.",
                "He plays as planned, misses no game the plan counts on, or the next decision comes in time.")
        forks.append(fork)
    return forks


def _holds(b: Board) -> list[Fork]:
    forks = []
    for h in b.automations.get("holds", ()):
        player = h.get("player")
        fork = Fork(f"hold:{h['hold_id']}", f"Clear the {h['kind']} on {_name(player)}", {"clear": h["hold_id"]})
        if h["kind"] in ("keep", "pin") and b.roster and _id(player) not in b.roster:
            fork.pick, fork.why = CHANGE, "he is no longer on the roster"
        else:
            fork.by, fork.players = JEV, tuple(i for i in (_id(player),) if i is not None)
            fork.yes, fork.no = HOLD, CHANGE
            fork.facts = {"player": _name(player), "kind": h["kind"], "reason": b.nameless(h.get("reason")),
                          "set": h.get("set"), "until": h.get("until"), "today": b.today.isoformat()}
            fork.question = _noul(
                f"`calls.{fork.name}` is a hold on a player: keep (don't drop him), block (don't add him), pin (leave "
                "him in his lineup slot) or override (count him for part of his value). Is its `reason` still true?",
                "Nothing in `players` or `matchup` contradicts the reason, or nothing speaks to it.",
                "The reason has run out: what it waited for has happened, or the player's status or role has changed.")
        forks.append(fork)
    return forks


@dataclass(frozen=True)
class _Pickup:
    row: Mapping[str, Any]
    add: float
    drop: float

    @property
    def edge(self) -> float:
        return (self.add - self.drop) / self.drop if self.drop > 0 else 1.0

    @property
    def gain(self) -> float:
        return float(self.row["gain"])


def _adds(b: Board) -> Optional[Fork]:
    """The one add worth making now, if there is one: the check-in's biggest question."""
    fork = Fork("add", "Add a free agent", pick=HOLD)
    if b.data.get("pickups") is None:
        return None                    # no matchup, or not read (`unread` says so)
    you = b.automations.get("you") or {}
    adds = b.data.get("adds") or {}
    if adds.get("left") == 0 or adds.get("season_left") == 0:
        fork.why = "no adds left"
        return fork
    if you.get("adds_per_day") is not None and (you.get("adds_today") or 0) >= you["adds_per_day"]:
        fork.why = "today's adds are used"
        return fork
    planned = {i for p in b.automations.get("pickups", ()) for i in (_id(p.get("add")), _id(p.get("drop")))}
    found, rows, unpriced = [], _rows(b.data["pickups"]), False
    for row in rows:
        add, drop = row["player_id"], _id(row["drop"])
        price, given = b.season(add), 0.0 if row["drop"] is None else b.season(drop)
        if add in planned or (drop is not None and drop in planned):
            continue
        if "pinned" in (b.roster.get(drop) or {}).get("flags", ()):
            continue
        if price is None or given is None:
            unpriced = True
        else:
            found.append(_Pickup(row, price, given))
    if rows and not found:
        if unpriced:
            fork.pick, fork.why = CLAUDE, "no season prices to weigh them by"
        else:
            fork.why = "everyone worth adding is in a plan already, or would cost a pinned player"
        return fork
    better = [p for p in found if p.edge >= ADD_MADE]
    level = [p for p in found if ADD_LEVEL <= p.edge < ADD_MADE and p.gain >= LEVEL_GAIN]
    rentals = [p for p in found if p.edge < ADD_LEVEL and p.gain >= RENTAL_GAIN]
    if better:
        best = max(better, key=lambda p: p.add - p.drop if b.decided else p.gain)
        fork.pick, by = CHANGE, "season price" if b.decided else "the week's gain"
        fork.why = f"worth {best.add} a game against {best.drop}, picked by {by}"
    elif level or (rentals and not b.decided):
        best = max(level or rentals, key=lambda p: p.gain)
        fork.why = f"worth {best.add} a game against {best.drop}, +{best.gain} this week"
    else:
        fork.why = "no free agent is worth more than the player he would replace"
        return fork
    add_name, drop_name = best.row["name"], _name(best.row["drop"])
    fork.asks = f"Add {add_name}" + (f", drop {drop_name}" if best.row["drop"] else "")
    fork.move = {"add": best.row["player_id"], **({"drop": _id(best.row["drop"])} if best.row["drop"] else {})}
    if not better and _by_games(b, fork, (best.row["player_id"], _id(best.row["drop"]))):
        fork.facts = {"add": add_name, "drop": drop_name, "add_season_price": best.add, "drop_season_price": best.drop,
                      "week_gain": best.gain, "adds_left": adds.get("left"), "matchup_ends": b.matchup.get("last_day")}
        fork.question = _noul(
            "`calls.add` weighs adding the free agent `add` for the rostered player `drop`. The season prices are what "
            "each should average from here on; `week_gain` is what the move adds to this week's matchup, whose score "
            "and win chance are in `matchup`. Going by both players' entries in `players`, should the move be made?",
            "The free agent's recent games are clearly better than the other player's, on real minutes; or the "
            "prices are level and the week's gain could decide a close matchup.",
            "The rostered player's recent games are as good or better, or he is only briefly out; or the free agent's "
            "form is one hot game or a role that is ending; or the gain is too small to spend an add on.")
    return fork


# The parts a fork can't do without: without one, someone has to look
NEEDED = ("week", "lineup", "pickups", "automations")


def forks(b: Board) -> list[Fork]:
    """Every call the board puts in front of a check-in. Those only Jev can settle have no pick yet."""
    found = [*_lineup(b), *_reserve(b), *_absences(b), *_pickups(b), *_lanes(b), *_holds(b)]
    add = _adds(b)
    if add is not None:
        found.append(add)
    missing = [part for part in NEEDED if part in b.unread]
    if missing:
        found.append(Fork("unread", "Read what the board is missing", pick=CLAUDE, why=", ".join(missing)))
    return found


# ------------------------------- what is new ------------------------------- #


def _asked(view: Mapping[str, Any]) -> str:
    """What a pick puts to Claude, the same however it was reached: a price or a probability that moves a
    little is no new question."""
    return json.dumps([view["key"], view["move"]], sort_keys=True)


def looked_at(views: Iterable[Mapping[str, Any]]) -> set[str]:
    """What the picks of a check-in that Claude ran put in front of it."""
    return {_asked(view) for view in views if view["pick"] != HOLD}


def new_to_decide(found: Iterable[Fork], seen: Collection[str], news: Collection[int]) -> list[Fork]:
    """The picks that ask for a move, or for Claude, and that Claude hasn't had in front of it (`seen`), or not
    with what has come in since about one of its players (`news`). One that names no move (its candidates have no
    price) is always new: nothing says that it is the one Claude had."""
    return [f for f in found if f.pick != HOLD and (not f.move or _asked(f.view()) not in seen or f.about & set(news))]


# ------------------------------- Jev ------------------------------- #


def _player(b: Board, pid: int) -> dict[str, Any]:
    """A player as Jev reads him: a few plain fields, points and minutes only."""
    row, card = b.roster.get(pid) or {}, b.cards.get(pid) or {}
    lines = [dict(zip(b.data["players"]["line_columns"], line)) for line in card.get("lines", ())]
    games = [dict(zip(b.data["players"].get("game_columns", ()), game)) for game in card.get("games", ())]
    news = card.get("news") or {}
    name = card.get("name") or row.get("name")
    out = {
        "season_price": b.season(pid), "expected_tonight": b.expected(pid), "status": b.status(pid),
        "averages": {line["line"]: {k: line[k] for k in ("games", "min", "fpts")} for line in lines
                     if line["line"] in LINES},
        "latest_games": [{k: game[k] for k in ("date", "min", "fpts")} for game in games],
        "projection_note": card.get("projection_note"),
        "news": {k: news[k] for k in ("published_at", "headline", "body") if k in news} or None,
        "headlines": b.headlines({"name": name}),
    }
    return {k: v for k, v in out.items() if v not in (None, [], {})}


def _matchup(b: Board) -> dict[str, Any]:
    """The score and what is left of it, without the teams' names: Jev has no use for them."""
    sides = {side: {k: b.matchup[side].get(k) for k in ("score", "projected")}
             for side in ("you", "opponent") if side in b.matchup}
    return {**sides, **{k: b.matchup[k] for k in ("win_chance", "starts_left", "last_day") if k in b.matchup}}


def request_of(b: Board, asked: Iterable[Fork]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The one request for every fork that waits on Jev: the state it reads, and the questions."""
    waiting = [f for f in asked if f.pick is None]
    wanted = list(dict.fromkeys(pid for f in waiting for pid in f.players))
    names = {pid: str((b.cards.get(pid) or b.roster.get(pid) or {}).get("name")) for pid in wanted}
    state = {"matchup": _matchup(b), "players": {names[pid]: _player(b, pid) for pid in wanted},
             "calls": {f.name: {k: v for k, v in f.facts.items() if v is not None} for f in waiting}}
    return state, {f.name: f.question for f in waiting}


def _chance(answer: Any) -> Optional[float]:
    """The probability of a yes; None for a refusal or an answer in another shape (the API is in alpha)."""
    noul = answer.get("noul") if isinstance(answer, Mapping) and answer.get("type") == "noul" else None
    if isinstance(noul, bool) or not isinstance(noul, (int, float)) or not 0 <= noul <= 1:
        return None
    return float(noul)


def settle(asked: Iterable[Fork], answers: Mapping[str, Any]) -> None:
    """Give each waiting fork its pick: Jev's when it is sure enough, else Claude's to make."""
    for fork in asked:
        if fork.pick is not None:
            continue
        fork.chance = _chance(answers.get(fork.name))
        if fork.chance is None:
            fork.pick = CLAUDE
        else:
            fork.pick = fork.yes if fork.chance >= YES else fork.no if fork.chance <= NO else CLAUDE


# ------------------------------- beside Claude ------------------------------- #


def calls_of(rows: Iterable[tuple[Any, Any]], today: date) -> list[dict[str, Any]]:
    """What a check-in changed, from its decisions with their proposals: each change as the ids it moves,
    in a fork's words. `other` names what no fork asks about: a new hold, a new lane, another day's lineup."""
    out = []
    for decision, chip in rows:
        if decision.call != CHANGE:
            continue
        call: dict[str, Any] = {"decision_id": decision.id, "area": decision.area}
        action = (chip.action or {}) if chip is not None else {}
        if chip is None:
            call["other"] = [f"{decision.area} without a move"]
        elif chip.kind in ("transaction", "scheduled"):
            call |= {"add": chip.add_nba_id, "drop": chip.drop_nba_id}
        elif chip.kind == "lineup" and chip.nba_date == today:
            moves = chip.moves or []
            call |= {"start": [m["nba_player_id"] for m in moves if m["role"] == "start"],
                     "sit": [m["nba_player_id"] for m in moves if m["role"] == "bench"],
                     "ir": [m["nba_player_id"] for m in moves if m["to_slot"] == "IR"]}
        elif chip.kind == "lineup":
            call["other"] = [f"lineup on {chip.nba_date.isoformat()}"]
        elif chip.kind == "cancel_pickup":
            call["cancel"] = action.get("pickup_id")
        elif chip.kind == "lane" and action.get("lane_id") is not None:
            call["lane"] = action["lane_id"]
        elif chip.kind == "lane":
            call["other"] = ["start a lane"]
        else:
            call |= {"clear": [c["hold_id"] for c in action.get("clear") or []],
                     "other": [f"{h['kind']} {h['player']['nba_player_id']}" for h in action.get("holds") or []]}
        out.append({k: v for k, v in call.items() if v not in (None, [])})
    return out


def _ids(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [] if value is None else [value]


def _all(calls: Iterable[Mapping[str, Any]], key: str) -> set[Any]:
    return {i for call in calls for i in _ids(call.get(key))}


def _made(fork: Fork, calls: Sequence[Mapping[str, Any]]) -> Optional[bool]:
    """Whether the check-in made the fork's move; None for a fork without one. An add or a swap is its pair:
    whom to give up is half the call. Where the graph adds nobody, any add at all is the other answer. A
    player is replaced once he is dropped or on IR."""
    if fork.key == "add":
        added = [(c["add"], c.get("drop")) for c in calls if "add" in c]
        return bool(added) if fork.pick == HOLD else (fork.move.get("add"), fork.move.get("drop")) in added
    if "gone" in fork.move:
        return fork.move["gone"] in _all(calls, "drop") | _all(calls, "ir")
    if not fork.move:
        return None
    return all(set(_ids(ids)) <= _all(calls, key) for key, ids in fork.move.items())


def compare(found: Sequence[Fork], calls: Sequence[Mapping[str, Any]],
            b: Board) -> tuple[dict[str, str], list[str]]:
    """Each fork's pick against what the check-in did (`same`, `differs`, or `asked` where the graph would
    have asked Claude), and what the check-in changed that no fork is about."""
    results = {}
    for fork in found:
        made = _made(fork, calls)
        if fork.pick == CLAUDE:
            results[fork.key] = ASKED
        elif made is not None:
            results[fork.key] = SAME if made == (fork.pick == CHANGE) else DIFFERS
    covered = {i for f in found for k in ("start", "sit") for i in _all([f.move], k)}
    covered |= {m.get("player_id") for m in b.tonight.get("fill", ())}       # auto-lineup's, whoever sends it
    missed = [f"{key} {i}" for key in ("start", "sit") for i in sorted(_all(calls, key) - covered)]
    moves = [f.move for f in found]
    for key, about in (("ir", _all(moves, "ir") | _all(moves, "gone")),
                       *((key, _all(moves, key)) for key in ("cancel", "clear", "lane"))):
        missed += [f"{key} {i}" for i in sorted(_all(calls, key) - about)]
    if not any(f.key == "add" for f in found):
        missed += [f"add {i}" for i in sorted(_all(calls, "add"))]
    missed += [f"drop {i}" for i in sorted(_all([c for c in calls if "add" not in c], "drop") - _all(moves, "gone"))]
    return results, missed + sorted(_all(calls, "other"))
