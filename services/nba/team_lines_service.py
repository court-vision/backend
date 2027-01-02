"""
Everything an NBA team's players did this season, game by game:

    GET /teams/{team_abbrev}/lines  ->  TeamLinesService.of_team

The app's team page averages them over whatever days its slider is on, so a drag asks for nothing. Whoever was traded is here
with the games he had for this team, and his others are not: added up, a day's lines are what the team did in its game.
"""

from __future__ import annotations

from collections import defaultdict

from core.settings import settings
from cv_core.db.models.nba.player_game_stats import PlayerGameStats
from cv_core.db.models.nba.players import Player
from cv_core.db.models.nba.teams import NBATeam
from db.base import db_operation
from schemas.common import ApiStatus
from schemas.player_lines import TeamGameLine, TeamLinesData, TeamLinesResp, TeamPlayerLines
from services.sports.basketball_totals import season_opening_night, season_start

_STATS = [stat for stat in TeamGameLine.model_fields if stat != "date"]


class TeamLinesService:

    @staticmethod
    @db_operation("nba_team.lines")
    def of_team(team_abbrev: str) -> TeamLinesResp:
        team_id, season = team_abbrev.upper(), settings.nba_season
        if not NBATeam.select().where(NBATeam.id == team_id).exists():
            return TeamLinesResp(status=ApiStatus.NOT_FOUND, message=f"Team '{team_id}' not found")
        g = PlayerGameStats
        rows = (
            g.select(g.player_id, Player.name, Player.position, g.game_date, *(getattr(g, stat) for stat in _STATS))
            .join(Player)
            .where((g.team_id == team_id) & g.for_fantasy() & (g.game_date >= (season_opening_night() or season_start(season))))
            .order_by(g.game_date, g.player_id)
            .dicts()
        )
        who: dict[int, tuple[str, str | None]] = {}
        games: dict[int, list[TeamGameLine]] = defaultdict(list)
        for row in rows:
            who[row["player"]] = (row["name"], row["position"])
            games[row["player"]].append(TeamGameLine(date=row["game_date"], **{stat: row[stat] for stat in _STATS}))
        players = [TeamPlayerLines(nba_player_id=pid, name=name, position=position, games=games[pid]) for pid, (name, position) in who.items()]
        players.sort(key=lambda p: (-sum(game.min for game in p.games), p.nba_player_id))
        return TeamLinesResp(status=ApiStatus.SUCCESS, message=f"{len(players)} player(s)", data=TeamLinesData(team=team_id, season=season, players=players))
