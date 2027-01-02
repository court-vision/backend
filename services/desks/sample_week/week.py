"""
The sample week after what the visitor has sent (`after`), as the facts a real team's week is read
into: ESPN's boards, the matchup and tonight's box scores (`facts`), the pickups, the stream lanes and
the protected players. Every player, score and schedule is made up (`data.json`).

A send is refused where a real one would be, with the same error, so the browser says the same thing.
"""
from __future__ import annotations

import json
import math
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from typestry import features

from cv_core.errors import NotFoundError
from cv_core.nba_calendar import EASTERN
from schemas.breakout import BreakoutCandidateResp
from schemas.common import FantasyProvider
from schemas.lineup_editor import AcquisitionState, LineupPlayer, LineupState
from schemas.matchup import PastWeek
from schemas.sample_week import (
    SampleWeekData,
    Sent,
    SentCancel,
    SentLane,
    SentLaneStop,
    SentLaneUpdate,
    SentLineup,
    SentLineups,
    SentPickup,
    SentProtect,
    SentRoster,
)
from schemas.scheduled_pickup import ScheduledPickup, ScheduledPickupPlayer
from schemas.stream_lane import StreamLane, StreamLaneEvent, StreamLanePlan
from schemas.streamer import StreamerPlayerResp
from schemas.teams import ScheduleGame
from services.moves import roster_protection
from services.moves.daily_actions_service import has_open_seat
from services.moves.lineup_editor_service import RosterMoveInvalid, planner_players, slot_counts_of
from services.leagues.lineup_planner import BENCH_SLOT_ID, IR_SLOT_ID, OUT_STATUSES, Move, validate_moves
from services.leagues.lineup_read_service import slot_rows
from services.leagues.providers.vocab import SLOT_IDS, slot_name
from services.moves.roster_transaction_service import RosterTransactionInvalid
from services.moves.scheduled_pickup_service import AttemptWindow, ScheduledPickupDuplicate, attempt_window
from services.moves.stream_lane_service import (
    MAX_LANES,
    StreamLaneEnded,
    StreamLaneExists,
    StreamLaneInvalid,
    StreamLaneLimit,
)

DATA: dict[str, Any] = json.loads(Path(__file__).with_name("data.json").read_text(encoding="utf-8"))

DATES = [date.fromisoformat(DATA["start"]) + timedelta(days=i) for i in range(len(DATA["slate"]))]
TODAY = 1
NOW = EASTERN.localize(datetime.fromisoformat(DATA["now"]))
SLOT_COUNTS = {"0": 1, "1": 1, "2": 1, "3": 1, "4": 1, "5": 1, "6": 1, "11": 3, "12": 3, "13": 1}
# A matchup's adds as most ESPN leagues set them: one for each of its days with games, usable on any day.
ADDS_USED = 2
SEASON_ADDS_USED = 9
# How a player listed day to day is priced for his next game.
DAY_TO_DAY_SHARE = 0.55
OUT_VERDICT = {"verdict": "out", "decided_by": "nba_report", "reason": "Left Knee; Soreness"}

Player = Mapping[str, Any]


def period_of(day: int) -> int:
    return DATA["first_scoring_period"] + day


def game_on(team: str, day: int) -> Optional[tuple[str, str]]:
    """Who `team` plays that day ("vs LAL", "@ BOS") and its tip ("19:30"), if it plays."""
    for away, home, tip in DATA["slate"][day]:
        if team == away:
            return f"@ {home}", tip
        if team == home:
            return f"vs {away}", tip
    return None


def first_tip(on: date) -> Optional[time]:
    if on not in DATES:
        return None
    return time.fromisoformat(min(tip for _, _, tip in DATA["slate"][DATES.index(on)]))


def window_for(day: int) -> AttemptWindow:
    return attempt_window(DATES[day], first_tip=first_tip)


def _half_up(value: float) -> int:
    return math.floor(value + 0.5)


def _r1(value: float) -> float:
    return _half_up(value * 10) / 10


def _sits_out(slot: int) -> bool:
    return slot in (BENCH_SLOT_ID, IR_SLOT_ID)


def _is_out(p: Player) -> bool:
    return p.get("injury") in OUT_STATUSES


# ------------------------------- the free agents ------------------------------- #


