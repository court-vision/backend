"""An invented baseball league, in the shapes ESPN answers in: four teams, week 6 on a Saturday afternoon, with a
limit of 12 starts and a minimum of 30 innings a week. MLB's teams are real, the league and its players are not.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from cv_core.sports import MLB
from services.sports.espn import FINAL, ON, STATUS, TO_COME, ProGame

MONDAY, FRIDAY, TODAY, SUNDAY = (dt.date(2026, 5, d) for d in (4, 8, 9, 10))
#: Saturday, 5 PM in New York
NOW = dt.datetime(2026, 5, 9, 21, 0)
PERIOD = 46
SEASON = 2026

SP, C, SS, LF, CF, DH, RP = 1, 2, 6, 7, 8, 10, 11
SLOTS = {SP: [13, 14, 16, 17], RP: [13, 15, 16, 17], C: [0, 12, 16, 17], SS: [4, 6, 19, 12, 16, 17],
         LF: [5, 8, 12, 16, 17], CF: [5, 9, 12, 16, 17], DH: [11, 12, 16, 17]}
TEAM_IDS = {code: i for i, code in MLB.pro_teams.items()}
STAT_IDS = {d.key: d.espn_id for d in MLB.stats.values()}

WEIGHTS = {"1b": 1.0, "2b": 2.0, "3b": 3.0, "hr": 4.0, "r": 1.0, "rbi": 1.0, "outs": 1.0, "k": 1.0, "er": -2.0, "sv": 5.0}
CATEGORIES = ("r", "hr", "avg", "k", "sv", "era")


def by_id(**line: float) -> dict[str, float]:
    """A line by ESPN's stat ids; a stat whose name begins with a digit is told with an underscore."""
    return {str(STAT_IDS[key.lstrip("_")]): value for key, value in line.items()}


def game_line(period: int, _total: float | None = None, **line: float) -> dict[str, Any]:
    """What ESPN sends of one game: a day with two has two of these."""
    row: dict[str, Any] = {"scoringPeriodId": period, "seasonId": SEASON, "statSourceId": 0, "statSplitTypeId": 5,
                           "stats": by_id(**line)}
    return row if _total is None else {**row, "appliedTotal": _total}


def entry(player_id: int, position: int, slot: int, team: str, *games: dict[str, Any], injury: str = "ACTIVE",
          locked: bool = False) -> dict[str, Any]:
    return {
        "playerId": player_id, "lineupSlotId": slot,
        "playerPoolEntry": {"id": player_id, "lineupLocked": locked, "player": {
            "id": player_id, "fullName": f"Player {player_id}", "defaultPositionId": position,
            "eligibleSlots": SLOTS[position], "proTeamId": TEAM_IDS[team], "injuryStatus": injury,
            "injured": injury == "OUT", "stats": list(games),
        }},
    }


#: The catcher's game is over; the shortstop has played the first of two; the outfielder's and the starter's is on.
#: The man at UTIL pitched too. On the bench, a starter who is done. Tonight: a reliever, and a starter named for it.
MINE = [
    entry(101, C, 0, "BOS", game_line(45, ab=4, h=4), game_line(PERIOD, ab=4, h=2, _1b=1, hr=1, r=1, rbi=2), locked=True),
    entry(102, SS, 4, "CLE", game_line(PERIOD, ab=4, h=1, _1b=1, r=1), locked=True),
    entry(103, LF, 5, "LAD", game_line(PERIOD, ab=2), locked=True),
    entry(104, SP, 14, "LAD", game_line(PERIOD, p_g=1, gs=1, outs=6, k=3, er=1), locked=True),
    entry(105, SP, 16, "BOS", game_line(PERIOD, p_g=1, gs=1, outs=18, k=8), locked=True),
    entry(106, RP, 15, "HOU"),
    entry(107, SP, 14, "HOU"),
    entry(108, DH, 12, "TB", game_line(PERIOD, ab=3, h=1, _1b=1, p_g=1, gs=1, outs=15, k=6, _total=22.0), locked=True),
    entry(109, C, 17, "SEA", injury="OUT"),
]
THEIRS = [
    entry(201, SP, 14, "MIN", game_line(PERIOD, p_g=1, gs=1, outs=15, k=5, er=1), locked=True),
    entry(202, RP, 15, "SF", locked=True),                          # his game is on and he hasn't come in
    entry(203, CF, 5, "MIN", game_line(PERIOD, ab=4, h=1, _1b=1, r=1), game_line(PERIOD, ab=1, h=1, hr=1, r=1, rbi=1),
          locked=True),
]

#: Settled up to yesterday. A side of a category league carries the parts of its rates too.
SO_FAR = {1: {"r": 20, "hr": 5, "ab": 200, "h": 50, "avg": 0.25, "k": 40, "sv": 2, "outs": 60, "er": 5, "era": 2.25},
          2: {"r": 25, "hr": 5, "ab": 180, "h": 54, "avg": 0.3, "k": 60, "sv": 1, "outs": 120, "er": 20, "era": 4.5}}
STARTS = {1: 10, 2: 12}


def side(team: int, total: float, stats: dict[str, float] | None = None, starts: int = 0,
         results: dict[str, str] | None = None, **by_day: float) -> dict[str, Any]:
    won = list((results or {}).values())
    return {
        "teamId": team, "totalPoints": total, "pointsByScoringPeriod": {k[1:]: v for k, v in by_day.items()},
        "cumulativeScore": {
            "wins": won.count("WIN"), "losses": won.count("LOSS"), "ties": won.count("TIE"),
            "statBySlot": {"22": {"limitExceeded": False, "statId": 33, "value": float(starts)}},
            "scoreByStat": {str(STAT_IDS[key]): {"score": value, "result": (results or {}).get(key)}
                            for key, value in (stats or {}).items()}},
    }


