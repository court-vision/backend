"""An NBA team's game: tonight's as our tables last had it, else its next one, else its last."""

from __future__ import annotations

from datetime import date

from cv_core.logging import get_logger
from cv_core.season import previous_season
from core.settings import settings
from db.base import DB_RUNTIME_ERRORS, run_db
from cv_core.db.models.nba.games import Game
from cv_core.db.models.nba.teams import NBATeam
from cv_core.db.models.nba.players import Player
from cv_core.db.models.nba.player_season_stats import PlayerSeasonStats
from cv_core.db.models.nba.live_player_stats import LivePlayerStats
from cv_core.db.models.nba.player_injuries import PlayerInjury
from schemas.common import ApiStatus
from schemas.teams import (
    NBATeamLiveGameResp,
    NBATeamLiveGameData,
    TopPerformer,
    InjuredPlayer,
)
from services.nba.game_chance import with_chances
from services.nba.game_detail_service import as_played
from services.nba.return_days import expected_back


from cv_core.nba_calendar import nba_date_et as _get_nba_today  # noqa: E402


def _game_dict(game) -> dict:
    return {
        "game_id": game.game_id,
        "game_date": game.game_date,
        "home_team": game.home_team_id,
        "away_team": game.away_team_id,
        "home_score": game.home_score,
        "away_score": game.away_score,
        "status": game.status,
        "start_time_et": game.start_time_et,
        "arena": game.arena,
    }


def _get_team_player_ids(team_id: str) -> set[int]:
    return {
        row.player_id
        for row in PlayerSeasonStats.latest_per_player(PlayerSeasonStats.available_season())
        .where(PlayerSeasonStats.team == team_id)
    }


def _get_injured_players(player_ids: set[int]) -> list[InjuredPlayer]:
    if not player_ids:
        return []
    names = {row.id: row.name for row in Player.select(Player.id, Player.name).where(Player.id.in_(player_ids))}
    hurt = [injury for injury in PlayerInjury.get_injured_players() if injury.player_id in player_ids]
    back = expected_back(hurt)
    return [
        InjuredPlayer(
            player_id=injury.player_id,
            name=names.get(injury.player_id, "Unknown"),
            status=injury.status,
            injury_type=injury.injury_type,
            expected_return=back[injury.player_id].isoformat() if injury.player_id in back else None,
        )
        for injury in hurt
    ]


def _live_top_performers(game_id: str, player_ids: set[int], limit: int = 15) -> list[TopPerformer]:
    rows = list(
        LivePlayerStats.select(LivePlayerStats, Player)
        .join(Player)
        .where((LivePlayerStats.game_id == game_id) & (LivePlayerStats.player_id.in_(player_ids)))
        .order_by(LivePlayerStats.pts.desc())
        .limit(limit)
    )
    return [
        TopPerformer(
            player_id=row.player_id,
            name=row.player.name,
            pts=row.pts,
            reb=row.reb,
            ast=row.ast,
            stl=row.stl,
            blk=row.blk,
            min=row.min,
            fgm=row.fgm,
            fga=row.fga,
            fg3m=row.fg3m,
        )
        for row in rows
    ]