@lru_cache(maxsize=1)
def free_agents() -> tuple[StreamerPlayerResp, ...]:
    """Everyone the sample league has left, as the week's search gives them."""
    out = []
    for f in DATA["free_agents"]:
        days = [d for d in range(TODAY, len(DATES)) if game_on(f["team"], d)]
        live = [_r1(f["season"] * (DAY_TO_DAY_SHARE if f.get("injury") and i == 0 else 1)) for i in range(len(days))]
        b2b = sum(1 for a, b in zip(days, days[1:]) if b == a + 1)
        out.append(StreamerPlayerResp(
            player_id=f["id"], nba_player_id=f["nba_id"], name=f["name"], team=f["team"],
            valid_positions=f["positions"], avg_points_last_n=f["avg"], avg_points_season=f["season"],
            avg_source="rolling", games_remaining=len(days), has_b2b=b2b > 0, b2b_game_count=b2b, game_days=days,
            live_day=live[0] if days and days[0] == TODAY else None, live_week=round(sum(live), 2), live_values=live,
            streamer_score=f["score"], injured=bool(f.get("injury")), injury_status=f.get("injury"),
            acquisition_status="waivers" if f.get("waivers_until") else "free_agent",
            waivers_until=f.get("waivers_until"),
        ))
    return tuple(out)


def _signed(f: Mapping[str, Any]) -> dict[str, Any]:
    """A free agent as a roster player, on the bench."""
    return {"id": f["id"], "nba_id": f["nba_id"], "name": f["name"], "team": f["team"], "slot": BENCH_SLOT_ID,
            "eligible": [SLOT_IDS[p] for p in f["positions"]], "avg": f["season"], "injury": f.get("injury")}


# ------------------------------- the week after the sends ------------------------------- #


@dataclass(frozen=True)
class State:
    """The sample after what was sent. The night's first game has tipped, so an add or a drop counts from
    tomorrow (services/moves/roster_transaction_service.py): `roster` is tomorrow's, and tonight's plays on."""
    roster: tuple[Player, ...] = tuple(DATA["roster"])
    # each day's own lineup, where one was sent: player id -> slot id
    lineups: Mapping[int, Mapping[int, int]] = field(default_factory=dict)
    adds: int = 0
    version: int = 1
    pickups: tuple[ScheduledPickup, ...] = ()
    lanes: tuple[StreamLane, ...] = ()
    ended: tuple[StreamLane, ...] = ()          # newest first
    protected: frozenset[int] = frozenset()

    def on(self, day: int) -> tuple[Player, ...]:
        """The roster that day."""
        return tuple(DATA["roster"]) if day <= TODAY else self.roster

    def seats(self, day: int) -> dict[int, int]:
        """Who sits where that day, ESPN's way: the last lineup sent for that day or one before it."""
        out = {p["id"]: p["slot"] for p in self.on(day)}
        for d in sorted(d for d in self.lineups if d <= day):
            out.update({pid: slot for pid, slot in self.lineups[d].items() if pid in out})
        return out

    def free_agents(self) -> list[StreamerPlayerResp]:
        held = {p["id"] for p in self.roster}
        return [f for f in free_agents() if f.player_id not in held]


def board(state: State, day: int) -> LineupState:
    """ESPN's board for today or a later day."""
    seats = state.seats(day)
    players = []
    for p in state.on(day):
        game, out = game_on(p["team"], day), _is_out(p)
        started = day == TODAY and "tonight" in p
        eligible = [*p["eligible"], BENCH_SLOT_ID, *([IR_SLOT_ID] if out else [])]
        players.append(LineupPlayer(
            player_id=p["id"], nba_player_id=p["nba_id"], name=p["name"], team=p["team"],
            lineup_slot_id=seats[p["id"]], lineup_slot=slot_name(seats[p["id"]]),
            eligible_slot_ids=eligible, eligible_slots=[slot_name(s) for s in eligible],
            injured=out, injury_status=p.get("injury"), has_game_today=game is not None,
            opponent=game and game[0], game_time_et=game and game[1], game_started=started, locked=started,
            playable=game is not None and not out, avg_points=p["avg"], value_source="engine",
            live_season=p.get("season", p["avg"]), live_night=p["avg"] if game and not out else None,
        ))
    tip = first_tip(DATES[day])
    return LineupState(
        provider=FantasyProvider.ESPN, team_name=DATA["you"], espn_team_id=1, nba_date=DATES[day].isoformat(),
        scoring_period_id=period_of(day), scoring_period_source="provider",
        current_scoring_period_id=period_of(TODAY), final_scoring_period_id=167,
        first_game_time_et=tip.strftime("%H:%M") if tip else None, slot_counts=SLOT_COUNTS,
        slots=slot_rows({int(k): n for k, n in SLOT_COUNTS.items()}), lock_type="INDIVIDUAL_GAME", players=players,
        can_write=True, roster_version=f"sample-{state.version}-{day}",
        fetched_at=NOW.astimezone(timezone.utc).isoformat(),
        acquisitions=AcquisitionState(
            per="game_day", limit=len(DATES), per_game_day=1, game_days=len(DATES),
            matchup_period_id=DATA["matchup_period"], matchup_start=DATES[0], matchup_end=DATES[-1],
            matchup_used=ADDS_USED + state.adds, season_used=SEASON_ADDS_USED + state.adds, waiver_hours=24),
    )