#: Week 5, over: ours had the better ERA in too few innings, and ESPN gave them the pitching.
WEEK_5 = {"home": side(3, 210.0, {"r": 30, "hr": 6, "avg": 0.27, "k": 50, "sv": 3, "era": 4.0, "outs": 150}, 12,
                       {"r": "LOSS", "hr": "TIE", "avg": "WIN", "k": "WIN", "sv": "WIN", "era": "WIN"}),
          "away": side(1, 198.5, {"r": 31, "hr": 6, "avg": 0.26, "k": 20, "sv": 0, "era": 1.5, "outs": 60}, 6,
                       {"r": "WIN", "hr": "TIE", "avg": "LOSS", "k": "LOSS", "sv": "LOSS", "era": "LOSS"})}


def schedule() -> list[dict[str, Any]]:
    return [
        {"id": 9, "matchupPeriodId": 5, "winner": "HOME", **WEEK_5},
        {"id": 10, "matchupPeriodId": 5, "winner": "AWAY", "home": side(2, 1.0), "away": side(4, 2.0)},
        {"id": 11, "matchupPeriodId": 6, "winner": "UNDECIDED",
         "home": side(2, 180.0, SO_FAR[2], STARTS[2], d44=90.0, d45=70.0, d46=20.0),
         "away": side(1, 160.0, SO_FAR[1], STARTS[1], d44=80.0, d45=65.0, d46=15.0)},
        {"id": 12, "matchupPeriodId": 7, "winner": "UNDECIDED", "home": side(1, 0.0), "away": side(4, 0.0)},
    ]


def settings(kind: str = "points") -> dict[str, Any]:
    categories = kind == "categories"
    items = [{"statId": STAT_IDS[key], "points": 1.0, "isReverseItem": key == "era"} for key in CATEGORIES] if categories \
        else [{"statId": STAT_IDS[key], "points": points} for key, points in WEIGHTS.items()]
    return {
        "name": "Saturday Tests",
        "scoringSettings": {"scoringType": "H2H_CATEGORY" if categories else "H2H_POINTS", "scoringItems": items,
                            "statQualificationMinimum": {"statId": 34, "limitValue": 90.0}},
        "rosterSettings": {"lineupSlotCounts": {"0": 1, "4": 1, "5": 3, "12": 1, "14": 2, "15": 1, "16": 3, "17": 1, "13": 0},
                           "lineupSlotStatLimits": {"22": {"statId": 33, "limitValue": 1.7142857142857142}},
                           "lineupLocktimeType": "INDIVIDUAL_GAME", "positionLimits": {"1": -1}},
        "scheduleSettings": {"matchupPeriodCount": 21, "playoffTeamCount": 4,
                             "matchupPeriods": {str(w): [w] for w in range(1, 26)}},
        "acquisitionSettings": {"matchupAcquisitionLimit": 0.0, "acquisitionLimit": -1, "waiverHours": 24},
    }


def payload(kind: str = "points") -> dict[str, Any]:
    def team(team_id: int, name: str, entries: list[dict[str, Any]]) -> dict[str, Any]:
        return {"id": team_id, "name": name, "abbrev": name[:3].upper(), "roster": {"entries": entries},
                "transactionCounter": {"acquisitions": 9, "matchupAcquisitionTotals": {"6": 1}}}

    return {
        "id": 78, "seasonId": SEASON, "scoringPeriodId": PERIOD,
        "status": {"currentMatchupPeriod": 6, "latestScoringPeriod": PERIOD, "finalScoringPeriod": 187},
        "settings": settings(kind),
        "teams": [team(1, "Mine", MINE), team(2, "Theirs", THEIRS), team(3, "Third", []), team(4, "Fourth", [])],
        "schedule": schedule(),
    }


def game(number: int, away: str, home: str, status: int, hour: int, minute: int = 0, *, day: dt.date = TODAY,
         meetings: int = 1) -> ProGame:
    """A game by when it starts, Eastern."""
    starts = dt.datetime.combine(day, dt.time(hour, minute))
    return ProGame(home, away, day, starts.time(), STATUS[status], status,
                   starts_at=(starts + dt.timedelta(hours=4)).replace(tzinfo=dt.timezone.utc), meetings=meetings, id=number)


GAMES = {
    MONDAY: [game(1, "BOS", "TB", FINAL, 19, day=MONDAY), game(2, "LAD", "SF", FINAL, 22, day=MONDAY)],
    TODAY: [game(3, "TB", "BOS", FINAL, 13), game(4, "MIN", "CLE", FINAL, 13, 10, meetings=2),
            game(5, "SF", "LAD", ON, 16, 10), game(6, "MIN", "CLE", TO_COME, 18, 40, meetings=2),
            game(7, "SEA", "HOU", TO_COME, 19, 10)],
    SUNDAY: [game(8, "TB", "BOS", TO_COME, 13, day=SUNDAY), game(9, "MIN", "CLE", TO_COME, 13, 10, day=SUNDAY),
             game(10, "SEA", "HOU", TO_COME, 14, day=SUNDAY)],
}
#: Whom ESPN names to start, and in which game
STARTERS = {TODAY: {104: 5, 105: 3, 107: 7, 201: 4, 210: 6}, SUNDAY: {105: 8}}


def games(days: Any) -> dict[dt.date, list[ProGame]]:
    return {d: GAMES[d] for d in days if d in GAMES}


def named_to_start(days: Any) -> list[tuple[dt.date, int, int]]:
    return [(d, number, player) for d in days for player, number in STARTERS.get(d, {}).items()]