class NBATeamLiveGameService:
    @staticmethod
    def _load_context(team_id: str, nba_today: date) -> dict | None:
        team = NBATeam.get_or_none(NBATeam.id == team_id)
        if team is None:
            return None
        today_games = Game.get_team_games(team_id=team_id, start_date=nba_today, end_date=nba_today)
        # This season and last: nba.games holds every season since 2012-13.
        all_games = [] if today_games else Game.get_team_games(
            team_id=team_id, seasons=(previous_season(settings.nba_season), settings.nba_season),
        )
        return {
            "team_name": team.name,
            "tonight": NBATeamLiveGameService._tonight(_game_dict(today_games[0])) if today_games else None,
            "all_games": [_game_dict(game) for game in all_games],
            "injured": _get_injured_players(_get_team_player_ids(team_id)),
        }

    @staticmethod
    def _tonight(game: dict) -> dict:
        """Tonight's game as the live pipeline has stored it, with each side's best lines."""
        played = as_played(game)
        begun = played["game"]["status"] in ("in_progress", "final")

        def performers(team: str) -> list[TopPerformer]:
            return _live_top_performers(game["game_id"], _get_team_player_ids(team)) if begun else []

        return {
            **played,
            "home_performers": performers(game["home_team"]),
            "away_performers": performers(game["away_team"]),
        }

    @staticmethod
    async def get_live_game(team_abbrev: str) -> NBATeamLiveGameResp:
        log = get_logger()
        team_id = team_abbrev.upper()
        nba_today = _get_nba_today()
        try:
            context = await run_db("nba_team.live_context", NBATeamLiveGameService._load_context, team_id, nba_today)
            if context is None:
                return NBATeamLiveGameResp(
                    status=ApiStatus.NOT_FOUND, message=f"Team '{team_id}' not found", data=None
                )

            tonight = context["tonight"]
            if tonight is not None:
                game = tonight["game"]
                home_periods, away_periods = tonight["line_score"]
                return NBATeamLiveGameResp(
                    status=ApiStatus.SUCCESS,
                    message=f"Today's game for {context['team_name']}",
                    data=NBATeamLiveGameData(
                        game_id=game["game_id"], game_date=game["game_date"].isoformat(),
                        home_team=game["home_team"], away_team=game["away_team"],
                        home_score=game["home_score"], away_score=game["away_score"], status=game["status"],
                        period=game["period"], game_clock=game["game_clock"],
                        start_time_et=game["start_time_et"].strftime("%H:%M") if game["start_time_et"] else None,
                        arena=game["arena"], home_periods=home_periods, away_periods=away_periods,
                        home_top_performers=tonight["home_performers"],
                        away_top_performers=tonight["away_performers"],
                        injured_players=context["injured"] if game["status"] == "scheduled" else [], is_today=True,
                        is_upcoming=game["status"] == "scheduled",
                        score_history=await with_chances(
                            tonight["score_history"], game_id=game["game_id"], game_date=game["game_date"],
                            home=game["home_team"], away=game["away_team"]),
                    ),
                )

            upcoming = [g for g in context["all_games"] if g["status"] == "scheduled" and g["game_date"] > nba_today]
            if upcoming:
                game = upcoming[0]
                return NBATeamLiveGameResp(
                    status=ApiStatus.SUCCESS, message=f"Next game for {context['team_name']}",
                    data=NBATeamLiveGameData(
                        game_id=game["game_id"], game_date=game["game_date"].isoformat(),
                        home_team=game["home_team"], away_team=game["away_team"], status=game["status"],
                        start_time_et=game["start_time_et"].strftime("%H:%M") if game["start_time_et"] else None,
                        arena=game["arena"], injured_players=context["injured"], is_today=False, is_upcoming=True,
                    ),
                )
            past = [g for g in context["all_games"] if g["status"] == "final" and g["game_date"] < nba_today]
            if past:
                game = past[-1]
                return NBATeamLiveGameResp(
                    status=ApiStatus.SUCCESS, message=f"Most recent game for {context['team_name']}",
                    data=NBATeamLiveGameData(
                        game_id=game["game_id"], game_date=game["game_date"].isoformat(),
                        home_team=game["home_team"], away_team=game["away_team"],
                        home_score=game["home_score"], away_score=game["away_score"], status=game["status"],
                        start_time_et=game["start_time_et"].strftime("%H:%M") if game["start_time_et"] else None,
                        arena=game["arena"], is_today=False, is_upcoming=False,
                    ),
                )
            return NBATeamLiveGameResp(
                status=ApiStatus.NOT_FOUND, message=f"No games found for {context['team_name']}", data=None
            )
        except DB_RUNTIME_ERRORS:
            raise
        except Exception as exc:
            log.error("nba_team_live_game_fetch_error", error=str(exc), team=team_id)
            return NBATeamLiveGameResp(status=ApiStatus.ERROR, message="Failed to fetch game data", data=None)