def _name(state: State, player_id: int) -> str:
    known = [*state.roster, *DATA["free_agents"]]
    return next((p["name"] for p in known if p["id"] == player_id), str(player_id))


def _refused(reason: str, message: str) -> RosterTransactionInvalid:
    return RosterTransactionInvalid(message=message, data={"reason": reason})


def _free_agent(state: State, player_id: int) -> Mapping[str, Any]:
    if any(p["id"] == player_id for p in state.roster):
        raise _refused("add_already_on_roster", f"{_name(state, player_id)} is already on the roster")
    found = next((f for f in DATA["free_agents"] if f["id"] == player_id), None)
    if found is None:
        raise _refused("add_not_found", "That player isn't a free agent in the sample league")
    return found


def _rostered(state: State, player_id: int) -> Player:
    found = next((p for p in state.roster if p["id"] == player_id), None)
    if found is None:
        raise _refused("drop_not_on_roster", "That player isn't on the roster")
    return found


def _dropped(state: State, player_id: int) -> Player:
    """A roster player on his way out; a protected one stays."""
    found = _rostered(state, player_id)
    if player_id in state.protected:
        raise _refused(roster_protection.DROP_PROTECTED, roster_protection.refusal_words(found["name"]))
    return found


def _lineup(state: State, sent: SentLineup) -> State:
    if sent.day < TODAY:
        raise _refused("past_day", "That day has been played")
    on = board(state, sent.day)
    seats = state.seats(sent.day)
    moves = [Move(pid, seats.get(pid, BENCH_SLOT_ID), slot) for pid, slot in sent.moves]
    errors = validate_moves(planner_players(on), slot_counts_of(on), moves)
    if errors:
        raise RosterMoveInvalid(data={"errors": [{"player_id": e.player_id, "code": e.code, "message": e.message}
                                                 for e in errors]})
    seats.update({m.player_id: m.to_slot_id for m in moves})
    return replace(state, lineups={**state.lineups, sent.day: seats}, version=state.version + 1)


def _lineups(state: State, sent: SentLineups) -> State:
    for one in sent.days:
        seats = state.seats(one.day)
        if moves := [(pid, slot) for pid, slot in one.lineup if seats.get(pid) != slot]:
            state = _lineup(state, SentLineup(do="lineup", day=one.day, moves=moves))
    return state


def _transact(state: State, sent: SentRoster) -> State:
    if sent.drop is not None:
        _dropped(state, sent.drop)
    left = replace(state, roster=tuple(p for p in state.roster if p["id"] != sent.drop), version=state.version + 1)
    if sent.add is None:
        return left
    add = _free_agent(state, sent.add)
    if until := add.get("waivers_until"):
        raise _refused("add_on_waivers", f"{add['name']} is on waivers until {until} — place the claim on ESPN")
    if not has_open_seat(board(left, TODAY + 1)):
        raise _refused("roster_full", "Your roster is full: pick someone to drop")
    return replace(left, roster=(*left.roster, _signed(add)), adds=state.adds + 1)


def _pickup_player(p: Mapping[str, Any]) -> ScheduledPickupPlayer:
    return ScheduledPickupPlayer(player_id=p["id"], name=p["name"], team=p["team"], nba_player_id=p["nba_id"])


