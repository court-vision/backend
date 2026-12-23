"""
NBA Schema Models

Normalized database models for NBA player and game data.
These models replace the denormalized stats_s2 schema.
"""

from cv_core.db.models.nba.players import Player
from cv_core.db.models.nba.teams import NBATeam
from cv_core.db.models.nba.draft_market import DraftMarket
from cv_core.db.models.nba.daily_rankings import DailyRanking
from cv_core.db.models.nba.analyst_reads import AnalystRead
from cv_core.db.models.nba.player_game_stats import PlayerGameStats
from cv_core.db.models.nba.player_season_stats import PlayerSeasonStats
from cv_core.db.models.nba.player_ownership import PlayerOwnership
from cv_core.db.models.nba.player_projections import PlayerProjection
from cv_core.db.models.nba.player_history import PlayerHistory
from cv_core.db.models.nba.projection_adjustments import ProjectionAdjustment
from cv_core.db.models.nba.player_profiles import PlayerProfile
from cv_core.db.models.nba.player_advanced_stats import PlayerAdvancedStats
from cv_core.db.models.nba.games import Game
from cv_core.db.models.nba.player_injuries import PlayerInjury
from cv_core.db.models.nba.news import NewsItem, NewsItemPlayer, NewsItemTeam
from cv_core.db.models.nba.availability import AvailabilityReport, PlayerAvailability
from cv_core.db.models.nba.news_claims import NewsClaim
from cv_core.db.models.nba.live_player_stats import LivePlayerStats
from cv_core.db.models.nba.game_plays import GamePlay, GamePlayFeed
from cv_core.db.models.nba.live_game_score_snapshots import LiveGameScoreSnapshot
from cv_core.db.models.nba.player_rolling_stats import PlayerRollingStats
from cv_core.db.models.nba.team_stats import TeamStats

__all__ = [
    # Dimension tables
    "Player",
    "NBATeam",
    # Fact/aggregate tables
    "PlayerGameStats",
    "PlayerSeasonStats",
    "PlayerOwnership",
    "PlayerRollingStats",
    # Draft Lab
    "PlayerProjection",
    "DraftMarket",
    # Live rankings: a board stored every morning, and what the analyst read
    "DailyRanking",
    # How the pricing model's stored lines did, a night at a time, and every price of a night
    # What a replay of the pricing model needs: each morning as it was read, the old injury reports
    "AnalystRead",
    # Court Vision projection inputs
    "PlayerHistory",
    "ProjectionAdjustment",
    # Team stats
    "TeamStats",
    # Extended data tables
    "PlayerProfile",
    "PlayerAdvancedStats",
    "Game",
    "PlayerInjury",
    # News and availability
    "NewsItem",
    "NewsItemPlayer",
    "NewsItemTeam",
    "AvailabilityReport",
    "PlayerAvailability",
    "NewsClaim",
    # Live data
    "LivePlayerStats",
    "LiveGameScoreSnapshot",
    # Every play of a game, and how far each game has been read
    "GamePlay",
    "GamePlayFeed",
    # Breakout detection
]
