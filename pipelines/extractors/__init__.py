"""
Data Extractors

Backend fetches only the NBA CDN directly (the live scoreboard and game
endpoints); data-platform owns every other extractor. Backend's copies of the
ESPN, Yahoo and injuries extractors were imported by nothing and were deleted
on 2026-12-02 (cv-core audit, step 4).
"""

from pipelines.extractors.base import BaseExtractor
from pipelines.extractors.nba_api import NBAApiExtractor

__all__ = [
    "BaseExtractor",
    "NBAApiExtractor",
]