def _pickup(state: State, sent: SentPickup, number: int) -> State:
    add = _free_agent(state, sent.add)
    if any(p.add.player_id == sent.add for p in state.pickups):
        raise ScheduledPickupDuplicate(message=f"A pickup of {add['name']} is already scheduled")
    if sent.day <= TODAY:
        raise _refused("not_future", "A pickup is scheduled for a later day")
    drop = _dropped(state, sent.drop) if sent.drop is not None else None
    window = window_for(sent.day)
    made = ScheduledPickup(
        id=number, team_id=0, scoring_period_id=period_of(sent.day), nba_date=DATES[sent.day], status="pending",
        add=_pickup_player(add), drop=_pickup_player(drop) if drop else None, not_before_at=window.not_before_at,
        deadline_at=window.deadline_at, created_at=NOW, start_over_idle=sent.start_over_idle,
        claim_on_waivers=sent.claim_on_waivers)
    return replace(state, pickups=tuple(sorted((*state.pickups, made), key=lambda p: (p.nba_date, p.id))))


def _cancel(state: State, sent: SentCancel) -> State:
    if all(p.id != sent.id for p in state.pickups):
        raise NotFoundError("SCHEDULED_PICKUP_NOT_FOUND", "Scheduled pickup not found")
    return replace(state, pickups=tuple(p for p in state.pickups if p.id != sent.id))


def lane_spot(state: State, player_id: int) -> int:
    """The player whose spot a new lane would stream; raises where a real one couldn't. A lane starts
    tomorrow, on tomorrow's roster."""
    if any(o.holder.player_id == player_id for o in state.lanes):
        raise StreamLaneExists()
    if len(state.lanes) >= MAX_LANES:
        raise StreamLaneLimit()
    if state.seats(TODAY + 1).get(player_id, IR_SLOT_ID) == IR_SLOT_ID or player_id in state.protected \
            or any(p.drop and p.drop.player_id == player_id for p in state.pickups):
        raise StreamLaneInvalid()
    return player_id


def _start_lane(state: State, sent: SentLane, number: int) -> State:
    plan = StreamLanePlan.model_validate(sent.plan)
    lane_spot(state, plan.holder.player_id)
    others = {o.lane_id: o.projection for o in plan.others}
    lane = StreamLane(
        id=number, team_id=0, status="active", notify=sent.notify, holder=plan.holder, original=plan.holder,
        start_period=plan.start_period, end_period=plan.end_period, end_date=plan.end_date,
        next_period=plan.start_period, next_decision_at=plan.first_decision_at, projection=plan.projection,
        events=[StreamLaneEvent(id=number, scoring_period_id=plan.start_period, action="started", created_at=NOW)],
        created_at=NOW)
    # the open lanes planned with it now follow the plan they share
    planned = [o.model_copy(update={"projection": others[o.id]}) if o.id in others else o for o in state.lanes]
    return replace(state, lanes=(*planned, lane))


def _lane(state: State, lane_id: int) -> StreamLane:
    found = next((o for o in state.lanes if o.id == lane_id), None)
    if found is None:
        raise StreamLaneEnded()
    return found


def _update_lane(state: State, sent: SentLaneUpdate) -> State:
    lane = _lane(state, sent.id)
    changes: dict[str, Any] = {}
    if sent.notify is not None:
        changes["notify"] = sent.notify
    if sent.status is not None and sent.status != lane.status:
        paused = sent.status == "paused"
        at = None if paused or lane.next_period is None else window_for(lane.next_period - period_of(0)).not_before_at
        changes.update(status=sent.status, next_decision_at=at, reason="paused_by_user" if paused else None)
    return replace(state, lanes=tuple(o.model_copy(update=changes) if o.id == lane.id else o for o in state.lanes))


def _end_lanes(state: State, ending: Sequence[StreamLane], reason: str) -> State:
    gone = {o.id for o in ending}
    done = [o.model_copy(update={"status": "ended", "reason": reason, "next_period": None, "next_decision_at": None,
                                 "ended_at": NOW}) for o in ending]
    return replace(state, lanes=tuple(o for o in state.lanes if o.id not in gone), ended=(*done, *state.ended))


