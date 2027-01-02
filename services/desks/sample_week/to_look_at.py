"""
The samples behind `/week?demo=nfl` and `/week?demo=mlb`: a week of a made-up league in each sport that isn't
basketball, at a moment with games final, on and still to start. Football's is the Sunday afternoon of week 10,
baseball's a Wednesday on which two pairs of teams play twice.

They are weeks to look at. Nothing is sent to these leagues yet (services/leagues/providers/capabilities.py),
so the demo sends nothing either, and what a send would change isn't kept: these are the facts a real
team's week is read into (services/desks/team_week.py), and for baseball who is left in the league, whom a
move can be staged with. The games are the season's own, every line and price is made up (`football.json`,
`baseball.json`), and the points are ESPN's standard scoring of the lines.

A file's `slate` has the games of each lineup day by the date they are on, which in football isn't the day's own.
One of today's says how it stands: nothing before it starts, "final", "on", or its period and clock. A player's
`lines` are by lineup day, `avg` is what he is worth in a game of his team, and for a starting pitcher `start` is
what a start of his is, and `starts` the chance of one on each day he may make it. One who comes in `often` enough
pitches in that share of his team's games. `limit` is the most of a stat the league counts for a side.
"""
from __future__ import annotations

import json
from collections import Counter
from datetime import date, datetime, time, timezone
from functools import cached_property, lru_cache
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence

from typestry import features

from cv_core.nba_calendar import EASTERN
from schemas.common import FantasyProvider
from schemas.lineup_editor import LineupLimit, LineupPlayer, LineupState
from schemas.matchup import MatchupLimit, StatUse
from schemas.streamer import StreamerPlayerResp
from services.leagues.lineup_planner import OUT_STATUSES
from services.leagues.lineup_read_service import slot_rows
from services.leagues.matchup_days import game_date, game_words, index_games
from services.scoring.points import PointsScoring
from services.sports import BASEBALL, FOOTBALL
from services.sports.espn import FINAL, ON, STATUS, TO_COME, EspnSport, ProGame

Player = Mapping[str, Any]
# As likely as this to start a day, he has been named to.
NAMED = 0.9


