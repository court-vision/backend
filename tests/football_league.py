"""An invented football league, in the shapes ESPN answers in: four teams, week 17 on a Sunday afternoon,
in a playoff round of two weeks (16 and 17). The NFL's teams are real, the league and its players are not.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from cv_core.sports import NFL
from services.sports.football import STATUS, FootballGame

WEEK_16, WEEK_17 = dt.date(2026, 12, 22), dt.date(2026, 12, 29)
#: Sunday, 3:10 PM in New York: the early games are on, the late ones to come
NOW = dt.datetime(2027, 1, 3, 20, 10)

QB, RB, WR, TE, K, DST = 1, 2, 3, 4, 5, 16
SLOTS = {QB: [0, 7, 20, 21], RB: [2, 3, 23, 7, 20, 21], WR: [3, 4, 5, 23, 7, 20, 21], TE: [5, 6, 23, 7, 20, 21],
         K: [17, 20, 21], DST: [16, 20, 21]}
TEAM_IDS = {code: i for i, code in NFL.pro_teams.items()}

ITEMS = [
    {"statId": 3, "points": 0.04}, {"statId": 4, "points": 4.0}, {"statId": 20, "points": -2.0},
    {"statId": 24, "points": 0.1}, {"statId": 25, "points": 6.0},
    # tight ends (ESPN's position 4) get half a point more for a catch
    {"statId": 53, "points": 0.5, "pointsOverrides": {"4": 1.0}},
    {"statId": 42, "points": 0.1}, {"statId": 43, "points": 6.0}, {"statId": 99, "points": 1.0},
]


def week(number: int, stats: dict[str, float], total: float | None = None, source: int = 0) -> dict[str, Any]:
    row: dict[str, Any] = {"scoringPeriodId": number, "seasonId": 2026, "statSourceId": source, "statSplitTypeId": 1,
                           "stats": stats}
    return row if total is None else {**row, "appliedTotal": total}


def entry(player_id: int, position: int, slot: int, team: str, *weeks: dict[str, Any], injury: str = "ACTIVE",
          locked: bool = False) -> dict[str, Any]:
    return {
        "playerId": player_id, "lineupSlotId": slot,
        "playerPoolEntry": {"id": player_id, "lineupLocked": locked, "player": {
            "id": player_id, "fullName": f"Player {player_id}", "defaultPositionId": position,
            "eligibleSlots": SLOTS[position], "proTeamId": TEAM_IDS[team], "injuryStatus": injury,
            "injured": injury in ("OUT", "INJURY_RESERVE"), "stats": list(weeks),
        }},
    }


#: His game is on, his line came with the league; the back's is this evening; the tight end's was on Thursday.
#: On the bench: a receiver whose game is on, and one who is out.
MINE = [
    entry(101, QB, 0, "SF", week(16, {"3": 250, "4": 1}, 14.0), week(17, {"3": 150, "4": 2}, 14.0),
          week(17, {"3": 260}, 18.0, source=1), locked=True),
    entry(102, RB, 2, "KC", week(16, {"24": 80}, 8.0)),
    entry(103, TE, 6, "BUF", week(17, {"53": 6, "42": 60}, 12.0), locked=True),
    entry(104, WR, 20, "SF", week(17, {"53": 4, "42": 100}, 12.0), locked=True),
    entry(105, WR, 20, "KC", injury="OUT"),
]
THEIRS = [
    entry(201, QB, 0, "KC"),
    entry(202, RB, 2, "DAL", week(16, {"24": 40}, 4.0)),            # his game is on and he hasn't touched the ball
    entry(-16004, DST, 16, "CIN", week(17, {"99": 3}, 3.0), locked=True),
]


def side(team: int, total: float, **by_week: float) -> dict[str, Any]:
    return {"teamId": team, "totalPoints": total, "pointsByScoringPeriod": {k[1:]: v for k, v in by_week.items()}}


def schedule() -> list[dict[str, Any]]:
    """One matchup a week up to 13, then rounds of two weeks."""
    rows = [{"matchupPeriodId": w, "winner": "HOME" if w % 2 else "AWAY",
             "home": side(1, 100.0 + w), "away": side(2 + w % 3, 100.5 + 2 * (w % 2 == 0) * w)} for w in range(1, 15)]
    rows[13]["winner"] = "HOME"
    return [*rows, {"matchupPeriodId": 15, "winner": "UNDECIDED",
                    "home": side(2, 53.5, w16=50.5, w17=3.0), "away": side(1, 88.0, w16=62.0, w17=26.0)}]


def payload() -> dict[str, Any]:
    def team(team_id: int, name: str, entries: list[dict[str, Any]]) -> dict[str, Any]:
        return {"id": team_id, "name": name, "abbrev": name[:3].upper(), "roster": {"entries": entries},
                "transactionCounter": {"acquisitions": 9, "matchupAcquisitionTotals": {"15": 1}}}

    return {
        "id": 77, "seasonId": 2026, "scoringPeriodId": 17,
        "status": {"currentMatchupPeriod": 15, "latestScoringPeriod": 17, "finalScoringPeriod": 17},
        "settings": {
            "name": "Sunday Tests",
            "scoringSettings": {"scoringType": "H2H_POINTS", "scoringItems": ITEMS},
            "rosterSettings": {"lineupSlotCounts": {"0": 1, "2": 2, "4": 2, "6": 1, "16": 1, "17": 1, "20": 6, "21": 1,
                                                    "23": 1, "3": 0},
                               "lineupLocktimeType": "INDIVIDUAL_GAME", "positionLimits": {"1": 4, "2": -1, "16": 0}},
            "scheduleSettings": {"matchupPeriodCount": 13, "playoffTeamCount": 4, "matchupPeriods": {
                **{str(w): [w] for w in range(1, 14)}, "14": [14, 15], "15": [16, 17]}},
            "acquisitionSettings": {"matchupAcquisitionLimit": 0.0, "acquisitionLimit": -1, "waiverHours": 24},
        },
        "teams": [team(1, "Mine", MINE), team(2, "Theirs", THEIRS), team(3, "Third", []), team(4, "Fourth", [])],
        "schedule": schedule(),
    }


def game(home: str, away: str, day: dt.date, at: dt.time, status: int, period: int | None = None,
         clock: str | None = None) -> FootballGame:
    return FootballGame(home, away, day, at, STATUS[status], status, period, clock)


SUNDAY = dt.date(2027, 1, 3)
GAMES = {
    WEEK_16: [game("SF", "CIN", dt.date(2026, 12, 27), dt.time(13), 3), game("KC", "BUF", dt.date(2026, 12, 25), dt.time(20, 15), 3)],
    WEEK_17: [game("NYJ", "BUF", dt.date(2026, 12, 31), dt.time(20, 15), 3),
              game("SF", "CIN", SUNDAY, dt.time(13), 2, 3, "7:30"), game("DAL", "PHI", SUNDAY, dt.time(13), 2, 4, "15:00"),
              game("DEN", "KC", SUNDAY, dt.time(16, 25), 1)],
}


def games(days: Any) -> dict[dt.date, list[FootballGame]]:
    return {d: GAMES[d] for d in days if d in GAMES}