def _protect(state: State, sent: SentProtect) -> State:
    if sent.do == "unprotect":
        return replace(state, protected=state.protected - {sent.player})
    _rostered(state, sent.player)
    # what would drop him goes, as the server does it (services/moves/roster_protection.py)
    kept = replace(state, protected=state.protected | {sent.player},
                   pickups=tuple(p for p in state.pickups if p.drop is None or p.drop.player_id != sent.player))
    return _end_lanes(kept, [o for o in kept.lanes if o.holder.player_id == sent.player], "stopped_for_protected")


_MAKE: dict[type, Callable[[State, Any, int], State]] = {
    SentLineup: lambda state, sent, _: _lineup(state, sent),
    SentLineups: lambda state, sent, _: _lineups(state, sent),
    SentRoster: lambda state, sent, _: _transact(state, sent),
    SentPickup: _pickup,
    SentCancel: lambda state, sent, _: _cancel(state, sent),
    SentLane: _start_lane,
    SentLaneUpdate: lambda state, sent, _: _update_lane(state, sent),
    SentLaneStop: lambda state, sent, _: _end_lanes(state, [_lane(state, sent.id)], "stopped"),
    SentProtect: lambda state, sent, _: _protect(state, sent),
}


def after(sent: Sequence[Sent]) -> State:
    """The sample once each of `sent` is made, in order. Raises the error a real send would get."""
    state = State()
    for number, one in enumerate(sent, start=1):
        state = _MAKE[type(one)](state, one, number)
    return state


# ------------------------------- the facts ------------------------------- #


def _box(fpts: float, played: float = 1.0) -> dict[str, int]:
    """A plausible box score for `fpts`: shares of the total, rounded. `played`: how much of the game."""
    pts = _half_up(fpts * 0.52)
    fga = max(1, _half_up(pts / 2.15))
    fta = _half_up(pts * 0.22)
    return {"min": _half_up(34 * played), "pts": pts, "reb": _half_up(fpts * 0.21), "ast": _half_up(fpts * 0.12),
            "stl": _half_up(fpts / 30), "blk": _half_up(fpts / 38), "tov": _half_up(fpts / 22),
            "fgm": _half_up(fga * 0.49), "fga": fga, "ftm": _half_up(fta * 0.8), "fta": fta,
            "fg3m": _half_up(pts * 0.09), "fg3a": _half_up(pts * 0.24)}


def _position(p: Player) -> str:
    return slot_name(p["eligible"][0]) if p.get("eligible") else "UT"


def _left(tonight: Mapping[str, Any]) -> float:
    """How much of a game in progress is still to play."""
    minutes, seconds = tonight["clock"].split(":")
    return ((4 - tonight["period"]) * 12 + int(minutes) + int(seconds) / 60) / 48


def _tonight(p: Player) -> Optional[dict[str, Any]]:
    """His live row, as `/matchups/live` carries it."""
    t = p.get("tonight")
    if t is None:
        return None
    live = t["status"] == "live"
    box = _box(t["fpts"], 1 - _left(t) if live else 1.0)
    return {"nba_player_id": p["nba_id"], "live_fpts": t["fpts"], **{f"live_{k}": v for k, v in box.items()},
            "game_status": 2 if live else 3, "period": t["period"] if live else 4,
            "game_clock": t["clock"] if live else None, "on_court": live and t.get("on_court", False)}


def _live_side(name: str, players: Sequence[Player], seats: Mapping[int, int], before: float) -> dict[str, Any]:
    counted = sum(p["tonight"]["fpts"] for p in players if "tonight" in p and not _sits_out(seats[p["id"]]))
    return {"team_name": name, "current_score": _r1(before + counted), "roster": [
        {"player_id": p["id"], "nba_player_id": p["nba_id"], "name": p["name"], "team": p["team"],
         "position": _position(p), "lineup_slot": slot_name(seats[p["id"]]), "avg_points": p["avg"],
         "injury_status": p.get("injury"), "live": _tonight(p)} for p in players]}


