"""
NBA Schema Models

Normalized database models for NBA player and game data.
These models replace the denormalized stats_s2 schema.
"""

from db.models.nba.players import Player
from db.models.nba.teams import NBATeam
from db.models.nba.draft_market import DraftMarket
from db.models.nba.daily_rankings import DailyRanking
from db.models.nba.analyst_reads import AnalystRead
from db.models.nba.player_game_stats import PlayerGameStats
from db.models.nba.player_season_stats import PlayerSeasonStats
from db.models.nba.player_ownership import PlayerOwnership
from db.models.nba.player_projections import PlayerProjection
from db.models.nba.player_history import PlayerHistory
from db.models.nba.projection_adjustments import ProjectionAdjustment
from db.models.nba.player_profiles import PlayerProfile
from db.models.nba.player_advanced_stats import PlayerAdvancedStats
from db.models.nba.games import Game
from db.models.nba.player_injuries import PlayerInjury
from db.models.nba.news import NewsItem, NewsItemPlayer, NewsItemTeam
from db.models.nba.availability import AvailabilityReport, PlayerAvailability
from db.models.nba.news_claims import NewsClaim
from db.models.nba.live_player_stats import LivePlayerStats
from db.models.nba.model_scores import ModelScore
from db.models.nba.night_prices import NightPrice
from db.models.nba.morning_inputs import MorningInputs
from db.models.nba.injury_reports import InjuryReport, InjuryReportLine
from db.models.nba.game_plays import GamePlay, GamePlayFeed
from db.models.nba.live_game_score_snapshots import LiveGameScoreSnapshot
from db.models.nba.player_rolling_stats import PlayerRollingStats
from db.models.nba.team_stats import TeamStats
from db.models.nba.breakout_candidates import BreakoutCandidate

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
    "ModelScore",
    "NightPrice",
    # What a replay of the pricing model needs: each morning as it was read, the old injury reports
    "MorningInputs",
    "InjuryReport",
    "InjuryReportLine",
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
    "BreakoutCandidate",
]
