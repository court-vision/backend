"""
The football sample behind `/week?demo=nfl`: the Sunday afternoon of a made-up week 10 (the games are
the season's own), with games final, on and still to kick off.

It is a week to look at. Nothing is sent to a football league yet (services/leagues/providers/capabilities.py),
so the demo sends nothing either, and what a send would change isn't kept: these are the facts a real
team's week is read into (services/desks/team_week.py), and no more. Every line and price is made up
(`football.json`); the points are ESPN's standard scoring of the lines.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from cv_core.nba_calendar import EASTERN
from cv_core.sports import NFL
from schemas.common import FantasyProvider
from schemas.lineup_editor import LineupPlayer, LineupState
from services.leagues.lineup_planner import OUT_STATUSES
from services.leagues.lineup_read_service import slot_rows
from services.scoring.points import PointsScoring
from services.sports import FOOTBALL

DATA: dict[str, Any] = json.loads(Path(__file__).with_name("football.json").read_text(encoding="utf-8"))

NOW = EASTERN.localize(datetime.fromisoformat(DATA["now"]))
#: The lineup day the week is filed under, the Tuesday it opens on
DAY: date = NFL.calendar(DATA["season"]).day_of_scoring_period(DATA["week"])
SCORING = PointsScoring(NFL.default_weights, NFL, NFL.default_position_weights)
#: As ESPN sets a new league up
SLOT_COUNTS = {NFL.slot_ids[name]: n for name, n in
               {"QB": 1, "RB": 2, "WR": 2, "TE": 1, "FLEX": 1, "D/ST": 1, "K": 1, "BE": 7, "IR": 1}.items()}
ELIGIBLE = {"QB": ("QB", "OP"), "RB": ("RB", "RB/WR", "FLEX", "OP"), "WR": ("RB/WR", "WR", "WR/TE", "FLEX", "OP"),
            "TE": ("WR/TE", "TE", "FLEX", "OP"), "K": ("K",), "D/ST": ("D/ST",)}

Player = Mapping[str, Any]


def _games() -> dict[str, dict[str, Any]]:
    """Each team's game of the week: who it plays, when, and how it stands (1 to come, 2 on, 3 final)."""
    out: dict[str, dict[str, Any]] = {}
    for away, home, on, kickoff, stands in DATA["slate"]:
        final = stands == "final"
        period, clock = stands if stands and not final else (4 if final else None, None)
        game = {"game_date": on, "game_time_et": kickoff, "game_status": 3 if final else 2 if stands else 1,
                "period": period, "game_clock": clock}
        out[away] = {**game, "opponent": f"@ {home}"}
        out[home] = {**game, "opponent": f"vs {away}"}
    return out


GAMES = _games()


def _when(p: Player) -> dict[str, Any]:
    """Whom he plays, and when: nothing in his bye week."""
    game = GAMES.get(p["team"]) or {}
    return {k: game.get(k) for k in ("opponent", "game_time_et", "game_date")}


def _lineup_player(p: Player) -> LineupPlayer:
    game, out = GAMES.get(p["team"]) or {}, p.get("injury") in OUT_STATUSES
    eligible = [NFL.slot_ids[name] for name in (*ELIGIBLE[p["position"]], "BE", "IR")]
    started = game.get("game_status", 1) > 1
    playable = bool(game) and not out
    return LineupPlayer(
        player_id=p["id"], nba_player_id=p["id"], name=p["name"], team=p["team"], lineup_slot_id=p["slot"],
        lineup_slot=NFL.slot_names[p["slot"]], eligible_slot_ids=eligible,
        eligible_slots=[NFL.slot_names[s] for s in eligible], injured=out, injury_status=p.get("injury"),
        has_game_today=bool(game), **_when(p), game_started=started, locked=started, playable=playable,
        avg_points=p["avg"], value_source="engine", live_season=p["avg"], live_night=p["avg"] if playable else None)


def board() -> LineupState:
    """ESPN's board for the week: to look at, as every football league's is."""
    on, kickoff = min((g["game_date"], g["game_time_et"]) for g in GAMES.values())
    return LineupState(
        provider=FantasyProvider.ESPN, sport="nfl", team_name=DATA["you"], espn_team_id=1, nba_date=DAY.isoformat(),
        scoring_period_id=DATA["week"], scoring_period_source="provider", current_scoring_period_id=DATA["week"],
        final_scoring_period_id=17, first_game_time_et=kickoff, first_game_date=on,
        slot_counts={str(slot): n for slot, n in SLOT_COUNTS.items()}, slots=slot_rows(SLOT_COUNTS, NFL),
        lock_type="INDIVIDUAL_GAME", players=[_lineup_player(p) for p in DATA["roster"]], can_write=False,
        write_blocked_reason="sport_not_supported", roster_version="sample-football",
        fetched_at=NOW.astimezone(timezone.utc).isoformat())


def _points(p: Player) -> float:
    return round(SCORING.points(p.get("line") or {}, p["position"]), 2)


def _live(p: Player) -> Optional[dict[str, Any]]:
    """His live row, as `/matchups/live` carries it: none before his game."""
    game = GAMES.get(p["team"])
    if game is None or game["game_status"] == 1 or "line" not in p:
        return None
    return {"nba_player_id": p["id"], "live_fpts": _points(p), "stats": p["line"],
            **{k: game[k] for k in ("game_status", "period", "game_clock")}}


def _who(p: Player) -> dict[str, Any]:
    return {"player_id": p["id"], "nba_player_id": p["id"], "name": p["name"], "team": p["team"],
            "position": p["position"], "injury_status": p.get("injury")}


def _live_side(name: str, players: Sequence[Player]) -> dict[str, Any]:
    counted = sum(_points(p) for p in players if p["slot"] in NFL.active_slot_ids)
    return {"team_name": name, "current_score": round(counted, 2), "roster": [
        {**_who(p), **_when(p), "lineup_slot": NFL.slot_names[p["slot"]], "avg_points": p["avg"], "live": _live(p)}
        for p in players]}


def _coming_side(name: str, players: Sequence[Player]) -> dict[str, Any]:
    rows = [{**_who(p), **_when(p), "has_game": p["team"] in GAMES} for p in players]
    return {"team_name": name, "total_fpts": None, "roster": rows, "roster_source": "current"}


@lru_cache(maxsize=1)
def facts() -> dict[str, Any]:
    """The week as `services.desks.team_week.read_facts` reads a real team's (`Facts.body`)."""
    sides = {"your_team": (DATA["you"], DATA["roster"]), "opponent_team": (DATA["opponent"], DATA["opponents"])}
    day = {"date": DAY.isoformat(), "day_type": "today", "day_of_week": FOOTBALL.day_name(DAY), "day_index": 0,
           **{side: _coming_side(name, players) for side, (name, players) in sides.items()}}
    live = {"sport": "nfl", **{side: _live_side(name, players) for side, (name, players) in sides.items()},
            "game_date": DAY.isoformat(), "scoring_format": "points", "category_comparison": None, "live_age_ms": None}
    return {"week": {"sport": "nfl", "matchup_period": DATA["matchup_period"], "days": [day]}, "live": live, "matchup": None,
            "boards": [board().model_dump(mode="json")], "today_day": 0, "verdicts": []}