def _played_side(name: str, played: Sequence[tuple[Player, int, Optional[float]]], *, minutes: Optional[int] = None
                 ) -> dict[str, Any]:
    """A finished day's lineup as it was stored: each player, his slot, and his points if he had a game."""
    rows = []
    for p, slot, fpts in played:
        box = _box(fpts) if fpts is not None else {}
        if box and minutes is not None:
            box["min"] = minutes
        rows.append({"player_id": p["id"], "nba_player_id": p["nba_id"], "name": p["name"], "team": p["team"],
                     "position": p.get("position") or _position(p), "had_game": fpts is not None,
                     "lineup_slot": slot_name(slot), "lineup_slot_id": slot, "fpts": fpts, **box})
    total = _r1(sum(fpts for _, slot, fpts in played if fpts is not None and not _sits_out(slot)))
    return {"team_name": name, "total_fpts": total, "roster": rows, "roster_source": "snapshot"}


def _coming_side(name: str, players: Sequence[Player], day: int) -> dict[str, Any]:
    rows = []
    for p in players:
        game = game_on(p["team"], day)
        rows.append({"player_id": p["id"], "nba_player_id": p["nba_id"], "name": p["name"], "team": p["team"],
                     "position": _position(p), "has_game": game is not None, "opponent": game and game[0],
                     "game_time_et": game and game[1], "injury_status": p.get("injury")})
    return {"team_name": name, "total_fpts": None, "roster": rows, "roster_source": "current"}


def _day(on: date, index: int, kind: str, you: dict[str, Any], opp: dict[str, Any]) -> dict[str, Any]:
    return {"date": on.isoformat(), "day_type": kind, "day_of_week": on.strftime("%a"), "day_index": index,
            "your_team": you, "opponent_team": opp}


@lru_cache(maxsize=1)
def _monday() -> dict[str, Any]:
    """Monday as it was stored: who has joined since wasn't there, who was cut since was, and a
    benched player's points didn't count."""
    as_it_was = DATA["monday"]
    mine = [(p, BENCH_SLOT_ID if p["id"] in as_it_was["bench"] else p["slot"], p.get("monday"))
            for p in DATA["roster"] if p["id"] not in as_it_was["joined_since"]]
    cut = as_it_was["cut_since"]
    return _day(DATES[0], 0, "past", _played_side(DATA["you"], [*mine, (cut, cut["slot"], cut["monday"])]),
                _played_side(DATA["opponent"], [(p, p["slot"], p.get("monday")) for p in DATA["opponents"]]))


def facts(state: State) -> dict[str, Any]:
    """The week as `services.desks.team_week.read_facts` reads a real team's (`Facts.body`)."""
    monday = _monday()
    you, opp = DATA["you"], DATA["opponent"]
    ahead = [_day(on, i, "today" if i == TODAY else "future", _coming_side(you, state.on(i), i),
                  _coming_side(opp, DATA["opponents"], i))
             for i, on in enumerate(DATES) if i >= TODAY]
    live = {
        "your_team": _live_side(you, state.on(TODAY), state.seats(TODAY), monday["your_team"]["total_fpts"]),
        "opponent_team": _live_side(opp, DATA["opponents"], {p["id"]: p["slot"] for p in DATA["opponents"]},
                                    monday["opponent_team"]["total_fpts"]),
        "game_date": DATES[TODAY].isoformat(), "scoring_format": "points", "category_comparison": None,
        "live_age_ms": None,
    }
    verdicts = [{**OUT_VERDICT, "nba_player_id": p["nba_id"], "game_date": DATES[d].isoformat()}
                for d in range(TODAY, len(DATES)) for p in state.on(d) if _is_out(p) and game_on(p["team"], d)]
    return {
        "week": {"matchup_period": DATA["matchup_period"], "days": [monday, *ahead]}, "live": live, "matchup": None,
        "boards": [board(state, d).model_dump(mode="json") if d >= TODAY else None for d in range(len(DATES))],
        "today_day": TODAY, "verdicts": verdicts,
    }


def history() -> list[features.ScoreSnapshot]:
    """The matchup's score each morning so far."""
    monday = _monday()
    scores = [(0.0, 0.0), (monday["your_team"]["total_fpts"], monday["opponent_team"]["total_fpts"])]
    return [{"day_of_matchup": i, "your_score": you, "opponent_score": opp,
             "your_categories": None, "opponent_categories": None} for i, (you, opp) in enumerate(scores)]


# ------------------------------- the games ------------------------------- #


def _score(team: str, on: date, played: float) -> int:
    """A made-up score, always the same for a team's night: about 115 a game, as much of it as is played."""
    return _half_up((102 + 26 * _unit(f"{team}:{on.isoformat()}:score")) * played)