class SampleLeague:
    """A sport's sample, from its file."""

    def __init__(self, sport: EspnSport, file: str):
        self.espn, self.sport = sport, sport.sport
        self.data: dict[str, Any] = json.loads(Path(__file__).with_name(file).read_text(encoding="utf-8"))
        self.now = EASTERN.localize(datetime.fromisoformat(self.data["now"]))
        self.today: int = self.data["today"]
        calendar = self.sport.calendar(self.data["season"])
        self.days: list[date] = [calendar.day_of_scoring_period(self.period(i)) for i in range(len(self.data["slate"]))]
        self.scoring = PointsScoring(self.sport.default_weights, self.sport, self.sport.default_position_weights)
        self.slot_counts = {self.sport.slot_ids[name]: n for name, n in self.data["slots"].items()}
        self.sides = {"your_team": (self.data["you"], self.data["roster"]),
                      "opponent_team": (self.data["opponent"], self.data["opponents"])}

    def period(self, day: int) -> int:
        return self.data["first_period"] + day

    # ---- the games ---------------------------------------------------------------------------

    def _stands(self, day: int, said: Any) -> tuple[int, Optional[int], Optional[str]]:
        """How a game stands, and the period and the clock of one that is on."""
        if day != self.today or said is None or said == "final":
            return (FINAL if day < self.today or said == "final" else TO_COME), None, None
        return (ON, None, None) if said == "on" else (ON, *said)

    @cached_property
    def games(self) -> list[list[ProGame]]:
        """Each lineup day's games, as the sport's own read has them (services/sports)."""
        out = []
        for day, by_date in enumerate(self.data["slate"]):
            meetings = Counter(frozenset(game[:2]) for games in by_date.values() for game in games)
            out.append([
                ProGame(home, away, date.fromisoformat(on), time.fromisoformat(starts), STATUS[status], status,
                        period, clock, meetings=meetings[frozenset((away, home))])
                for on, games in by_date.items() for away, home, starts, *said in games
                for status, period, clock in [self._stands(day, said[0] if said else None)]])
        return out

    def first_start(self, day: date) -> Optional[time]:
        """When the first game of a lineup day of the week starts, Eastern."""
        return min((g.start_time_et for g in self.games[self.days.index(day)] if g.start_time_et), default=None)

    def _when(self, p: Player, day: int) -> dict[str, Any]:
        """Whom he plays, and when: nothing on a day off."""
        of_team = index_games(self.games[day])[1]
        opponent, starts = game_words(p["team"], of_team)
        return {"opponent": opponent, "game_time_et": starts and starts[:5],
                "game_date": game_date(p["team"], of_team, self.days[day])}

    def plays(self, p: Player, day: int) -> list[ProGame]:
        return [g for g in self.games[day] if p["team"] in (g.home_team_id, g.away_team_id)]

    # ---- a player ----------------------------------------------------------------------------

    def _line(self, p: Player, day: int) -> Optional[Mapping[str, float]]:
        """What he did that day that counts in his slot."""
        line = p["lines"].get(str(day))
        return None if line is None else self.sport.counted(line, p["slot"])

    def _points(self, p: Player, day: int) -> float:
        return round(self.scoring.points(self._line(p, day) or {}, p["position"]), 2)

    def _start(self, p: Player, day: int) -> float:
        """The chance that he starts that day."""
        return p.get("starts", {}).get(str(day), 0.0)

    def _worth(self, p: Player, day: int) -> Optional[float]:
        """His price for a day: a starting pitcher's is nothing on the days he doesn't start."""
        games = len(self.plays(p, day))
        if not games or p.get("injury") in OUT_STATUSES:
            return None
        if "starts" in p:
            return round(p["start"] * self._start(p, day), 1)
        return round(p["avg"] * games, 1)

    def _holds(self, p: Player, day: int) -> list[features.DayHeld]:
        """The same as the features service's own model says it of a real team's players, whom it knows; none in a
        sport with one kind of player."""
        games, kinds = len(self.plays(p, day)), self.sport.player_kinds
        if not games or not kinds:
            return []
        if "starts" in p:
            chance = self._start(p, day)
            return [{"kind": kinds.index("pitcher"), "value": p["start"], "chance": chance, "starts": chance}]
        first = next(slot.player for slot in self.sport.slots if slot.id == self._eligible(p)[0])
        often = p.get("often", 1)
        return [{"kind": kinds.index(first or ""), "value": round(p["avg"] / often, 2), "chance": games * often, "starts": 0.0}]

    def _eligible(self, p: Player) -> list[int]:
        names = [name for position in p.get("fits", [p["position"]]) for name in self.data["fits"][position]]
        return [*(self.sport.slot_ids[name] for name in dict.fromkeys(names)), self.sport.bench_slot_id, self.sport.ir_slot_id]

    def nights(self, first: int) -> tuple[dict[int, tuple[Optional[float], ...]], dict[int, tuple[Optional[features.NightAs], ...]]]:
        """What each of the days from `first` on is worth for everyone on the roster and everyone left, and what he is
        on it, as `stream_lane_service.lane_nights` has a real team's."""
        coming = range(first, len(self.days))

        def turn(p: Player, day: int) -> Optional[features.NightAs]:
            held = next((h for h in self._holds(p, day) if h.get("chance")), None)
            return None if held is None else {"kind": held.get("kind", 0), "starts": held.get("starts", 0.0)}

        known = {p["id"]: p for p in (*self.data["roster"], *self.data["free_agents"])}
        return ({id: tuple(self._worth(p, day) for day in coming) for id, p in known.items()},
                {id: tuple(turn(p, day) for day in coming) for id, p in known.items()})

    # ---- who is left ---------------------------------------------------------------------------

    @cached_property
    def held(self) -> dict[int, dict[str, Any]]:
        """Everyone the league has left by his id, as the market's search gives him, and what each of his days holds:
        the features service asks its own model that of a real team's free agents, and it knows these at today's."""
        out = {}
        for p in self.data.get("free_agents", ()):
            days = [d for d in range(self.today, len(self.days)) if self.plays(p, d)]
            live = [self._worth(p, d) or 0.0 for d in days]
            out[p["id"]] = {
                **StreamerPlayerResp(
                    player_id=p["id"], nba_player_id=p["id"], name=p["name"], team=p["team"],
                    valid_positions=[self.sport.slot_names[s] for s in self._eligible(p) if s in self.sport.active_slot_ids],
                    avg_points_season=p["avg"], games_remaining=len(days), has_b2b=False, b2b_game_count=0, game_days=days,
                    live_week=round(sum(live), 2), live_values=live, streamer_score=round(sum(live), 2),
                    injured="injury" in p, injury_status=p.get("injury"),
                    acquisition_status="waivers" if "waivers_until" in p else "free_agent",
                    waivers_until=p.get("waivers_until")).model_dump(mode="json"),
                "holds": [self._holds(p, d) for d in days]}
        return out

    def free_agents(self, day: Optional[int] = None) -> list[dict[str, Any]]:
        """Everyone left, or those expected to play on `day`, best first."""
        if day is None:
            return sorted(self.held.values(), key=lambda f: -f["streamer_score"])
        on = ((f, dict(zip(f["game_days"], f["live_values"])).get(day)) for f in self.held.values())
        return sorted(({**f, "live_day": worth} for f, worth in on if worth), key=lambda f: -f["live_day"])

    def schedules(self) -> dict[str, list[features.TeamGame]]:
        """Each team's games of the week, as `week_desk` reads them."""
        out: dict[str, list[features.TeamGame]] = {}
        for g in (g for games in self.games for g in games):
            for team, opponent in ((g.home_team_id, g.away_team_id), (g.away_team_id, g.home_team_id)):
                out.setdefault(team, []).append({"date": g.game_date.isoformat(), "home": team == g.home_team_id,
                                                 "status": g.status, "opponent": opponent})
        return out

    def _who(self, p: Player) -> dict[str, Any]:
        return {"player_id": p["id"], "nba_player_id": p["id"], "name": p["name"], "team": p["team"],
                "position": p["position"], "injury_status": p.get("injury")}

    # ---- the boards --------------------------------------------------------------------------

    def _lineup_player(self, p: Player, day: int) -> LineupPlayer:
        games, out, eligible = self.plays(p, day), p.get("injury") in OUT_STATUSES, self._eligible(p)
        started = any(g.game_status != TO_COME for g in games)
        return LineupPlayer(
            player_id=p["id"], nba_player_id=p["id"], name=p["name"], team=p["team"], lineup_slot_id=p["slot"],
            lineup_slot=self.sport.slot_names[p["slot"]], eligible_slot_ids=eligible,
            eligible_slots=[self.sport.slot_names[s] for s in eligible], injured=out, injury_status=p.get("injury"),
            has_game_today=bool(games), **self._when(p, day), game_started=started, locked=started,
            playable=bool(games) and not out, starts=self._start(p, day) >= NAMED, avg_points=p["avg"],
            value_source="engine", live_season=p["avg"], live_night=self._worth(p, day))

    def board(self, day: int) -> LineupState:
        """ESPN's board for a day: to look at, as every one of the sport's leagues is."""
        on, starts = min((g.game_date, g.start_time_et.strftime("%H:%M")) for g in self.games[day] if g.start_time_et)
        return LineupState(
            provider=FantasyProvider.ESPN, sport=self.sport.key, team_name=self.data["you"], espn_team_id=1,
            nba_date=self.days[day].isoformat(), scoring_period_id=self.period(day), scoring_period_source="provider",
            current_scoring_period_id=self.period(self.today), final_scoring_period_id=self.data["final_period"],
            first_game_time_et=starts, first_game_date=on.isoformat() if on != self.days[day] else None,
            slot_counts={str(slot): n for slot, n in self.slot_counts.items()}, slots=slot_rows(self.slot_counts, self.sport),
            lock_type="INDIVIDUAL_GAME", limit=self._board_limit(), players=[self._lineup_player(p, day) for p in self.data["roster"]], can_write=False,
            write_blocked_reason="sport_not_supported", roster_version=f"sample-{self.sport.key}",
            fetched_at=self.now.astimezone(timezone.utc).isoformat())

    # ---- the matchup -------------------------------------------------------------------------

    def _live(self, p: Player) -> Optional[dict[str, Any]]:
        """His live row, as `/matchups/live` carries it: none before his game, and on between two of them. Who sat
        out a game that is over has one with nothing on it in baseball, and none in football."""
        games, line = self.plays(p, self.today), self._line(p, self.today)
        stands = {g.game_status for g in games}
        if not stands - {TO_COME} or (line is None and stands == {FINAL} and self.sport is FOOTBALL.sport):
            return None
        on = next((g for g in games if g.game_status == ON), None)
        return {"nba_player_id": p["id"], "live_fpts": self._points(p, self.today), "stats": line or {},
                "game_status": FINAL if stands == {FINAL} else ON, "period": on and on.period, "game_clock": on and on.clock}

    def _counted(self, players: Sequence[Player], day: int) -> float:
        return round(sum(self._points(p, day) for p in players if p["slot"] in self.sport.active_slot_ids), 2)

    def _used_by(self, players: Sequence[Player], day: int) -> dict[int, float]:
        """What each of a side's lineup has used of the stat the league limits."""
        stat = self.data["limit"]["stat"]
        used = {p["id"]: (self._line(p, day) or {}).get(stat, 0) for p in players if p["slot"] in self.sport.active_slot_ids}
        return {player_id: n for player_id, n in used.items() if n}

    def _used(self, players: Sequence[Player], days: Iterable[int]) -> float:
        return sum(sum(self._used_by(players, day).values()) for day in days)

    @cached_property
    def limit(self) -> Optional[MatchupLimit]:
        if "limit" not in self.data:
            return None
        stat, most = self.data["limit"]["stat"], self.data["limit"]["most"]
        you, opponent = (StatUse(before=self._used(players, range(self.today)), today=self._used(players, [self.today]))
                         for _, players in self.sides.values())
        return MatchupLimit(stat=stat, label=self.sport.stats[stat].label, most=most, you=you, opponent=opponent)

    def _board_limit(self) -> Optional[LineupLimit]:
        """The same as today's board has it, and every later one: no start of theirs is made yet."""
        limit = self.limit
        return limit and LineupLimit(stat=limit.stat, label=limit.label, most=limit.most, before=limit.you.before,
                                     today=limit.you.today, today_by=self._used_by(self.data["roster"], self.today),
                                     last_day=self.days[-1])

    def _live_side(self, name: str, players: Sequence[Player]) -> dict[str, Any]:
        score = sum(self._counted(players, day) for day in range(self.today + 1))
        return {"team_name": name, "current_score": round(score, 2), "roster": [
            {**self._who(p), **self._when(p, self.today), "lineup_slot": self.sport.slot_names[p["slot"]],
             "avg_points": p["avg"], "live": self._live(p)} for p in players]}

    def _played_side(self, name: str, players: Sequence[Player], day: int) -> dict[str, Any]:
        """A finished day's lineup, as ESPN's history has it."""
        rows = []
        for p in players:
            line = self._line(p, day)
            rows.append({**self._who(p), **self._when(p, day), "had_game": bool(self.plays(p, day)),
                         "lineup_slot": self.sport.slot_names[p["slot"]], "lineup_slot_id": p["slot"],
                         "fpts": None if line is None else self._points(p, day), "stats": line or {}})
        return {"team_name": name, "total_fpts": self._counted(players, day), "roster": rows,
                "roster_source": "provider_history"}

    def _coming_side(self, name: str, players: Sequence[Player], day: int) -> dict[str, Any]:
        rows = [{**self._who(p), **self._when(p, day), "has_game": bool(self.plays(p, day)),
                 "holds": self._holds(p, day)} for p in players]
        return {"team_name": name, "total_fpts": None, "roster": rows, "roster_source": "current"}

    def _day(self, day: int) -> dict[str, Any]:
        on, side = self.days[day], self._played_side if day < self.today else self._coming_side
        kind = "past" if day < self.today else "today" if day == self.today else "future"
        return {"date": on.isoformat(), "day_type": kind, "day_of_week": self.espn.day_name(on), "day_index": day,
                **{key: side(name, players, day) for key, (name, players) in self.sides.items()}}

    @cached_property
    def facts(self) -> dict[str, Any]:
        """The week as `services.desks.team_week.read_facts` reads a real team's (`Facts.body`)."""
        key = self.sport.key
        live = {"sport": key, **{side: self._live_side(name, players) for side, (name, players) in self.sides.items()},
                "game_date": self.days[self.today].isoformat(), "scoring_format": "points", "category_comparison": None,
                "limit": self.limit and self.limit.model_dump(mode="json"), "live_age_ms": None}
        return {"week": {"sport": key, "matchup_period": self.data["matchup_period"],
                         "days": [self._day(day) for day in range(len(self.days))]},
                "live": live, "matchup": None, "today_day": self.today, "verdicts": [],
                "boards": [self.board(day).model_dump(mode="json") if day >= self.today else None
                           for day in range(len(self.days))]}

    def history(self) -> list[features.ScoreSnapshot]:
        """The matchup's score on each morning so far; none on its first."""
        you, opp = (players for _, players in self.sides.values())
        return [{"day_of_matchup": i, "your_score": round(sum(self._counted(you, d) for d in range(i)), 2),
                 "opponent_score": round(sum(self._counted(opp, d) for d in range(i)), 2),
                 "your_categories": None, "opponent_categories": None}
                for i in range(self.today + 1) if self.today]


_FILES: dict[str, tuple[EspnSport, str]] = {"nfl": (FOOTBALL, "football.json"), "mlb": (BASEBALL, "baseball.json")}


@lru_cache(maxsize=None)
def league(sport: str) -> SampleLeague:
    """A sport's sample. Basketball's is the one that can be played with (`week.py`)."""
    return SampleLeague(*_FILES[sport])