def games(on: date) -> list[features.NbaGame]:
    """The night's games, their clocks the box scores' own."""
    if on not in DATES:
        return []
    day = DATES.index(on)
    tonight = {p["team"]: p["tonight"] for p in [*DATA["roster"], *DATA["opponents"]] if "tonight" in p}
    out: list[features.NbaGame] = []
    for away, home, tip in DATA["slate"][day]:
        t = (tonight.get(away) or tonight.get(home)) if day == TODAY else None
        final = day < TODAY or (t is not None and t["status"] == "final")
        live = t if t is not None and not final else None
        played = 1.0 if final else 1 - _left(live) if live else 0.0
        out.append({
            "game_id": None, "home_team": home, "away_team": away,
            "home_score": _score(home, on, played) if played else None,
            "away_score": _score(away, on, played) if played else None,
            "status": "final" if final else "in_progress" if live else "scheduled",
            "period": live["period"] if live else None, "game_clock": live["clock"] if live else None,
            "start_time_et": tip,
        })
    return out


# ------------------------------- the finished weeks ------------------------------- #


def _unit(key: str) -> float:
    """A number in [0, 1), always the same for a key (FNV-1a)."""
    h = 2166136261
    for c in key:
        h = ((h ^ ord(c)) * 16777619) & 0xFFFFFFFF
    return (h % 10007) / 10007


def _points_on(p: Player, on: str) -> Optional[float]:
    """His points on a finished week's day, or None with no game (about half the days)."""
    if _unit(f"{p['team']}:{on}") >= 0.52:
        return None
    return _half_up(p["avg"] * (0.55 + 0.9 * _unit(f"{p['id']}:{on}")) * 2) / 2


@lru_cache(maxsize=8)
def finished(period: int) -> Optional[dict[str, Any]]:
    """One of the season's finished weeks (`WeeklyMatchupData`), or None."""
    spec = next((w for w in DATA["past_weeks"] if w["matchup_period"] == period), None)
    if spec is None:
        return None
    start = date.fromisoformat(spec["start"])
    days = []
    for i in range(spec["days"]):
        on = start + timedelta(days=i)
        sides = [_played_side(name, [(p, p["slot"], _points_on(p, on.isoformat())) for p in roster], minutes=33)
                 for name, roster in ((DATA["you"], DATA["roster"]), (spec["opponent"], spec["roster"]))]
        days.append(_day(on, i, "past", *sides))
    you, opp = (_r1(sum(d[side]["total_fpts"] for d in days)) for side in ("your_team", "opponent_team"))
    return {"matchup_period": period, "days": days, "final": {
        "your_team_name": DATA["you"], "opponent_team_name": spec["opponent"], "your_score": you,
        "opponent_score": opp, "result": "win" if you > opp else "loss" if you < opp else "tie",
        "scoring_format": "points", "category_comparison": None, "score_source": "provider"}}


# ------------------------------- what never changes ------------------------------- #


def _schedule(team: str) -> list[ScheduleGame]:
    out = []
    for i, on in enumerate(DATES):
        game = game_on(team, i)
        if game is None:
            continue
        where, tip = game
        started = i == TODAY and time.fromisoformat(tip) < NOW.time()
        out.append(ScheduleGame(date=on.isoformat(), opponent=where.split(" ")[1], home=where.startswith("vs"),
                                back_to_back=False,
                                status="final" if i < TODAY else "in_progress" if started else "scheduled"))
    return out


@lru_cache(maxsize=1)
def about() -> SampleWeekData:
    teams = Counter(t for day in DATA["slate"] for game in day for t in game[:2])
    past = []
    for spec in sorted(DATA["past_weeks"], key=lambda w: w["matchup_period"]):
        week = finished(spec["matchup_period"])
        if week is None:
            continue
        days = week["days"]
        past.append(PastWeek(
            matchup_period=spec["matchup_period"], start_date=days[0]["date"], end_date=days[-1]["date"],
            opponent_team_name=spec["opponent"], days=len(days), stored_days=len(days) - spec["missing_days"],
            final=week["final"]))
    return SampleWeekData(team_name=DATA["you"], past_weeks=past, schedules={t: _schedule(t) for t in sorted(teams)},
                          breakouts=[BreakoutCandidateResp(**b) for b in DATA["breakouts"]])
